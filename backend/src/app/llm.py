"""The LLM client the agents call, with per-call usage and cost recording.

Every provider call inserts one `llm_calls` row and adds its tokens and cost to
the task's running totals, in a short transaction of its own.
"""

import json
import logging
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from decimal import Decimal
from functools import lru_cache
from typing import Any, Protocol

import groq
import httpx
import httpx2
from google.genai import errors as genai_errors
from langchain_core.exceptions import (
    ContextOverflowError,
    ModelAuthenticationError,
    ModelConnectionError,
    ModelPermissionDeniedError,
)
from langchain_core.messages import (
    AIMessage,
    BaseMessage,
    HumanMessage,
    SystemMessage,
    ToolMessage,
)
from langchain_google_genai import ChatGoogleGenerativeAI
from langchain_groq import ChatGroq
from pydantic import BaseModel, ValidationError
from sqlalchemy import update

from app import logging as log_context
from app.config import Settings, get_settings
from app.db import sync_session
from app.models import LlmCall, Task

REQUEST_TIMEOUT_SECONDS = 60
PROVIDER_MAX_RETRIES = 2

# USD per million (input, output) tokens.
PRICES_PER_MTOK: dict[str, tuple[Decimal, Decimal]] = {
    "llama-3.3-70b-versatile": (Decimal("0.59"), Decimal("0.79")),
    "openai/gpt-oss-120b": (Decimal("0.15"), Decimal("0.75")),
    "gemini-3.5-flash-lite": (Decimal("0.30"), Decimal("2.50")),
}

LLM_NOT_CONFIGURED_MESSAGE = (
    "No AI provider key is configured. Add GROQ_API_KEY or GEMINI_API_KEY to backend/.env "
    "and restart."
)

logger = logging.getLogger(__name__)


class LLMOutputError(Exception):
    """The model's output did not match the expected structure, even after a retry."""


class LLMNotConfigured(Exception):
    """The chosen provider has no API key."""

    def __init__(self) -> None:
        super().__init__(LLM_NOT_CONFIGURED_MESSAGE)


class LLMAuthError(Exception):
    """The provider rejected the API key, or the key may not use the model."""


class LLMRequestTooLarge(Exception):
    """The request exceeds the model's context or the plan's per-minute token limit."""


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    parameters: dict[str, Any]  # JSON Schema for the arguments object


@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any]


@dataclass(frozen=True)
class ToolTurn:
    text: str | None
    tool_calls: list[ToolCall] = field(default_factory=list)


class LLM(Protocol):
    def complete(self, *, agent: str, task_id: uuid.UUID, system: str, user: str) -> str: ...

    def structured[T: BaseModel](
        self, *, agent: str, task_id: uuid.UUID, system: str, user: str, schema: type[T]
    ) -> T: ...

    def with_tools(
        self,
        *,
        agent: str,
        task_id: uuid.UUID,
        system: str,
        messages: list[dict],
        tools: list[ToolSpec],
    ) -> ToolTurn:
        """`messages` are chat dicts: {"role": "user" | "assistant" | "tool", "content": ...};
        an assistant turn may carry "tool_calls" as [{"id", "name", "arguments"}], and
        a tool result carries the "tool_call_id" it answers."""
        ...


def cost_usd(model: str, input_tokens: int, output_tokens: int) -> Decimal:
    prices = PRICES_PER_MTOK.get(model)
    if prices is None:
        logger.warning("no price for model %r; recording its cost as 0", model)
        return Decimal(0)
    price_in, price_out = prices
    return (
        Decimal(input_tokens) / 1_000_000 * price_in
        + Decimal(output_tokens) / 1_000_000 * price_out
    )


@dataclass(frozen=True)
class CallUsage:
    model: str
    input_tokens: int
    output_tokens: int
    cost_usd: Decimal


_collected: ContextVar[list[CallUsage] | None] = ContextVar("collected_usage", default=None)


