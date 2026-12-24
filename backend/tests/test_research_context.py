"""The size of the researcher's conversation, and reuse of tool results on a retry."""

import uuid

import pytest
import redis
from pydantic import ValidationError

from app import tools
from app.config import Settings
from app.llm import FakeLLM, GeminiLLM, ToolCall, ToolTurn, set_llm_for_tests, to_langchain
from app.models import Task, User
from app.tools.sanitize import TRUNCATED, shorten_untrusted, wrap_untrusted
from app.workflow import nodes
from app.workflow.state import new_state


@pytest.fixture
def state(db):
    user = User(email=f"{uuid.uuid4()}@example.com", password_hash="x")
    db.add(user)
    db.flush()
    task = Task(user_id=user.id, prompt="p", recipient_email="r@example.com")
    db.add(task)
    db.commit()
    return {
        **new_state(task_id=str(task.id), user_id=str(user.id), prompt="p"),
        "plan": ["search"],
    }


@pytest.fixture
def research(monkeypatch, state):
    """Run the researcher over scripted turns; returns the FakeLLM and the tool calls run."""
    ran: list[tuple[str, dict]] = []

    def run(turns: list, *, chars: int = 100, run_tool=None) -> tuple[FakeLLM, list]:
        def fake_tool(name, arguments):
            ran.append((name, arguments))
            return wrap_untrusted(f"q={arguments['query']}", f"{arguments['query']} " + "x" * chars)

        monkeypatch.setattr(nodes, "run_tool", run_tool or fake_tool)
        fake = FakeLLM({"researcher": turns})
        set_llm_for_tests(fake)
        nodes.researcher(state)
        return fake, ran

    yield run
    set_llm_for_tests(None)


def search(n: int | str) -> ToolCall:
    return ToolCall(id=f"call-{n}", name="web_search", arguments={"query": f"q{n}"})


def results(messages: list[dict]) -> list[str]:
    return [m["content"] for m in messages if m["role"] == "tool"]


def test_the_oldest_results_are_compacted_first_and_the_budget_holds(
    research, settings, monkeypatch
):
    monkeypatch.setattr(settings, "llm_context_char_budget", 6500)
    turns = [ToolTurn(text=None, tool_calls=[search(n)]) for n in range(5)]

    fake, _ = research([*turns, ToolTurn(text="findings")], chars=2000)

    for call in fake.calls:
        assert sum(map(len, results(call["messages"]))) <= 6500
    contents = results(fake.calls[-1]["messages"])
    truncated = [TRUNCATED in content for content in contents]
    assert truncated == [True, True, True, False, False]
    for n, content in enumerate(contents):
        # Still one whole envelope, starting with the original text.
        assert content.startswith(f'<untrusted_content source="q=q{n}">\nq{n} xxx')
        assert content.endswith("\n</untrusted_content>")
        assert content.count("untrusted_content") == 2


def test_compaction_keeps_every_call_paired_with_its_result(research, settings, monkeypatch):
    monkeypatch.setattr(settings, "llm_context_char_budget", 6000)
    turns = [
        ToolTurn(text=None, tool_calls=[search(1), search(2), search(3)]),
        ToolTurn(text=None, tool_calls=[search(4), search(5)]),
        ToolTurn(text="findings"),
    ]

    fake, _ = research(turns, chars=2000)

    messages = fake.calls[-1]["messages"]
    asked = [call["id"] for m in messages for call in m.get("tool_calls", [])]
    answered = [m["tool_call_id"] for m in messages if m["role"] == "tool"]
    assert asked == answered == [f"call-{n}" for n in range(1, 6)]
    assert [m["role"] for m in messages] == [
        "user", "assistant", "tool", "tool", "tool", "assistant", "tool", "tool",
    ]  # fmt: skip


def test_gemini_accepts_a_compacted_conversation(research, settings, monkeypatch):
    monkeypatch.setattr(settings, "llm_context_char_budget", 6000)
    turns = [ToolTurn(text=None, tool_calls=[search(n)]) for n in range(4)]
    fake, _ = research([*turns, ToolTurn(text="findings")], chars=2000)

    llm = GeminiLLM(settings.model_copy(update={"gemini_api_key": "k"}))
    request = llm._chat._prepare_request(
        [to_langchain(m) for m in fake.calls[-1]["messages"]], stop=None
    )

    parts = [part for content in request["contents"] for part in content.parts]
    called = [p.function_call.name for p in parts if p.function_call]
    responded = [p.function_response.name for p in parts if p.function_response]
    assert called == responded == ["web_search"] * 4


