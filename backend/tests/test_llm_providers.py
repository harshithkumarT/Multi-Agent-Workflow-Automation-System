"""Gemini as the LLM, the provider choice, and provider configuration errors.

GeminiLLM runs with its real client on a stub transport, so nothing reaches Google.
"""

import json
import uuid
from decimal import Decimal

import groq
import httpx
import httpx2
import pytest
from pydantic import BaseModel, ValidationError
from sqlalchemy import select

from app import llm as llm_module
from app.config import Settings
from app.llm import (
    GeminiLLM,
    GroqLLM,
    LLMAuthError,
    LLMNotConfigured,
    LLMOutputError,
    LLMRequestTooLarge,
    ToolCall,
    ToolSpec,
    ToolTurn,
    get_llm,
)
from app.models import LlmCall, Task, User
from app.workflow import runner

MODEL = "gemini-3.5-flash-lite"
NOT_CONFIGURED = (
    "No AI provider key is configured. Add GROQ_API_KEY or GEMINI_API_KEY to backend/.env "
    "and restart."
)
KEY_REJECTED = "The AI provider rejected the API key. Check it in backend/.env."
SEARCH = ToolSpec(
    name="web_search",
    description="Search the web",
    parameters={
        "type": "object",
        "properties": {"query": {"type": "string"}},
        "required": ["query"],
    },
)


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


@pytest.fixture
def configure(monkeypatch, settings):
    """Set provider settings for the test and start from a fresh client."""

    def apply(**values):
        for name, value in values.items():
            monkeypatch.setattr(settings, name, value)
        llm_module._provider_llm.cache_clear()

    yield apply
    llm_module._provider_llm.cache_clear()


def answer(*parts: dict, finish: str = "STOP", prompt=120, output=30, thoughts=0) -> dict:
    return {
        "candidates": [
            {"content": {"role": "model", "parts": list(parts)}, "finishReason": finish, "index": 0}
        ],
        "usageMetadata": {
            "promptTokenCount": prompt,
            "candidatesTokenCount": output,
            "thoughtsTokenCount": thoughts,
            "totalTokenCount": prompt + output + thoughts,
        },
        "modelVersion": MODEL,
    }


def text(value: str, **usage) -> dict:
    return answer({"text": value}, **usage)


def call(name: str, args: dict) -> dict:
    return {"functionCall": {"name": name, "args": args}}


def google_error(code: int, status: str, details: list | None = None) -> httpx.Response:
    return httpx.Response(
        code,
        json={
            "error": {
                "code": code,
                "message": "provider says no",
                "status": status,
                "details": details or [],
            }
        },
    )


INVALID_KEY = google_error(
    400,
    "INVALID_ARGUMENT",
    [{"@type": "type.googleapis.com/google.rpc.ErrorInfo", "reason": "API_KEY_INVALID"}],
)


class StubGemini:
    """Serves canned generateContent responses in order; the last one repeats."""

    def __init__(self, *responses: httpx.Response | dict | Exception) -> None:
        self.responses = list(responses)
        self.requests: list[dict] = []
        self.http: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.http.append(request)
        self.requests.append(json.loads(request.content))
        response = self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]
        if isinstance(response, Exception):
            raise response
        if isinstance(response, dict):
            return httpx.Response(200, json=response)
        return httpx.Response(response.status_code, json=response.json(), headers=response.headers)

    def llm(self, settings) -> GeminiLLM:
        return GeminiLLM(
            settings.model_copy(update={"gemini_api_key": "test-key"}),
            transport=httpx.MockTransport(self),
        )


@pytest.fixture(autouse=True)
def no_sdk_backoff(monkeypatch):
    """The SDK's own retries sleep between attempts."""
    monkeypatch.setattr("time.sleep", lambda _seconds: None)


def llm_calls(db, task: Task) -> list[LlmCall]:
    db.expire_all()
    return list(db.scalars(select(LlmCall).where(LlmCall.task_id == task.id)))