@contextmanager
def collect_usage() -> Iterator[list[CallUsage]]:
    """Collect the usage `record_usage` stores inside the block, in this context only."""
    calls: list[CallUsage] = []
    token = _collected.set(calls)
    try:
        yield calls
    finally:
        _collected.reset(token)


def record_usage(
    *,
    task_id: uuid.UUID,
    agent: str,
    model: str,
    input_tokens: int,
    output_tokens: int,
    latency_ms: int,
) -> None:
    """Insert the call and add it to the task totals, in one short transaction.

    The totals are incremented in SQL, so concurrent calls never lose an update.
    """
    cost = cost_usd(model, input_tokens, output_tokens)
    with sync_session() as session:
        session.add(
            LlmCall(
                task_id=task_id,
                agent=agent,
                model=model,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                cost_usd=cost,
                latency_ms=latency_ms,
            )
        )
        session.execute(
            update(Task)
            .where(Task.id == task_id)
            .values(
                total_input_tokens=Task.total_input_tokens + input_tokens,
                total_output_tokens=Task.total_output_tokens + output_tokens,
                cost_usd=Task.cost_usd + cost,
            )
        )
        session.commit()
    calls = _collected.get()
    if calls is not None:
        calls.append(CallUsage(model, input_tokens, output_tokens, cost))


def schema_instructions(schema: type[BaseModel]) -> str:
    return (
        "\n\nRespond with a single JSON object, and nothing else, that matches this "
        f"JSON Schema:\n{json.dumps(schema.model_json_schema())}"
    )


def retry_message(error: Exception) -> str:
    return (
        "Your previous answer did not match the required JSON Schema. "
        f"Error:\n{error}\nRespond again with only the corrected JSON object."
    )


def tool_retry_message(error: Exception | str | None) -> str:
    return (
        "Your previous tool call was malformed. "
        f"Error:\n{error}\nCall the tool again with arguments that are a valid JSON object "
        "matching its parameters."
    )


def parse_structured[T: BaseModel](raw: str | dict | BaseModel, schema: type[T]) -> T:
    """Validate a model answer; raises pydantic.ValidationError (bad JSON included)."""
    if isinstance(raw, schema):
        return raw
    if isinstance(raw, str):
        return schema.model_validate_json(raw)
    if isinstance(raw, BaseModel):
        raw = raw.model_dump()
    return schema.model_validate(raw)


