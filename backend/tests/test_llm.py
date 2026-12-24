import json
import uuid
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal

import groq
import httpx
import pytest
from pydantic import BaseModel
from sqlalchemy import select

from app.llm import (
    PRICES_PER_MTOK,
    FakeLLM,
    GroqLLM,
    LLMOutputError,
    ToolCall,
    ToolSpec,
    ToolTurn,
    get_llm,
    record_usage,
    set_llm_for_tests,
)
from app.models import LlmCall, Task, User

MODEL = "llama-3.3-70b-versatile"


class Plan(BaseModel):
    steps: list[str]


@pytest.fixture
def task(db) -> Task:
    user = User(email=f"{uuid.uuid4()}@example.com", password_hash="x")
    db.add(user)
    db.flush()
    task = Task(user_id=user.id, prompt="p", recipient_email="r@example.com")
    db.add(task)
    db.commit()
    return task


def completion(
    content: str | None = None,
    *,
    input_tokens: int = 120,
    output_tokens: int = 30,
    tool_calls: list[dict] | None = None,
) -> dict:
    message: dict = {"role": "assistant", "content": content}
    if tool_calls:
        message["tool_calls"] = tool_calls
    return {
        "id": f"chatcmpl-{uuid.uuid4()}",
        "object": "chat.completion",
        "created": 1,
        "model": MODEL,
        "choices": [
            {
                "index": 0,
                "message": message,
                "finish_reason": "tool_calls" if tool_calls else "stop",
            }
        ],
        "usage": {
            "prompt_tokens": input_tokens,
            "completion_tokens": output_tokens,
            "total_tokens": input_tokens + output_tokens,
        },
    }


class StubGroq:
    """Serves canned chat-completion responses in order and keeps the requests."""

    def __init__(self, *responses: httpx.Response | dict) -> None:
        self.responses = list(responses)
        self.requests: list[dict] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(json.loads(request.content))
        response = self.responses.pop(0)
        return (
            response if isinstance(response, httpx.Response) else httpx.Response(200, json=response)
        )

    def llm(self, settings) -> GroqLLM:
        return GroqLLM(
            settings.model_copy(update={"groq_api_key": "test-key"}),
            http_client=httpx.Client(transport=httpx.MockTransport(self)),
        )


def llm_calls(db, task: Task) -> list[LlmCall]:
    db.expire_all()
    return list(db.scalars(select(LlmCall).where(LlmCall.task_id == task.id)))


def expected_cost(input_tokens: int, output_tokens: int, model: str = MODEL) -> Decimal:
    price_in, price_out = PRICES_PER_MTOK[model]
    return (
        Decimal(input_tokens) / 1_000_000 * price_in
        + Decimal(output_tokens) / 1_000_000 * price_out
    )


def test_complete_records_one_call_and_updates_task_totals(db, task, settings):
    stub = StubGroq(completion("hello", input_tokens=1200, output_tokens=345))

    text = stub.llm(settings).complete(
        agent="planner", task_id=task.id, system="be brief", user="say hello"
    )

    assert text == "hello"
    [call] = llm_calls(db, task)
    assert (call.agent, call.model) == ("planner", MODEL)
    assert (call.input_tokens, call.output_tokens) == (1200, 345)
    assert call.cost_usd == expected_cost(1200, 345) == Decimal("0.00098055")
    assert call.latency_ms >= 0
    db.refresh(task)
    assert (task.total_input_tokens, task.total_output_tokens) == (1200, 345)
    assert task.cost_usd == expected_cost(1200, 345)
    sent = stub.requests[0]
    assert sent["model"] == MODEL
    assert [m["role"] for m in sent["messages"]] == ["system", "user"]


def test_prices_cover_the_configured_models():
    assert PRICES_PER_MTOK["llama-3.3-70b-versatile"] == (Decimal("0.59"), Decimal("0.79"))
    assert PRICES_PER_MTOK["openai/gpt-oss-120b"] == (Decimal("0.15"), Decimal("0.75"))