# --- GeminiLLM ---


def test_complete_records_usage_and_cost(db, task, settings):
    stub = StubGemini(text("hello", prompt=1000, output=200, thoughts=100))

    reply = stub.llm(settings).complete(
        agent="planner", task_id=task.id, system="be brief", user="say hello"
    )

    assert reply == "hello"
    assert type(reply) is str
    [row] = llm_calls(db, task)
    assert (row.agent, row.model) == ("planner", MODEL)
    # Thinking tokens are billed as output.
    assert (row.input_tokens, row.output_tokens) == (1000, 300)
    assert row.cost_usd == Decimal("0.00105")
    db.refresh(task)
    assert (task.total_input_tokens, task.total_output_tokens) == (1000, 300)
    [request] = stub.http
    assert request.url.path.endswith(f"/models/{MODEL}:generateContent")
    assert request.extensions["timeout"]["read"] == 60
    assert stub.requests[0]["systemInstruction"]["parts"][0]["text"] == "be brief"


def test_structured_asks_for_json_and_retries_once(db, task, settings):
    stub = StubGemini(text("not json"), text('{"steps": ["search"]}'))

    plan = stub.llm(settings).structured(
        agent="planner", task_id=task.id, system="plan it", user="research X", schema=Plan
    )

    assert plan == Plan(steps=["search"])
    first, retry = stub.requests
    assert first["generationConfig"]["responseMimeType"] == "application/json"
    assert "steps" in first["systemInstruction"]["parts"][0]["text"]
    assert [c["role"] for c in retry["contents"]] == ["user", "model", "user"]
    assert retry["contents"][1]["parts"][0]["text"] == "not json"
    assert len(llm_calls(db, task)) == 2


def test_structured_gives_up_after_the_retry(db, task, settings):
    stub = StubGemini(text('{"steps": "one"}'), text('{"wrong": []}'))

    with pytest.raises(LLMOutputError):
        stub.llm(settings).structured(
            agent="planner", task_id=task.id, system="s", user="u", schema=Plan
        )
    assert len(llm_calls(db, task)) == 2


def use_tools(stub: StubGemini, settings, task, messages=None) -> ToolTurn:
    return stub.llm(settings).with_tools(
        agent="researcher",
        task_id=task.id,
        system="research",
        messages=messages or [{"role": "user", "content": "go"}],
        tools=[SEARCH],
    )


def test_with_tools_returns_calls_and_replays_tool_history(db, task, settings):
    stub = StubGemini(answer(call("web_search", {"query": "langgraph"})))
    history = [
        {"role": "user", "content": "research langgraph"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{"id": "call_0", "name": "web_search", "arguments": {"query": "a"}}],
        },
        {"role": "tool", "tool_call_id": "call_0", "content": "page text"},
    ]

    turn = use_tools(stub, settings, task, history)

    assert turn.text is None
    [requested] = turn.tool_calls
    assert isinstance(requested, ToolCall)
    assert requested.id
    assert (requested.name, requested.arguments) == ("web_search", {"query": "langgraph"})
    [sent] = stub.requests
    assert sent["tools"][0]["functionDeclarations"][0]["name"] == "web_search"
    replayed = [part for content in sent["contents"] for part in content["parts"]]
    assert replayed[1]["functionCall"]["name"] == "web_search"
    # Gemini 3 refuses a replayed function call without a signature.
    assert replayed[1]["thoughtSignature"]
    assert replayed[2]["functionResponse"]["name"] == "web_search"
    assert "page text" in json.dumps(replayed[2]["functionResponse"]["response"])


def test_with_tools_returns_a_final_text(db, task, settings):
    assert use_tools(StubGemini(text("done")), settings, task) == ToolTurn(text="done")