class ChatModelLLM:
    """The LLM protocol on top of a LangChain chat model; one subclass per provider.

    `chat` answers freely, `json_chat` is the same model held to JSON output.
    """

    def __init__(self, model: str, chat: Any, json_chat: Any) -> None:
        self.model = model
        self._chat = chat
        self._json_chat = json_chat

    def _rejected_json(self, error: Exception) -> bool:
        """Whether the provider itself refused the model's output as invalid JSON."""
        return False

    def _rejected_tool_call(self, error: Exception) -> bool:
        """Whether the provider itself refused a tool call the model generated."""
        return False

    def _malformed_tool_call(self, reply: AIMessage) -> str | None:
        """What is wrong with the reply's tool calls, if anything."""
        if not reply.invalid_tool_calls:
            return None
        return "; ".join(
            f"{call.get('name')}: {call.get('error') or 'invalid arguments'}"
            for call in reply.invalid_tool_calls
        )

    def _translate(self, error: Exception) -> Exception:
        """The error to raise for a failed call: one of this module's, or `error` itself."""
        return error

    def complete(self, *, agent: str, task_id: uuid.UUID, system: str, user: str) -> str:
        reply = self._invoke(
            self._chat, agent, task_id, [SystemMessage(system), HumanMessage(user)]
        )
        return str(reply.text)

    def structured[T: BaseModel](
        self, *, agent: str, task_id: uuid.UUID, system: str, user: str, schema: type[T]
    ) -> T:
        messages: list[BaseMessage] = [
            SystemMessage(system + schema_instructions(schema)),
            HumanMessage(user),
        ]
        last_error: Exception | None = None
        for _attempt in range(2):
            try:
                reply = self._invoke(self._json_chat, agent, task_id, messages)
            except Exception as error:
                if not self._rejected_json(error):
                    raise
                last_error = error
                continue
            answer = str(reply.text)
            try:
                return parse_structured(answer, schema)
            except ValidationError as error:
                last_error = error
                messages = [*messages, AIMessage(answer), HumanMessage(retry_message(error))]
        raise LLMOutputError(
            f"{agent}: output did not match {schema.__name__} after a retry: {last_error}"
        ) from last_error

    def with_tools(
        self,
        *,
        agent: str,
        task_id: uuid.UUID,
        system: str,
        messages: list[dict],
        tools: list[ToolSpec],
    ) -> ToolTurn:
        chat = self._chat.bind_tools([openai_tool(spec) for spec in tools])
        conversation = [SystemMessage(system), *map(to_langchain, messages)]
        last_error: Exception | str | None = None
        for _attempt in range(2):
            try:
                reply = self._invoke(chat, agent, task_id, conversation)
            except Exception as error:
                # Arguments that are valid JSON but not an object ([1], "x") fail
                # langchain's AIMessage validation while the reply is parsed.
                if not (isinstance(error, ValidationError) or self._rejected_tool_call(error)):
                    raise
                last_error = error
            else:
                last_error = self._malformed_tool_call(reply)
                if last_error is None:
                    return ToolTurn(
                        text=str(reply.text) or None,
                        tool_calls=[
                            ToolCall(id=call["id"] or "", name=call["name"], arguments=call["args"])
                            for call in reply.tool_calls
                        ],
                    )
            conversation = [*conversation, HumanMessage(tool_retry_message(last_error))]
        raise LLMOutputError(f"{agent}: malformed tool call after a retry: {last_error}") from (
            last_error if isinstance(last_error, Exception) else None
        )

    def _invoke(
        self, chat: Any, agent: str, task_id: uuid.UUID, messages: list[BaseMessage]
    ) -> AIMessage:
        with log_context.bind(task_id=task_id, agent=agent):
            started = time.monotonic()
            try:
                reply: AIMessage = chat.invoke(messages)
            except Exception as error:
                self._record_failed_call(agent, task_id, started)
                translated = self._translate(error)
                if translated is error:
                    raise
                raise translated from error
            latency_ms = elapsed_ms(started)
            usage = reply.usage_metadata
            if usage is None:
                logger.warning("model reply carried no usage metadata; recording 0 tokens")
            record_usage(
                task_id=task_id,
                agent=agent,
                model=self.model,
                input_tokens=usage["input_tokens"] if usage else 0,
                output_tokens=usage["output_tokens"] if usage else 0,
                latency_ms=latency_ms,
            )
        return reply

    def _record_failed_call(self, agent: str, task_id: uuid.UUID, started: float) -> None:
        """A failed call still costs latency and counts as a call; never mask its error."""
        try:
            record_usage(
                task_id=task_id,
                agent=agent,
                model=self.model,
                input_tokens=0,
                output_tokens=0,
                latency_ms=elapsed_ms(started),
            )
        except Exception:
            logger.exception("could not record failed LLM call")


