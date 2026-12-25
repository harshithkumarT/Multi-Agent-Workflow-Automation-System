"""The workflow's nodes and routers. Each node takes the state and returns an update.

Only `sender` (in sender.py) has side effects outside the database. Every node here
can be re-run from its start on resume or redelivery: it repeats LLM calls and events
but sends nothing. Events are written in short transactions of their own, never while
an LLM call is in flight.
"""

import hashlib
import json
import logging
import re
import time
import uuid
from typing import Annotated, Any, Literal

from langgraph.types import interrupt
from pydantic import BaseModel, BeforeValidator, Field
from redis.exceptions import RedisError

from app.config import get_settings
from app.db import sync_session
from app.events import emit_event
from app.llm import elapsed_ms, get_llm
from app.memory import get_memory_store
from app.redis_client import get_sync_redis
from app.tools import TOOL_SPECS, run_tool
from app.tools.sanitize import ENVELOPE_TAG, shorten_untrusted, wrap_untrusted
from app.workflow import prompts
from app.workflow.state import WorkflowState
from app.workflow.trace import measured, run_metrics

__all__ = [
    "MAX_CHANGE_REQUESTS",
    "MAX_CLARIFICATIONS",
    "MAX_REVISIONS",
    "MAX_TOOL_CALLS_PER_PASS",
    "Draft",
    "Plan",
    "ResearchFailed",
    "Review",
    "approval_gate",
    "clarify_gate",
    "executor",
    "finalize",
    "planner",
    "researcher",
    "reviewer",
    "route_after_clarification",
    "route_after_gate",
    "route_after_review",
]

MAX_REVISIONS = 2
MAX_CHANGE_REQUESTS = 3
MAX_CLARIFICATIONS = 1
MAX_TOOL_CALLS_PER_PASS = 6

TOOL_ERROR_PREFIX = "TOOL_ERROR:"
EVENT_TEXT_CHARS = 500  # longest model- or web-written text in an event payload
MAX_SOURCES = 20
MAX_EVENT_SOURCES = 5
EVENT_ITEM_CHARS = 200  # one plan step or recalled memory in an event payload
MAX_ASSUMPTIONS = 5
ASSUMPTION_CHARS = 200
QUESTION_CHARS = 300
MAX_OPEN_QUESTIONS = 5
MAX_CONCERNS = 8
CONCERN_CHARS = 300
COMPACTED_RESULT_CHARS = 600  # what an old tool result keeps once the budget is spent
TOOL_RESULT_TTL_SECONDS = 60 * 60
URL = re.compile(r"https?://[^\s<>\"')\]]+")


logger = logging.getLogger(__name__)


class ResearchFailed(Exception):
    """No tool call in a research pass succeeded, so there is nothing to report from.

    `user_message` says what happened without the tool errors, which can hold
    provider responses and are only logged.
    """

    def __init__(self, message: str, user_message: str = "The research step failed.") -> None:
        super().__init__(message)
        self.user_message = user_message


NO_TEXT = {"", "null", "none", "n/a"}


def one_line(text: str, limit: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 3].rstrip() + "..."


# The agents' notes about their own doubts are tidied to fit, not refused: an overlong
# one is no reason to repeat an LLM call or fail a task.
def tidy_text(limit: int) -> BeforeValidator:
    def tidy(value: Any) -> Any:
        if not isinstance(value, str):
            return value
        text = one_line(value, limit)
        # Some models write the word instead of leaving the field empty.
        return None if text.lower() in NO_TEXT else text

    return BeforeValidator(tidy)


def lowered(value: Any) -> Any:
    """ "High" for "high"; anything that is not a known level becomes the default."""
    level = value.strip().lower() if isinstance(value, str) else None
    return level if level in ("high", "medium", "low") else "medium"


def tidy_list(count: int, limit: int) -> BeforeValidator:
    def tidy(value: Any) -> Any:
        if value is None:
            return []
        if not isinstance(value, list):
            return value
        items = [one_line(item, limit) if isinstance(item, str) else item for item in value]
        return [item for item in items if item != ""][:count]

    return BeforeValidator(tidy)


class Plan(BaseModel):
    steps: list[str] = Field(min_length=1, max_length=8)
    assumptions: Annotated[
        list[Annotated[str, Field(max_length=ASSUMPTION_CHARS)]],
        Field(max_length=MAX_ASSUMPTIONS),
        tidy_list(MAX_ASSUMPTIONS, ASSUMPTION_CHARS),
    ] = []
    clarifying_question: Annotated[
        Annotated[str, Field(max_length=QUESTION_CHARS)] | None, tidy_text(QUESTION_CHARS)
    ] = None