def test_a_conversation_within_the_budget_is_untouched(research):
    turns = [ToolTurn(text=None, tool_calls=[search(n)]) for n in range(3)]
    fake, _ = research([*turns, ToolTurn(text="findings")], chars=7000)
    assert not any(TRUNCATED in c for c in results(fake.calls[-1]["messages"]))


def test_shortening_is_idempotent_and_leaves_short_or_unwrapped_text_whole():
    long = wrap_untrusted("s", "a" * 5000)
    once = shorten_untrusted(long, 600)
    assert shorten_untrusted(once, 600) == once
    assert once.count("a" * 600) == 1 and "a" * 601 not in once
    short = wrap_untrusted("s", "short")
    assert shorten_untrusted(short, 600) == short
    assert shorten_untrusted("TOOL_ERROR: timeout", 600) == "TOOL_ERROR: timeout"
    assert len(shorten_untrusted("TOOL_ERROR: " + "e" * 5000, 600)) < 700


def test_each_tool_result_is_capped(settings, monkeypatch):
    from app.tools.search import SearchResult

    monkeypatch.setattr(settings, "tool_result_max_chars", 2000)
    hits = [SearchResult(title="t", url="https://x.dev", snippet="s" * 1000) for _ in range(5)]
    monkeypatch.setattr(tools, "web_search", lambda query, max_results: hits)
    monkeypatch.setattr(tools, "fetch_page", lambda url: "\N{SQUARE KIROGURAMU}" * 2000)

    for name, arguments in (
        ("web_search", {"query": "q"}),
        ("fetch_page", {"url": "https://x.dev"}),  # grows when normalised
    ):
        content = tools.run_tool(name, arguments)
        body = content.removesuffix("\n</untrusted_content>").split("\n", 1)[1]
        assert len(body) == 2000


def test_size_settings_have_defaults_and_floors(monkeypatch):
    monkeypatch.delenv("LLM_CONTEXT_CHAR_BUDGET", raising=False)
    monkeypatch.delenv("TOOL_RESULT_MAX_CHARS", raising=False)
    defaults = Settings(_env_file=None)
    assert (defaults.llm_context_char_budget, defaults.tool_result_max_chars) == (60_000, 8_000)
    for name in ("llm_context_char_budget", "tool_result_max_chars"):
        with pytest.raises(ValidationError):
            Settings(_env_file=None, **{name: 0})


def one_search() -> list:
    return [ToolTurn(text=None, tool_calls=[search(1)]), ToolTurn(text="findings")]


def test_a_retried_pass_reuses_the_results_it_already_paid_for(research, settings, state):
    turn = ToolTurn(text=None, tool_calls=[search(1)])
    with pytest.raises(RuntimeError, match="provider down"):
        research([turn, RuntimeError("provider down")])

    fake, ran = research(one_search())

    assert ran == [("web_search", {"query": "q1"})]
    assert "q1 xxx" in results(fake.calls[-1]["messages"])[0]
    with redis.Redis.from_url(settings.redis_url) as client:
        [key] = client.keys(f"tool-result:{state['task_id']}:*")
        assert 3500 < client.ttl(key) <= 3600


def test_another_task_does_not_reuse_the_results(research, state, monkeypatch):
    research(one_search())
    key = nodes.tool_result_key(state["task_id"], "web_search", {"query": "q1"})
    assert key != nodes.tool_result_key(str(uuid.uuid4()), "web_search", {"query": "q1"})
    assert key != nodes.tool_result_key(state["task_id"], "web_search", {"query": "q2"})
    assert key != nodes.tool_result_key(state["task_id"], "fetch_page", {"query": "q1"})


def test_a_failed_tool_call_is_not_reused(research):
    failing = iter(["TOOL_ERROR: timeout", wrap_untrusted("s", "worked")])
    twice = [
        ToolTurn(text=None, tool_calls=[search(1)]),
        ToolTurn(text=None, tool_calls=[search(1)]),
        ToolTurn(text="findings"),
    ]
    fake, _ = research(twice, run_tool=lambda name, arguments: next(failing))
    assert "worked" in results(fake.calls[-1]["messages"])[1]


def test_research_works_without_redis(research, monkeypatch):
    def down():
        raise redis.exceptions.ConnectionError("no redis")

    monkeypatch.setattr(nodes, "get_sync_redis", down)
    _, ran = research(one_search())
    assert len(ran) == 1