class GroqLLM(ChatModelLLM):
    def __init__(self, settings: Settings, *, http_client: httpx.Client | None = None) -> None:
        chat = ChatGroq(
            model=settings.groq_model,
            api_key=settings.groq_api_key,
            timeout=REQUEST_TIMEOUT_SECONDS,
            max_retries=PROVIDER_MAX_RETRIES,
            temperature=0,
            http_client=http_client,
        )
        json_chat = chat.bind(response_format={"type": "json_object"})
        super().__init__(settings.groq_model, chat, json_chat)

    def _rejected_json(self, error: Exception) -> bool:
        return provider_error_code(error) == "json_validate_failed"

    def _rejected_tool_call(self, error: Exception) -> bool:
        return provider_error_code(error) == "tool_use_failed"

    def _translate(self, error: Exception) -> Exception:
        if isinstance(error, groq.AuthenticationError | groq.PermissionDeniedError):
            return LLMAuthError(f"Groq rejected the API key ({error.status_code})")
        if isinstance(error, ContextOverflowError) or (
            isinstance(error, groq.APIStatusError)
            # A request above the per-minute token limit never fits, however long the
            # wait, so it is not an ordinary rate limit even when it is sent as a 429.
            and (error.status_code == 413 or "request too large" in str(error).lower())
        ):
            return LLMRequestTooLarge(f"Groq refused the request as too large: {error}")
        return error


class GeminiLLM(ChatModelLLM):
    """Gemini through the Gemini Developer API (an AI Studio key, not Vertex AI)."""

    # Finish reasons of a reply that holds no usable tool call because the model
    # generated one the API could not parse or did not expect.
    BAD_TOOL_CALL_REASONS = frozenset({"MALFORMED_FUNCTION_CALL", "UNEXPECTED_TOOL_CALL"})

    def __init__(self, settings: Settings, *, transport: Any = None) -> None:
        # No temperature: the current Flash models use fixed sampling and ignore it.
        chat = ChatGoogleGenerativeAI(
            model=settings.gemini_model,
            api_key=settings.gemini_api_key,
            vertexai=False,
            use_interactions_api=False,
            timeout=REQUEST_TIMEOUT_SECONDS,
            max_retries=PROVIDER_MAX_RETRIES + 1,  # counts attempts, not retries
            client_args={"transport": transport} if transport is not None else None,
        )
        json_chat = chat.bind(response_mime_type="application/json")
        super().__init__(settings.gemini_model, chat, json_chat)

    def _malformed_tool_call(self, reply: AIMessage) -> str | None:
        reason = reply.response_metadata.get("finish_reason")
        if reason in self.BAD_TOOL_CALL_REASONS and not reply.tool_calls:
            return str(reason)
        return super()._malformed_tool_call(reply)

    def _translate(self, error: Exception) -> Exception:
        if isinstance(error, ModelAuthenticationError | ModelPermissionDeniedError) or (
            # Gemini answers a wrong or expired key with 400, not 401.
            "API_KEY_INVALID" in {detail.get("reason") for detail in gemini_error_details(error)}
        ):
            return LLMAuthError("Gemini rejected the API key")
        source = gemini_api_error(error)
        if isinstance(error, ContextOverflowError) or (source is not None and source.code == 413):
            return LLMRequestTooLarge(f"Gemini refused the request as too large: {error}")
        if isinstance(error, httpx.TransportError | httpx2.TransportError):
            return ModelConnectionError(f"could not reach Gemini: {type(error).__name__}")
        return error


def elapsed_ms(started: float) -> int:
    return round((time.monotonic() - started) * 1000)


def provider_error_code(error: Exception) -> str | None:
    """The `code` in the body of a Groq 400, e.g. "json_validate_failed"."""
    if not isinstance(error, groq.BadRequestError):
        return None
    body = error.body if isinstance(error.body, dict) else {}
    detail = body.get("error", body)
    return detail.get("code") if isinstance(detail, dict) else None


def gemini_api_error(error: BaseException) -> genai_errors.APIError | None:
    """The Google SDK's error, which holds the status and body, behind `error`."""
    # langchain raises its own class from the SDK's error.
    source = error if isinstance(error, genai_errors.APIError) else error.__cause__
    return source if isinstance(source, genai_errors.APIError) else None