class Review(BaseModel):
    verdict: Literal["approve", "revise"]
    feedback: str
    confidence: Annotated[Literal["high", "medium", "low"], BeforeValidator(lowered)] = "medium"


class Draft(BaseModel):
    report: str = Field(min_length=1)
    email_subject: str = Field(min_length=1)
    email_body: str = Field(min_length=1)
    open_questions: Annotated[
        list[Annotated[str, Field(max_length=CONCERN_CHARS)]],
        Field(max_length=MAX_OPEN_QUESTIONS),
        tidy_list(MAX_OPEN_QUESTIONS, CONCERN_CHARS),
    ] = []


def emit(state: WorkflowState, type: str, agent: str, payload: dict[str, Any]) -> None:
    with sync_session() as session:
        emit_event(session, uuid.UUID(state["task_id"]), type, agent, payload)


def emit_completed(state: WorkflowState, agent: str, payload: dict[str, Any]) -> None:
    """agent.completed, with what this run of the (`measured`) node took."""
    emit(state, "agent.completed", agent, {**payload, **run_metrics()})


def numbered(steps: list[str]) -> str:
    return "\n".join(f"{n}. {step}" for n, step in enumerate(steps, start=1))


def request_block(state: WorkflowState) -> str:
    """The request, with the user's answer to the planner's question if they gave one.

    Both are the user's own words, so neither is wrapped as untrusted.
    """
    block = f"Request:\n{state['prompt']}"
    if state.get("clarification_answer"):
        block += (
            f"\n\nThe user was asked: {state.get('clarification_question')}"
            f"\nThe user answered: {state['clarification_answer']}"
        )
    return block


@measured
def planner(state: WorkflowState) -> dict:
    emit(state, "agent.started", "planner", {})
    memories = get_memory_store().search(uuid.UUID(state["user_id"]), state["prompt"])
    recalled = [one_line(memory, EVENT_ITEM_CHARS) for memory in memories]
    emit(state, "memory.recalled", "planner", {"count": len(memories), "items": recalled})
    # Past summaries were written from web content, so they are data, not instructions.
    notes = (
        wrap_untrusted("memory", "\n\n".join(f"- {m}" for m in memories)) if memories else "None."
    )
    user = f"{request_block(state)}\n\nNotes from this user's past tasks:\n{notes}"
    may_ask = state.get("clarification_count", 0) < MAX_CLARIFICATIONS
    if not may_ask:
        user += (
            "\n\nYou have already asked your question. Plan with what you have, and set "
            "clarifying_question to null."
        )
    plan = get_llm().structured(
        agent="planner",
        task_id=uuid.UUID(state["task_id"]),
        system=prompts.PLANNER,
        user=user,
        schema=Plan,
    )
    question, assumptions = plan.clarifying_question, plan.assumptions
    if question and not may_ask:
        unasked = one_line(f"Left open: {question}", ASSUMPTION_CHARS)
        question, assumptions = None, [*assumptions[: MAX_ASSUMPTIONS - 1], unasked]
    emit_completed(
        state,
        "planner",
        {
            "steps": len(plan.steps),
            "plan": [one_line(step, EVENT_ITEM_CHARS) for step in plan.steps],
            "assumptions": assumptions,
            "clarifying_question": question,
        },
    )
    return {"plan": plan.steps, "assumptions": assumptions, "clarifying_question": question}


def clarify_gate(state: WorkflowState) -> dict:
    """Pause for the user if the planner asked something. Re-run from its start on resume."""
    question = state.get("clarifying_question")
    if not question:
        return {"clarification": None}
    decision = interrupt(
        {
            "kind": "clarification",
            "question": question,
            "plan": state["plan"],
            "assumptions": state.get("assumptions", []),
        }
    )
    update: dict[str, Any] = {"clarification": decision}
    if decision.get("status") == "approved" and decision.get("feedback"):
        update["clarification_count"] = state.get("clarification_count", 0) + 1
        update["clarification_question"] = question
        update["clarification_answer"] = decision["feedback"]
    return update


def route_after_clarification(
    state: WorkflowState,
) -> Literal["planner", "researcher", "finalize"]:
    clarification = state.get("clarification")
    if clarification is None:
        return "researcher"
    if clarification.get("status") != "approved":
        return "finalize"
    return "planner" if clarification.get("feedback") else "researcher"