def test_unknown_model_costs_zero_and_warns(db, task, caplog):
    record_usage(
        task_id=task.id,
        agent="writer",
        model="mystery-model",
        input_tokens=10,
        output_tokens=5,
        latency_ms=3,
    )

    [call] = llm_calls(db, task)
    assert call.cost_usd == 0
    db.refresh(task)
    assert (task.total_input_tokens, task.cost_usd) == (10, 0)
    assert "mystery-model" in caplog.text


def test_concurrent_recording_never_loses_increments(db, task):
    def record(_: int) -> None:
        record_usage(
            task_id=task.id,
            agent="researcher",
            model=MODEL,
            input_tokens=100,
            output_tokens=10,
            latency_ms=1,
        )

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(record, range(16)))

    db.refresh(task)
    assert (task.total_input_tokens, task.total_output_tokens) == (1600, 160)
    assert task.cost_usd == 16 * expected_cost(100, 10)
    assert len(llm_calls(db, task)) == 16


def test_structured_retries_invalid_json_once_and_records_both_calls(db, task, settings):
    stub = StubGroq(
        completion("not json at all", input_tokens=50, output_tokens=5),
        completion('{"steps": ["search", "draft"]}', input_tokens=70, output_tokens=9),
    )

    plan = stub.llm(settings).structured(
        agent="planner", task_id=task.id, system="plan it", user="research X", schema=Plan
    )

    assert plan == Plan(steps=["search", "draft"])
    assert len(llm_calls(db, task)) == 2
    db.refresh(task)
    assert task.total_input_tokens == 120
    # JSON mode is requested and the model is told the schema.
    first, retry = stub.requests
    assert first["response_format"] == {"type": "json_object"}
    assert "steps" in first["messages"][0]["content"]
    # The retry shows the model its rejected answer and the error.
    assert retry["messages"][-2] == {"role": "assistant", "content": "not json at all"}
    assert retry["messages"][-1]["role"] == "user"


def test_structured_rejects_schema_mismatch_twice_with_llm_output_error(db, task, settings):
    stub = StubGroq(completion('{"steps": "one"}'), completion('{"wrong": []}'))

    with pytest.raises(LLMOutputError):
        stub.llm(settings).structured(
            agent="planner", task_id=task.id, system="s", user="u", schema=Plan
        )

    assert len(llm_calls(db, task)) == 2


def test_structured_treats_provider_json_validation_failure_as_invalid_output(db, task, settings):
    rejected = httpx.Response(
        400,
        json={
            "error": {
                "message": "Failed to generate JSON",
                "type": "invalid_request_error",
                "code": "json_validate_failed",
                "failed_generation": "{steps:",
            }
        },
    )
    stub = StubGroq(rejected, completion('{"steps": ["a"]}'))

    plan = stub.llm(settings).structured(
        agent="planner", task_id=task.id, system="s", user="u", schema=Plan
    )

    assert plan.steps == ["a"]
    assert len(stub.requests) == 2
    # The rejected generation was still a provider call: it gets a row too.
    usage = sorted((c.input_tokens, c.output_tokens) for c in llm_calls(db, task))
    assert usage == [(0, 0), (120, 30)]


def test_with_tools_returns_tool_calls_and_sends_tool_history(db, task, settings):
    stub = StubGroq(
        completion(
            None,
            tool_calls=[
                {
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": "web_search", "arguments": '{"query": "langgraph"}'},
                }
            ],
        )
    )
    spec = ToolSpec(
        name="web_search",
        description="Search the web",
        parameters={"type": "object", "properties": {"query": {"type": "string"}}},
    )
    history = [
        {"role": "user", "content": "research langgraph"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{"id": "call_0", "name": "fetch_page", "arguments": {"url": "u"}}],
        },
        {"role": "tool", "tool_call_id": "call_0", "content": "page text"},
    ]

    turn = stub.llm(settings).with_tools(
        agent="researcher", task_id=task.id, system="research", messages=history, tools=[spec]
    )

    assert turn == ToolTurn(
        text=None,
        tool_calls=[ToolCall(id="call_1", name="web_search", arguments={"query": "langgraph"})],
    )
    sent = stub.requests[0]
    assert sent["tools"][0]["function"]["name"] == "web_search"
    assert [m["role"] for m in sent["messages"]] == ["system", "user", "assistant", "tool"]
    assert sent["messages"][2]["tool_calls"][0]["id"] == "call_0"
    assert sent["messages"][3]["tool_call_id"] == "call_0"
    assert len(llm_calls(db, task)) == 1