@pytest.mark.parametrize("finish", ["MALFORMED_FUNCTION_CALL", "UNEXPECTED_TOOL_CALL"])
def test_with_tools_retries_a_malformed_call_once(db, task, settings, finish):
    good = answer(call("web_search", {"query": "ok"}))
    stub = StubGemini(answer(finish=finish), good)

    assert use_tools(stub, settings, task).tool_calls[0].arguments == {"query": "ok"}
    assert len(llm_calls(db, task)) == 2

    with pytest.raises(LLMOutputError, match="malformed tool call"):
        use_tools(StubGemini(answer(finish=finish)), settings, task)


@pytest.mark.parametrize(
    "response",
    [
        google_error(429, "RESOURCE_EXHAUSTED"),
        google_error(500, "INTERNAL"),
        google_error(503, "UNAVAILABLE"),
    ],
)
def test_busy_errors_are_retryable_and_recorded(db, task, settings, response):
    stub = StubGemini(response)

    with pytest.raises(runner.RETRYABLE_ERRORS) as caught:
        stub.llm(settings).complete(agent="writer", task_id=task.id, system="s", user="u")

    assert len(stub.requests) == 3  # the client's own two retries, like Groq
    assert runner.user_error_message(caught.value) == runner.PROVIDER_BUSY_MESSAGE
    [row] = llm_calls(db, task)
    assert (row.input_tokens, row.output_tokens, row.cost_usd) == (0, 0, 0)


@pytest.mark.parametrize(
    "error",
    [httpx.ConnectError("refused"), httpx.ReadTimeout("slow"), httpx2.ConnectError("refused")],
)
def test_network_errors_are_retryable(db, task, settings, error):
    with pytest.raises(runner.RETRYABLE_ERRORS) as caught:
        StubGemini(error).llm(settings).complete(
            agent="writer", task_id=task.id, system="s", user="u"
        )

    assert runner.user_error_message(caught.value) == runner.UNAVAILABLE_MESSAGE
    assert len(llm_calls(db, task)) == 1


def test_geminis_retry_delay_is_honoured(db, task, settings):
    from app.worker import provider_retry_after

    def delay_of(response) -> float | None:
        with pytest.raises(runner.RETRYABLE_ERRORS) as caught:
            StubGemini(response).llm(settings).complete(
                agent="writer", task_id=task.id, system="s", user="u"
            )
        return provider_retry_after(caught.value)

    def retry_info(delay: str) -> list:
        return [{"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": delay}]

    assert delay_of(google_error(429, "RESOURCE_EXHAUSTED", retry_info("7s"))) == 7
    assert delay_of(google_error(429, "RESOURCE_EXHAUSTED", retry_info("4000s"))) == 60
    assert delay_of(google_error(429, "RESOURCE_EXHAUSTED", retry_info("soon"))) is None
    assert delay_of(google_error(429, "RESOURCE_EXHAUSTED")) is None


# --- Authentication failures ---


@pytest.mark.parametrize(
    "response",
    [
        INVALID_KEY,  # what Gemini answers to a wrong or expired key
        google_error(401, "UNAUTHENTICATED"),
        google_error(403, "PERMISSION_DENIED"),
    ],
)
def test_a_rejected_gemini_key_is_an_auth_error(db, task, settings, response):
    stub = StubGemini(response)

    with pytest.raises(LLMAuthError):
        stub.llm(settings).complete(agent="writer", task_id=task.id, system="s", user="u")

    assert len(stub.requests) == 1
    assert len(llm_calls(db, task)) == 1


def test_another_bad_request_is_not_an_auth_error(db, task, settings):
    with pytest.raises(Exception) as caught:
        StubGemini(google_error(400, "INVALID_ARGUMENT")).llm(settings).complete(
            agent="writer", task_id=task.id, system="s", user="u"
        )
    assert not isinstance(caught.value, LLMAuthError)