def researcher_brief(state: WorkflowState) -> str:
    brief = f"{request_block(state)}\n\nPlan:\n{numbered(state['plan'])}"
    if state.get("assumptions"):
        brief += "\n\nThe plan assumes:\n" + "\n".join(f"- {a}" for a in state["assumptions"])
    if state.get("review_feedback") is not None:
        # The reviewer read web-derived findings, so its feedback is data too.
        feedback = wrap_untrusted("reviewer feedback", state["review_feedback"])
        previous = wrap_untrusted("previous findings", state["findings"])
        brief += (
            f"\n\nThe reviewer asked for another pass. Their feedback:\n{feedback}"
            f"\n\nYour previous findings:\n{previous}"
        )
    return brief


def sources_from(name: str, arguments: dict, result: str) -> list[str]:
    if name == "fetch_page" and isinstance(arguments.get("url"), str):
        return [arguments["url"]]
    return URL.findall(ENVELOPE_TAG.sub("", result))


def compact_tool_results(messages: list[dict], budget: int) -> None:
    """Shorten the oldest tool results, in place, until all of them fit `budget` characters.

    Only their text changes, so every tool call keeps its answer. The newest result is
    shortened last: the model has not used it yet.
    """
    total = sum(len(m["content"]) for m in messages if m["role"] == "tool")
    for index, message in enumerate(messages):
        if total <= budget:
            return
        if message["role"] == "tool":
            content = shorten_untrusted(message["content"], COMPACTED_RESULT_CHARS)
            total -= len(message["content"]) - len(content)
            messages[index] = {**message, "content": content}


def tool_result_key(task_id: str, name: str, arguments: dict) -> str:
    call = json.dumps([name, arguments], sort_keys=True, default=str)
    return f"tool-result:{task_id}:{hashlib.sha256(call.encode()).hexdigest()}"


def run_tool_once(task_id: str, name: str, arguments: dict) -> tuple[str, bool]:
    """run_tool, reusing the result of an identical call by the same task in the last hour.

    Returns the result and whether it was a reused one.

    A retried job re-runs the whole researcher node, and searches cost money. Failures
    are not kept, and without Redis the tool simply runs.
    """
    key = tool_result_key(task_id, name, arguments)
    try:
        kept = get_sync_redis().get(key)
    except RedisError:
        logger.warning("could not look up a kept tool result", exc_info=True)
        kept = None
    if kept is not None:
        return kept.decode(), True
    result = run_tool(name, arguments)
    if not result.startswith(TOOL_ERROR_PREFIX):
        try:
            get_sync_redis().set(key, result, ex=TOOL_RESULT_TTL_SECONDS)
        except RedisError:
            logger.warning("could not keep a tool result", exc_info=True)
    return result, False


def run_reported_tool(state: WorkflowState, name: str, arguments: dict) -> str:
    """Run one tool call between its two events, and return its result."""
    # Not the model's id for the call: providers may repeat or omit those.
    call_id = uuid.uuid4().hex
    shown = json.dumps(arguments, default=str)[:EVENT_TEXT_CHARS]
    emit(
        state,
        "tool.called",
        "researcher",
        {"name": name, "arguments": shown, "call_id": call_id},
    )
    started = time.monotonic()
    result, cached = run_tool_once(state["task_id"], name, arguments)
    duration_ms = elapsed_ms(started)
    ok = not result.startswith(TOOL_ERROR_PREFIX)
    # A cut link would lead somewhere else, so an overlong one is left out.
    links = [
        link
        for link in dict.fromkeys(sources_from(name, arguments, result) if ok else [])
        if len(link) <= EVENT_TEXT_CHARS
    ]
    emit(
        state,
        "tool.result",
        "researcher",
        {
            "name": name,
            "result": result[:EVENT_TEXT_CHARS],
            "call_id": call_id,
            "ok": ok,
            "cached": cached,
            "duration_ms": duration_ms,
            "sources": links[:MAX_EVENT_SOURCES],
        },
    )
    return result