def test_fake_llm_returns_scripted_values_in_order_per_agent():
    task_id = uuid.uuid4()
    turn = ToolTurn(text="done", tool_calls=[])
    fake = FakeLLM(
        {
            "planner": [{"steps": ["a"]}, Plan(steps=["b"])],
            "writer": ["first draft", "second draft"],
            "researcher": [turn],
        }
    )

    assert fake.complete(agent="writer", task_id=task_id, system="s", user="u") == "first draft"
    assert fake.structured(
        agent="planner", task_id=task_id, system="s", user="u", schema=Plan
    ) == Plan(steps=["a"])
    assert fake.complete(agent="writer", task_id=task_id, system="s", user="u") == "second draft"
    assert fake.structured(
        agent="planner", task_id=task_id, system="s", user="u", schema=Plan
    ) == Plan(steps=["b"])
    assert (
        fake.with_tools(agent="researcher", task_id=task_id, system="s", messages=[], tools=[])
        is turn
    )
    assert [(c["method"], c["agent"]) for c in fake.calls] == [
        ("complete", "writer"),
        ("structured", "planner"),
        ("complete", "writer"),
        ("structured", "planner"),
        ("with_tools", "researcher"),
    ]


def test_fake_llm_raises_scripted_exceptions_and_mirrors_structured_retry():
    task_id = uuid.uuid4()
    fake = FakeLLM(
        {
            "writer": [TimeoutError("provider down")],
            "planner": [{"steps": 1}, {"steps": ["ok"]}, "nope", {"bad": True}],
        }
    )

    with pytest.raises(TimeoutError):
        fake.complete(agent="writer", task_id=task_id, system="s", user="u")
    assert fake.structured(
        agent="planner", task_id=task_id, system="s", user="u", schema=Plan
    ) == Plan(steps=["ok"])
    with pytest.raises(LLMOutputError):
        fake.structured(agent="planner", task_id=task_id, system="s", user="u", schema=Plan)


def test_groq_client_uses_a_60_second_timeout_and_two_retries(settings):
    llm = StubGroq().llm(settings)
    assert llm._chat.request_timeout == 60
    assert llm._chat.max_retries == 2


def test_complete_returns_a_plain_str(db, task, settings):
    text = (
        StubGroq(completion("hi"))
        .llm(settings)
        .complete(agent="writer", task_id=task.id, system="s", user="u")
    )
    assert type(text) is str


def test_failed_provider_call_records_a_zero_token_row_and_reraises(db, task, settings):
    stub = StubGroq(httpx.Response(401, json={"error": {"message": "bad key"}}))

    with pytest.raises(groq.AuthenticationError):
        stub.llm(settings).complete(agent="writer", task_id=task.id, system="s", user="u")

    [call] = llm_calls(db, task)
    assert (call.agent, call.input_tokens, call.output_tokens, call.cost_usd) == ("writer", 0, 0, 0)
    assert call.latency_ms >= 0


def test_a_recording_failure_does_not_mask_the_provider_error(settings, caplog):
    # No such task: inserting the failure row violates the foreign key.
    stub = StubGroq(httpx.Response(401, json={"error": {"message": "bad key"}}))

    with pytest.raises(groq.AuthenticationError):
        stub.llm(settings).complete(agent="writer", task_id=uuid.uuid4(), system="s", user="u")
    assert "could not record failed LLM call" in caplog.text