def gemini_error_details(error: BaseException) -> list[dict[str, Any]]:
    """The `error.details` entries of a Gemini API error (ErrorInfo, RetryInfo, ...)."""
    source = gemini_api_error(error)
    if source is None or not isinstance(source.details, dict):
        return []
    body = source.details.get("error", source.details)
    details = body.get("details") if isinstance(body, dict) else None
    return [d for d in details if isinstance(d, dict)] if isinstance(details, list) else []


def openai_tool(spec: ToolSpec) -> dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": spec.name,
            "description": spec.description,
            "parameters": spec.parameters,
        },
    }


def to_langchain(message: dict) -> BaseMessage:
    role = message["role"]
    content = message.get("content") or ""
    if role == "user":
        return HumanMessage(content)
    if role == "assistant":
        return AIMessage(
            content,
            tool_calls=[
                {"id": call["id"], "name": call["name"], "args": call["arguments"]}
                for call in message.get("tool_calls", [])
            ],
        )
    if role == "tool":
        return ToolMessage(content, tool_call_id=message["tool_call_id"])
    raise ValueError(f"unsupported message role {role!r}")


class FakeLLM:
    """Scripted stand-in for tests. No network and no usage rows.

    `script` maps an agent name to the values its calls return, in order: a str
    for `complete`, a schema instance, dict or JSON string for `structured`, a
    ToolTurn for `with_tools`. A scripted Exception instance is raised instead.
    `structured` retries once on a validation failure, like the real clients.
    """

    def __init__(self, script: dict[str, list]) -> None:
        self.script = {agent: list(values) for agent, values in script.items()}
        self.calls: list[dict[str, Any]] = []

    def complete(self, *, agent: str, task_id: uuid.UUID, system: str, user: str) -> str:
        return self._next("complete", agent, task_id=task_id, system=system, user=user)

    def structured[T: BaseModel](
        self, *, agent: str, task_id: uuid.UUID, system: str, user: str, schema: type[T]
    ) -> T:
        last_error: ValidationError | None = None
        for _attempt in range(2):
            raw = self._next(
                "structured", agent, task_id=task_id, system=system, user=user, schema=schema
            )
            try:
                return parse_structured(raw, schema)
            except ValidationError as error:
                last_error = error
        raise LLMOutputError(
            f"{agent}: output did not match {schema.__name__} after a retry: {last_error}"
        ) from last_error

    def with_tools(
        self,
        *,
        agent: str,
        task_id: uuid.UUID,
        system: str,
        messages: list[dict],
        tools: list[ToolSpec],
    ) -> ToolTurn:
        # Reject history the real clients would reject.
        [to_langchain(message) for message in messages]
        turn: ToolTurn = self._next(
            "with_tools",
            agent,
            task_id=task_id,
            system=system,
            messages=[dict(m) for m in messages],
            tools=list(tools),
        )
        return replace(turn, text=None) if turn.text == "" else turn

    def _next(self, method: str, agent: str, **arguments: Any) -> Any:
        self.calls.append({"method": method, "agent": agent, **arguments})
        values = self.script.get(agent)
        assert values, f"FakeLLM has no scripted value left for agent {agent!r}"
        value = values.pop(0)
        if isinstance(value, Exception):
            raise value
        return value


_override: LLM | None = None


def build_llm(settings: Settings) -> LLM:
    """The client of the chosen provider; raises LLMNotConfigured if it has no key."""
    match settings.active_llm_provider:
        case "groq":
            return GroqLLM(settings)
        case "gemini":
            return GeminiLLM(settings)
    raise LLMNotConfigured


@lru_cache
def _provider_llm() -> LLM:
    # One client per process, so its HTTP connection pool is reused.
    return build_llm(get_settings())


def get_llm() -> LLM:
    return _override if _override is not None else _provider_llm()


def llm_configured() -> bool:
    """Whether get_llm() has a provider to return, without building its client."""
    return _override is not None or get_settings().active_llm_provider is not None


def set_llm_for_tests(llm: LLM | None) -> None:
    """Make get_llm() return `llm`; None restores the real client."""
    global _override
    _override = llm