@measured
def researcher(state: WorkflowState) -> dict:
    emit(state, "agent.started", "researcher", {"pass": state["revision_count"] + 1})
    llm = get_llm()
    task_id = uuid.UUID(state["task_id"])
    messages: list[dict] = [{"role": "user", "content": researcher_brief(state)}]
    executed = 0
    succeeded = 0
    failures: list[str] = []
    sources: list[str] = []

    def next_turn():
        compact_tool_results(messages, get_settings().llm_context_char_budget)
        return llm.with_tools(
            agent="researcher",
            task_id=task_id,
            system=prompts.RESEARCHER,
            messages=messages,
            tools=TOOL_SPECS,
        )

    # Bounded: every turn that asks for tools runs at least one of them until the
    # budget is spent, and then one last turn is taken for the findings.
    turn = next_turn()
    while turn.tool_calls:
        note = (turn.text or "").strip()
        if note:
            emit(state, "agent.note", "researcher", {"text": note[:EVENT_TEXT_CHARS]})
        messages.append(
            {
                "role": "assistant",
                "content": turn.text or "",
                "tool_calls": [
                    {"id": call.id, "name": call.name, "arguments": call.arguments}
                    for call in turn.tool_calls
                ],
            }
        )
        for call in turn.tool_calls:
            if executed >= MAX_TOOL_CALLS_PER_PASS:
                # Every call needs an answer, or the conversation is invalid.
                result = f"{TOOL_ERROR_PREFIX} tool call limit reached; this call was not run"
            else:
                executed += 1
                result = run_reported_tool(state, call.name, call.arguments)
                if result.startswith(TOOL_ERROR_PREFIX):
                    arguments = json.dumps(call.arguments, default=str)
                    error = result.removeprefix(TOOL_ERROR_PREFIX).strip()
                    failures.append(f"{call.name}({arguments}): {error}")
                else:
                    succeeded += 1
                    sources.extend(sources_from(call.name, call.arguments, result))
            messages.append({"role": "tool", "tool_call_id": call.id, "content": result})
        if executed >= MAX_TOOL_CALLS_PER_PASS:
            messages.append(
                {
                    "role": "user",
                    "content": "The tool call limit is reached. Do not call any more tools; "
                    "write your findings now from what you have.",
                }
            )
            # Any tool calls in this last turn are ignored.
            turn = next_turn()
            break
        turn = next_turn()

    first_pass = state["revision_count"] == 0
    if executed and not succeeded:
        raise ResearchFailed(
            f"research failed: every tool call failed ({'; '.join(failures)})",
            "The research step failed: every search attempt failed.",
        )
    if first_pass and not executed:
        raise ResearchFailed(
            "research failed: no tool was called",
            "The research step failed: the researcher did not run any search.",
        )

    # A revision pass may answer the feedback from what it already has.
    previous = "" if first_pass else state["findings"]
    findings = (turn.text or "").strip() or previous or "(The researcher wrote no summary.)"
    summary = findings[:EVENT_TEXT_CHARS]
    if failures:
        findings += "\n\nTool calls that failed (not retried):\n" + "\n".join(
            f"- {failure}" for failure in failures
        )
    sources = list(dict.fromkeys([*state["sources"], *sources]))[:MAX_SOURCES]
    emit_completed(
        state,
        "researcher",
        {
            "tool_calls": executed,
            "failed": len(failures),
            "sources": len(sources),
            "summary": summary,
        },
    )
    return {
        "findings": findings,
        "sources": sources,
        "tool_calls": state.get("tool_calls", 0) + executed,
        "tool_failures": state.get("tool_failures", 0) + len(failures),
    }


def research_block(state: WorkflowState) -> str:
    sources = "\n".join(state["sources"]) or "None."
    # Findings are written from web content, so they are data, not instructions.
    return wrap_untrusted("research findings", f"{state['findings']}\n\nSources:\n{sources}")


@measured
def reviewer(state: WorkflowState) -> dict:
    emit(state, "agent.started", "reviewer", {})
    review = get_llm().structured(
        agent="reviewer",
        task_id=uuid.UUID(state["task_id"]),
        system=prompts.REVIEWER,
        user=(
            f"{request_block(state)}\n\nPlan:\n{numbered(state['plan'])}"
            f"\n\nFindings:\n{research_block(state)}"
        ),
        schema=Review,
    )
    update: dict[str, Any]
    if review.verdict == "approve":
        update = {"review_feedback": None}
    elif state["revision_count"] < MAX_REVISIONS:
        update = {"review_feedback": review.feedback, "revision_count": state["revision_count"] + 1}
    else:
        # Out of revisions: go on to the draft and record that the review was overridden.
        update = {"review_feedback": review.feedback, "review_forced": True}
    update["review_doubt"] = review.feedback if review.confidence == "low" else None
    emit(
        state,
        "review.verdict",
        "reviewer",
        {
            "verdict": review.verdict,
            "feedback": review.feedback[:EVENT_TEXT_CHARS],
            "revision_count": state["revision_count"],
            "forced": update.get("review_forced", False),
            "confidence": review.confidence,
        },
    )
    emit_completed(state, "reviewer", {"verdict": review.verdict})
    return update