SEARCH_SPEC = ToolSpec(
    name="web_search",
    description="Search the web",
    parameters={"type": "object", "properties": {"query": {"type": "string"}}},
)


def tool_completion(arguments: str) -> dict:
    return completion(
        None,
        tool_calls=[
            {
                "id": "call_1",
                "type": "function",
                "function": {"name": "web_search", "arguments": arguments},
            }
        ],
    )


TOOL_USE_FAILED = httpx.Response(
    400,
    json={
        "error": {
            "message": "Failed to call a function.",
            "type": "invalid_request_error",
            "code": "tool_use_failed",
            "failed_generation": "<function=web_search>{query:",
        }
    },
)


def call_tools(stub: StubGroq, settings, task: Task) -> ToolTurn:
    return stub.llm(settings).with_tools(
        agent="researcher",
        task_id=task.id,
        system="research",
        messages=[{"role": "user", "content": "go"}],
        tools=[SEARCH_SPEC],
    )


def test_with_tools_retries_malformed_arguments_once_then_succeeds(db, task, settings):
    stub = StubGroq(tool_completion('{"query": '), tool_completion('{"query": "ok"}'))

    turn = call_tools(stub, settings, task)

    assert turn.tool_calls == [ToolCall(id="call_1", name="web_search", arguments={"query": "ok"})]
    assert len(stub.requests) == 2
    assert stub.requests[1]["messages"][-1]["role"] == "user"
    assert len(llm_calls(db, task)) == 2


def test_with_tools_raises_after_malformed_arguments_twice(db, task, settings):
    stub = StubGroq(tool_completion("not json"), tool_completion('{"query": '))

    with pytest.raises(LLMOutputError):
        call_tools(stub, settings, task)
    assert len(llm_calls(db, task)) == 2


def test_with_tools_treats_tool_use_failed_as_invalid_output(db, task, settings):
    stub = StubGroq(TOOL_USE_FAILED, tool_completion('{"query": "ok"}'))
    assert call_tools(stub, settings, task).tool_calls[0].arguments == {"query": "ok"}

    stub = StubGroq(TOOL_USE_FAILED, TOOL_USE_FAILED)
    with pytest.raises(LLMOutputError):
        call_tools(stub, settings, task)
    assert len(llm_calls(db, task)) == 4


@pytest.mark.parametrize("arguments", ["[1]", '"x"', "3"])
def test_with_tools_treats_non_object_arguments_as_malformed(db, task, settings, arguments):
    stub = StubGroq(tool_completion(arguments), tool_completion('{"query": "ok"}'))
    assert call_tools(stub, settings, task).tool_calls[0].arguments == {"query": "ok"}
    assert stub.requests[1]["messages"][-1]["role"] == "user"

    stub = StubGroq(tool_completion(arguments), tool_completion(arguments))
    with pytest.raises(LLMOutputError, match="malformed tool call"):
        call_tools(stub, settings, task)


def test_fake_llm_with_tools_validates_history_and_normalises_empty_text():
    fake = FakeLLM({"researcher": [ToolTurn(text="", tool_calls=[]), ToolTurn(text="x")]})
    task_id = uuid.uuid4()

    turn = fake.with_tools(agent="researcher", task_id=task_id, system="s", messages=[], tools=[])
    assert turn.text is None
    with pytest.raises(ValueError, match="role"):
        fake.with_tools(
            agent="researcher",
            task_id=task_id,
            system="s",
            messages=[{"role": "wizard", "content": "x"}],
            tools=[],
        )


def test_fake_llm_fails_loudly_when_the_script_runs_out():
    fake = FakeLLM({})
    with pytest.raises(AssertionError, match="critic"):
        fake.complete(agent="critic", task_id=uuid.uuid4(), system="s", user="u")


def test_get_llm_returns_the_test_override():
    fake = FakeLLM({})
    set_llm_for_tests(fake)
    try:
        assert get_llm() is fake
    finally:
        set_llm_for_tests(None)