@pytest.mark.parametrize("status", [401, 403])
def test_a_rejected_groq_key_is_an_auth_error(db, task, settings, status):
    transport = httpx.MockTransport(
        lambda request: httpx.Response(status, json={"error": {"message": "bad key"}})
    )
    llm = GroqLLM(
        settings.model_copy(update={"groq_api_key": "k"}),
        http_client=httpx.Client(transport=transport),
    )

    with pytest.raises(LLMAuthError) as caught:
        llm.complete(agent="writer", task_id=task.id, system="s", user="u")
    assert isinstance(caught.value.__cause__, groq.APIStatusError)


# --- Requests over the provider's size limit ---

TOO_LARGE = (
    "The request was too large for the AI provider's plan limit. Use a provider or plan with a "
    "higher token limit (Gemini works on the free tier), or shorten the request."
)
GROQ_TPM = "Request too large for model `m` on tokens per minute (TPM): Limit 8000, Requested 8410"


@pytest.mark.parametrize(
    ("status", "message", "code"),
    [
        (413, GROQ_TPM, "rate_limit_exceeded"),
        (429, GROQ_TPM, "rate_limit_exceeded"),  # waiting never makes it fit
        (400, "Please reduce the length of the messages or completion.", None),
    ],
)
def test_groq_too_large_is_deterministic(db, task, settings, status, message, code):
    requests = []

    def respond(request):
        requests.append(request)
        body = {"error": {"message": message, "type": "tokens", "code": code}}
        return httpx.Response(status, json=body)

    llm = GroqLLM(
        settings.model_copy(update={"groq_api_key": "k"}),
        http_client=httpx.Client(transport=httpx.MockTransport(respond)),
    )

    with pytest.raises(LLMRequestTooLarge) as caught:
        llm.complete(agent="researcher", task_id=task.id, system="s", user="u")

    assert not isinstance(caught.value, runner.RETRYABLE_ERRORS)
    assert isinstance(caught.value, runner.DETERMINISTIC_ERRORS)
    assert runner.user_error_message(caught.value) == TOO_LARGE
    assert len(llm_calls(db, task)) == 1
    if status == 413:
        assert len(requests) == 1


def test_an_ordinary_groq_rate_limit_is_still_retryable(db, task, settings):
    body = {"error": {"message": "Rate limit reached for model `m` on tokens per minute"}}
    llm = GroqLLM(
        settings.model_copy(update={"groq_api_key": "k"}),
        http_client=httpx.Client(
            transport=httpx.MockTransport(lambda request: httpx.Response(429, json=body))
        ),
    )
    with pytest.raises(groq.RateLimitError):
        llm.complete(agent="researcher", task_id=task.id, system="s", user="u")


@pytest.mark.parametrize(
    ("status", "message"),
    [
        (400, "The input token count (2) exceeds the maximum number of tokens allowed (1)."),
        (413, "Request payload size exceeds the limit."),
    ],
)
def test_gemini_too_large_is_deterministic(db, task, settings, status, message):
    error = {"error": {"code": status, "message": message, "status": "INVALID_ARGUMENT"}}
    stub = StubGemini(httpx.Response(status, json=error))

    with pytest.raises(LLMRequestTooLarge):
        stub.llm(settings).complete(agent="researcher", task_id=task.id, system="s", user="u")
    assert len(stub.requests) == 1


# --- Choosing the provider ---


@pytest.mark.parametrize(
    ("provider", "groq_key", "gemini_key", "expected"),
    [
        ("auto", "g", "", "groq"),
        ("auto", "", "m", "gemini"),
        ("auto", "g", "m", "groq"),
        ("auto", "", "", None),
        ("auto", "  ", "m", "gemini"),
        ("gemini", "g", "m", "gemini"),
        ("gemini", "g", "", None),
        ("groq", "", "m", None),
    ],
)
def test_the_active_provider(provider, groq_key, gemini_key, expected):
    chosen = Settings(
        _env_file=None, llm_provider=provider, groq_api_key=groq_key, gemini_api_key=gemini_key
    )
    assert chosen.active_llm_provider == expected