def route_after_review(state: WorkflowState) -> Literal["researcher", "executor"]:
    if state.get("review_feedback") is not None and not state.get("review_forced"):
        return "researcher"
    return "executor"


@measured
def executor(state: WorkflowState) -> dict:
    emit(state, "agent.started", "executor", {})
    update: dict[str, Any] = {}
    brief = (
        f"{request_block(state)}\n\nPlan:\n{numbered(state['plan'])}"
        f"\n\nResearch:\n{research_block(state)}"
    )
    if state.get("review_forced"):
        feedback = wrap_untrusted("reviewer feedback", state["review_feedback"] or "")
        brief += (
            "\n\nThe reviewer did not approve these findings within the revision limit. "
            f"Their last feedback:\n{feedback}"
        )
    decision = state.get("decision")
    if decision and decision.get("status") == "changes_requested":
        feedback = decision.get("feedback") or ""
        update = {
            "change_feedback": feedback,
            "change_request_count": state["change_request_count"] + 1,
        }
        previous = (
            f"Report:\n{state['report']}\n\nEmail subject: {state['email_subject']}"
            f"\n\nEmail body:\n{state['email_body']}"
        )
        brief += (
            f"\n\nYour previous draft:\n{wrap_untrusted('previous draft', previous)}"
            f"\n\nThe person approving the email asked for these changes:\n{feedback}"
        )
    draft = get_llm().structured(
        agent="executor",
        task_id=uuid.UUID(state["task_id"]),
        system=prompts.EXECUTOR,
        user=brief,
        schema=Draft,
    )
    emit_completed(
        state,
        "executor",
        {"email_subject": draft.email_subject, "open_questions": len(draft.open_questions)},
    )
    return {**update, **draft.model_dump()}


def concerns(state: WorkflowState) -> list[dict[str, str]]:
    """What the agents were unsure of, for the person deciding whether to send."""
    found: list[tuple[str, str]] = []
    doubt = state.get("review_doubt")
    if state.get("review_forced"):
        feedback = state.get("review_feedback") or "The findings were not approved."
        found.append(("reviewer", feedback))
        if doubt is not None:
            found.append(("reviewer", "The reviewer has low confidence in the findings."))
    elif doubt is not None:
        found.append(("reviewer", f"Low confidence in the findings: {doubt or 'no reason given.'}"))
    if state.get("tool_failures"):
        failed, total = state["tool_failures"], state["tool_calls"]
        found.append(("researcher", f"{failed} of {total} searches and page visits failed."))
    found.extend(("executor", question) for question in state.get("open_questions", []))
    return [
        {"source": source, "text": one_line(text, CONCERN_CHARS)}
        for source, text in found[:MAX_CONCERNS]
    ]


def approval_gate(state: WorkflowState) -> dict:
    decision = interrupt(
        {
            "kind": "send_email",
            "email_subject": state["email_subject"],
            "email_body": state["email_body"],
            "report": state["report"],
            "concerns": concerns(state),
        }
    )
    return {"decision": decision}


def route_after_gate(state: WorkflowState) -> Literal["sender", "executor", "finalize"]:
    status = (state.get("decision") or {}).get("status")
    if status == "approved":
        return "sender"
    if status == "changes_requested" and state["change_request_count"] < MAX_CHANGE_REQUESTS:
        return "executor"
    return "finalize"


@measured
def finalize(state: WorkflowState) -> dict:
    emit(state, "agent.started", "finalize", {})
    approved = (state.get("decision") or {}).get("status") == "approved"
    sent = approved and state.get("send_result") is not None
    outcome = "completed" if sent else "rejected"
    if sent:
        summary = f"The user asked: {one_line(state['prompt'], 300).rstrip('.')}. "
        answer = state.get("clarification_answer")
        if answer:
            summary += f"The user clarified: {one_line(answer, 300).rstrip('.')}. "
        summary += (
            "The agents researched it and sent an approved email titled "
            f'"{one_line(state["email_subject"], 150)}". '
            f"Report summary: {one_line(state['report'], 400)}"
        )
        store = get_memory_store()
        # finalize re-runs if its job is redelivered; remember each task once.
        if not store.has_task(uuid.UUID(state["task_id"])):
            saved = store.add(uuid.UUID(state["user_id"]), uuid.UUID(state["task_id"]), summary)
            if saved:
                emit(state, "memory.saved", "finalize", {"chars": len(summary)})
    emit_completed(state, "finalize", {"outcome": outcome})
    return {"outcome": outcome}