def test_provider_defaults_and_validation(monkeypatch):
    monkeypatch.delenv("LLM_PROVIDER", raising=False)
    monkeypatch.delenv("GEMINI_MODEL", raising=False)
    defaults = Settings(_env_file=None)
    assert (defaults.llm_provider, defaults.gemini_model) == ("auto", MODEL)
    with pytest.raises(ValidationError):
        Settings(_env_file=None, llm_provider="openai")


def test_get_llm_builds_the_active_provider_once(configure):
    configure(groq_api_key="", gemini_api_key="test-key")
    assert isinstance(get_llm(), GeminiLLM)
    assert get_llm() is get_llm()

    configure(groq_api_key="test-key")
    assert isinstance(get_llm(), GroqLLM)


def test_get_llm_without_a_key_raises_not_configured(configure):
    configure(groq_api_key="", gemini_api_key="")
    with pytest.raises(LLMNotConfigured):
        get_llm()


# --- What the user sees ---


@pytest.mark.parametrize(
    ("error", "message"),
    [
        (None, NOT_CONFIGURED),  # no key at all
        (LLMAuthError("401 from the provider"), KEY_REJECTED),
        (LLMRequestTooLarge("413 from the provider"), TOO_LARGE),
    ],
)
def test_a_configuration_error_fails_the_task_without_retries(
    db, task, configure, monkeypatch, error, message
):
    from app.llm import FakeLLM, set_llm_for_tests
    from app.memory import HashEmbedder, PgVectorMemoryStore, set_memory_store_for_tests
    from app.worker import run_task

    configure(groq_api_key="", gemini_api_key="")
    set_memory_store_for_tests(PgVectorMemoryStore(HashEmbedder()))
    if error is not None:
        set_llm_for_tests(FakeLLM({"planner": [error]}))
    try:
        # apply() would raise Retry if the job asked for one.
        result = run_task.apply(args=[str(task.id)], throw=True)
    finally:
        set_llm_for_tests(None)
        set_memory_store_for_tests(None)

    assert result.get() == "failed"
    db.expire_all()
    assert db.get(Task, task.id).error == message


async def test_creating_a_task_without_a_provider_key_is_503(auth_client, db, enqueued, configure):
    http = await auth_client(f"{uuid.uuid4()}@example.com")
    configure(groq_api_key="", gemini_api_key="")
    body = {"prompt": "Compare frameworks", "recipient_email": "boss@example.com"}
    headers = {"Idempotency-Key": "once"}

    refused = await http.post("/tasks", json=body, headers=headers)

    assert refused.status_code == 503
    assert refused.json() == {"detail": NOT_CONFIGURED}
    assert db.scalars(select(Task)).all() == []
    assert enqueued == []

    configure(gemini_api_key="test-key")
    accepted = await http.post("/tasks", json=body, headers=headers)
    assert accepted.status_code == 202


def test_the_worker_warns_once_at_startup_without_a_key(configure, caplog):
    from celery.signals import worker_init

    configure(groq_api_key="", gemini_api_key="")
    worker_init.send(sender=None)
    warnings = [r for r in caplog.records if "No AI provider key" in r.getMessage()]
    assert [r.levelname for r in warnings] == ["WARNING"]

    caplog.clear()
    configure(gemini_api_key="test-key")
    worker_init.send(sender=None)
    assert "No AI provider key" not in caplog.text


def test_the_worker_warns_when_auto_has_two_keys(configure, caplog):
    from celery.signals import worker_init

    def warnings() -> list[str]:
        caplog.clear()
        worker_init.send(sender=None)
        return [r.getMessage() for r in caplog.records if "LLM_PROVIDER" in r.getMessage()]

    configure(groq_api_key="g", gemini_api_key="m")
    [warning] = warnings()
    assert "README.md" in warning and "\n" not in warning

    configure(llm_provider="groq")
    assert warnings() == []
    configure(llm_provider="auto", gemini_api_key="")
    assert warnings() == []
