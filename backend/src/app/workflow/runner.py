"""Run one segment of a task's workflow: from where its checkpoint stands to the next pause.

A segment ends at a gate (the planner's question or the send approval: the task waits
for a human, holding no worker) or at the end of the graph. Each
segment is a Celery job; see app.worker.

Safety on redelivery and concurrency:
- A session-level advisory lock on the task is held for the whole segment, so two
  jobs for one task never run the graph at once; the second returns straight away.
- The graph is checkpointed in Postgres after every step (durability "sync"), so a
  job redelivered after a crash continues from the last finished step.
- Status writes are short transactions guarded by the status they expect, so a task
  cancelled mid-segment stays cancelled. The graph (and its LLM calls) never runs
  while a transaction on the task's row is open.
- Terminal events are final: a retryable error leaves the task `running` for the
  next attempt, unless this is the last attempt.
"""

import logging
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import groq
import psycopg
import redis.exceptions
from langchain_core.exceptions import (
    ModelAPIError,
    ModelConnectionError,
    ModelRateLimitError,
    ModelTimeoutError,
)
from langgraph.checkpoint.postgres import PostgresSaver
from langgraph.types import Command, Interrupt
from pydantic import ValidationError
from sqlalchemy import select, text, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app import locks
from app.db import get_sync_engine, psycopg_dsn, sync_session
from app.events import emit_event
from app.llm import (
    LLM_NOT_CONFIGURED_MESSAGE,
    LLMAuthError,
    LLMNotConfigured,
    LLMOutputError,
    LLMRequestTooLarge,
)
from app.logging import bind
from app.mailer import MailError, MailRejected
from app.models import Approval, ApprovalStatus, Task, TaskStatus
from app.redis_client import get_sync_redis
from app.workflow.graph import build_graph
from app.workflow.nodes import ResearchFailed
from app.workflow.sender import ApprovalMissing
from app.workflow.state import new_state

logger = logging.getLogger(__name__)


class SegmentError(Exception):
    """The checkpoint is not in a state this segment can continue from."""


class TaskBusy(Exception):
    """Another job holds the task's lock, and this job still has work to do."""


# Rate limited (429) or a provider-side failure (5xx): worth waiting for. Groq's SDK
# classes, and LangChain's provider-neutral ones, which the Gemini client raises.
PROVIDER_BUSY_ERRORS: tuple[type[Exception], ...] = (
    groq.RateLimitError,
    groq.InternalServerError,
    ModelRateLimitError,
    ModelAPIError,
)
# Transient: the job is retried with backoff, and the task stays `running` meanwhile.
RETRYABLE_ERRORS: tuple[type[BaseException], ...] = (
    OperationalError,
    psycopg.OperationalError,
    MailError,
    ConnectionError,
    redis.exceptions.ConnectionError,
    redis.exceptions.TimeoutError,
    groq.APIConnectionError,
    ModelConnectionError,
    ModelTimeoutError,
    *PROVIDER_BUSY_ERRORS,
)
# Retrying cannot help: the task fails and the job ends normally.
DETERMINISTIC_ERRORS: tuple[type[Exception], ...] = (
    LLMOutputError,
    LLMNotConfigured,
    LLMAuthError,
    LLMRequestTooLarge,
    MailRejected,
    ResearchFailed,
    ApprovalMissing,
    ValidationError,
    SegmentError,
)

TERMINAL_STATUSES = frozenset(
    {TaskStatus.COMPLETED, TaskStatus.REJECTED, TaskStatus.FAILED, TaskStatus.CANCELLED}
)
OUTCOME_EVENTS = {TaskStatus.COMPLETED: "task.completed", TaskStatus.REJECTED: "task.rejected"}
ERROR_EVENT_CHARS = 500

# What the user sees in tasks.error. Exception text can hold provider responses,
# connection strings or prompt fragments, so it is logged and never stored.
INTERNAL_ERROR_MESSAGE = "An internal error stopped this task."
UNAVAILABLE_MESSAGE = "A service this task depends on was unavailable. Try again later."
PROVIDER_BUSY_MESSAGE = (
    "The AI provider is busy. The task was retried but could not finish; please try again shortly."
)
USER_ERROR_MESSAGES = {
    "LLMOutputError": "The AI model returned output in an unexpected format, even after a retry.",
    "LLMNotConfigured": LLM_NOT_CONFIGURED_MESSAGE,
    "LLMAuthError": "The AI provider rejected the API key. Check it in backend/.env.",
    "LLMRequestTooLarge": (
        "The request was too large for the AI provider's plan limit. Use a provider or plan "
        "with a higher token limit (Gemini works on the free tier), or shorten the request."
    ),
    "MailError": "The email could not be sent because the mail server was unavailable.",
    "MailRejected": (
        "The mail server refused the email (for example, the recipient address does not "
        "exist or the sender is not allowed), so it was not sent."
    ),
    "ApprovalMissing": "The approval for this task could not be found, so nothing was sent.",
    "SegmentError": "The task could not continue from where it stopped.",
}
NOT_FOUND = "not_found"
_NOTHING_TO_RUN = object()

_TRY_LOCK = text(f"SELECT pg_try_advisory_lock({locks.TASK_SEGMENT}, hashtext(:key))")
_UNLOCK = text(f"SELECT pg_advisory_unlock({locks.TASK_SEGMENT}, hashtext(:key))")
_SETUP_KEY = "hashtext('langgraph_checkpointer_setup')"
_SETUP_LOCK = f"SELECT pg_advisory_lock({locks.CHECKPOINTER_SETUP}, {_SETUP_KEY})"
_SETUP_UNLOCK = f"SELECT pg_advisory_unlock({locks.CHECKPOINTER_SETUP}, {_SETUP_KEY})"


def setup_checkpointer() -> None:
    """Create or migrate LangGraph's checkpoint tables. Safe to run from many workers."""
    with PostgresSaver.from_conn_string(psycopg_dsn()) as saver:
        saver.conn.execute(_SETUP_LOCK)
        try:
            saver.setup()
        finally:
            saver.conn.execute(_SETUP_UNLOCK)


@contextmanager
def task_lock(task_id: uuid.UUID) -> Iterator[bool]:
    """Hold the task's advisory lock for the block; yields whether it was acquired.

    The lock lives on a connection of its own in autocommit mode, so it never keeps
    a transaction open while the graph runs.
    """
    connection = get_sync_engine().connect().execution_options(isolation_level="AUTOCOMMIT")
    key = {"key": str(task_id)}
    acquired = False
    try:
        acquired = bool(connection.scalar(_TRY_LOCK, key))
        yield acquired
    finally:
        released = False
        try:
            if acquired:
                released = bool(connection.scalar(_UNLOCK, key))
        except Exception:
            logger.exception("could not release the lock on task %s", task_id)
        finally:
            # Runs even if the unlock is interrupted (KeyboardInterrupt, a time limit).
            if acquired and not released:
                # A session lock outlives the checkout: never pool a connection holding it.
                connection.invalidate()
            connection.close()


def current_status(task_id: uuid.UUID) -> str:
    with sync_session() as session:
        status = session.scalar(select(Task.status).where(Task.id == task_id))
        session.commit()
    return NOT_FOUND if status is None else status.value


def resume_decision(task_id: uuid.UUID, approval_id: str) -> dict | None:
    """The decision to resume `task_id` with, from its decided approval; None if there is none."""
    try:
        approval_uuid = uuid.UUID(approval_id)
    except (TypeError, ValueError):
        return None
    with sync_session() as session:
        approval = session.scalar(
            select(Approval).where(Approval.id == approval_uuid, Approval.task_id == task_id)
        )
        session.commit()
    if approval is None or approval.status == ApprovalStatus.PENDING:
        return None
    return {
        "approval_id": str(approval.id),
        "status": approval.status.value,
        "feedback": approval.feedback,
    }


def run_segment(
    task_id: uuid.UUID, resume: dict | None = None, *, final_attempt: bool = False
) -> str:
    """Run the task's graph to its next pause or its end; return the task's status.

    `resume` is the human decision to answer the gate the task is paused at with. On a retryable
    error the exception propagates and the task stays `running`, unless
    `final_attempt` is set, in which case the task is marked `failed` first.
    Raises TaskBusy if another job holds the task and this one still has work to do.
    """
    with bind(task_id=task_id):
        try:
            return _run_segment(task_id, resume)
        except TaskBusy:
            raise
        except RETRYABLE_ERRORS as error:
            if final_attempt:
                _fail_safely(task_id, error)
            else:
                logger.warning("task %s hit a retryable error", task_id, exc_info=True)
            raise
        except DETERMINISTIC_ERRORS as error:
            logger.warning("task %s failed", task_id, exc_info=True)
            # If recording the failure fails, that (retryable) error propagates and the
            # job is retried, rather than leaving the task `running` with nothing queued.
            return _fail(task_id, error)
        except Exception as error:
            # Not retried either; keep the traceback for the job's own failure record.
            logger.exception("task %s failed unexpectedly", task_id)
            _fail_safely(task_id, error)
            raise


def _run_segment(task_id: uuid.UUID, resume: dict | None) -> str:
    with task_lock(task_id) as acquired:
        if not acquired:
            return _while_locked(task_id, resume)
        task = _start(task_id, resume)
        if isinstance(task, str):
            return task
        _forget_reconciles(task_id)
        return _run_graph(task, resume)


def reconcile_count_key(task_id: uuid.UUID) -> str:
    """Redis key counting the reconciler's re-enqueues of the task (see app.worker)."""
    return f"reconcile-count:{task_id}"


def _forget_reconciles(task_id: uuid.UUID) -> None:
    """A segment has started: the task is making progress, so its reconcile count restarts.

    Only a task that keeps getting stuck without ever starting a segment reaches the cap;
    one that merely waited in a long queue does not. A Redis error is logged, not raised.
    """
    try:
        get_sync_redis().delete(reconcile_count_key(task_id))
    except redis.exceptions.RedisError:
        logger.warning("could not reset the reconcile count of task %s", task_id, exc_info=True)


def _while_locked(task_id: uuid.UUID, resume: dict | None) -> str:
    """Another job holds the task. Raise TaskBusy if this job has work left for later.

    It has, if the task is still queued (a run job) or its newest approval is the
    decided one this job carries (a resume job, possibly enqueued while the job that
    recorded the approval was still releasing the lock). Otherwise it is a duplicate.
    This job does not own the task, so nothing here may fail it: if the check itself
    errors, the job is simply retried as busy.
    """
    try:
        status, busy = _lock_miss_verdict(task_id, resume)
    except Exception as error:
        raise TaskBusy(f"task {task_id} is locked and its state is unknown") from error
    if busy:
        raise TaskBusy(f"task {task_id} is being run by another job")
    if status not in (NOT_FOUND, *TERMINAL_STATUSES):
        logger.info("task %s is already being run; skipping a duplicate job", task_id)
    return status


def _lock_miss_verdict(task_id: uuid.UUID, resume: dict | None) -> tuple[str, bool]:
    """(status, whether this job still has work to do) for a task another job holds."""
    with sync_session() as session:
        status = session.scalar(select(Task.status).where(Task.id == task_id))
        if status is None:
            return NOT_FOUND, False
        if status in TERMINAL_STATUSES:
            return status.value, False
        if resume is None:
            busy = status == TaskStatus.QUEUED
        else:
            busy = _is_latest_decision(session, task_id, resume)
        session.commit()
    return status.value, busy


def _start(task_id: uuid.UUID, resume: dict | None) -> Task | str:
    """Mark the task `running`; or return the status to report if there is nothing to run."""
    with sync_session() as session:
        task = session.scalar(
            select(Task).where(Task.id == task_id).with_for_update(key_share=True)
        )
        if task is None:
            logger.warning("task %s does not exist", task_id)
            return NOT_FOUND
        previous = task.status
        if previous in TERMINAL_STATUSES:
            return previous.value
        if previous == TaskStatus.AWAITING_APPROVAL and resume is None:
            return previous.value  # a duplicate run job; only a decision moves it on
        if resume is not None and not _is_latest_decision(session, task_id, resume):
            logger.info("ignoring a stale resume for task %s", task_id)
            return previous.value
        task.status = TaskStatus.RUNNING
        if previous == TaskStatus.QUEUED:
            emit_event(session, task_id, "task.started")  # commits the status too
        else:
            session.commit()
    return task


def _is_latest_decision(session: Session, task_id: uuid.UUID, resume: dict) -> bool:
    """Whether `resume` answers the task's newest approval, which has been decided."""
    latest = session.scalars(
        select(Approval)
        .where(Approval.task_id == task_id)
        .order_by(Approval.created_at.desc(), Approval.id.desc())
        .limit(1)
    ).first()
    return (
        latest is not None
        and latest.status != ApprovalStatus.PENDING
        and str(latest.id) == str(resume.get("approval_id"))
    )


def _run_graph(task: Task, resume: dict | None) -> str:
    config = {"configurable": {"thread_id": str(task.id)}}
    with PostgresSaver.from_conn_string(psycopg_dsn()) as saver:
        graph = build_graph(saver)
        snapshot = graph.get_state(config)
        has_checkpoint = saver.get_tuple(config) is not None

        graph_input: Any
        if not has_checkpoint:
            if resume is not None:
                raise SegmentError(f"task {task.id} has no checkpoint to resume")
            graph_input = new_state(
                task_id=str(task.id), user_id=str(task.user_id), prompt=task.prompt
            )
        elif snapshot.interrupts:
            if resume is not None and _answers(resume, snapshot.interrupts[0].id):
                graph_input = Command(resume=resume)
            else:
                # No decision yet for this interrupt (a crash came before its approval was
                # recorded, or the decision answers an earlier one): record the pause.
                graph_input = _NOTHING_TO_RUN
        elif snapshot.next:
            # Redelivered after a crash, or retried after a failed step: carry on from the
            # checkpoint. A decision already given is in the state; never resend it.
            graph_input = None
        else:
            graph_input = _NOTHING_TO_RUN

        if graph_input is not _NOTHING_TO_RUN:
            graph.invoke(graph_input, config, durability="sync")
            snapshot = graph.get_state(config)

    if snapshot.interrupts:
        return _pause(task.id, snapshot.values, snapshot.interrupts[0])
    return _finish(task.id, snapshot.values)


def _answers(resume: dict, interrupt_id: str) -> bool:
    """Whether the decision's approval was recorded for this interrupt.

    Approvals recorded before interrupt ids were stored (NULL) are accepted; the
    stale-resume check in _start still applies to them.
    """
    try:
        approval_id = uuid.UUID(str(resume.get("approval_id")))
    except ValueError:
        return False
    with sync_session() as session:
        row = session.execute(
            select(Approval.interrupt_id).where(Approval.id == approval_id)
        ).first()
        session.commit()
    return row is not None and row.interrupt_id in (None, interrupt_id)


def _pause(task_id: uuid.UUID, values: dict, interrupt: Interrupt) -> str:
    asked = interrupt.value
    kind = asked["kind"]
    if kind == "clarification":
        gate, details = "clarify_gate", {"question": asked["question"]}
    else:
        gate, details = "approval_gate", {"concerns": len(asked.get("concerns", []))}
    with sync_session() as session:
        moved = session.execute(
            update(Task)
            .where(Task.id == task_id, Task.status == TaskStatus.RUNNING)
            .values(status=TaskStatus.AWAITING_APPROVAL, revision_count=values["revision_count"])
            .returning(Task.id)
        ).first()
        if moved is None:
            session.rollback()
            return current_status(task_id)
        # For a send, the draft exactly as the graph will send it once approved.
        approval = Approval(task_id=task_id, kind=kind, payload=asked, interrupt_id=interrupt.id)
        session.add(approval)
        session.flush()
        emit_event(
            session,
            task_id,
            "approval.requested",
            gate,
            {"approval_id": str(approval.id), "kind": kind, **details},
        )
    return TaskStatus.AWAITING_APPROVAL.value


def _finish(task_id: uuid.UUID, values: dict) -> str:
    try:
        status = TaskStatus(values.get("outcome"))
    except ValueError:
        raise SegmentError(f"graph ended without an outcome: {values.get('outcome')!r}") from None
    if status not in OUTCOME_EVENTS:
        raise SegmentError(f"graph ended with an unexpected outcome: {status!r}")
    result = {
        "report": values["report"],
        "email_subject": values["email_subject"],
        "send_result": values.get("send_result"),
        "sources": values["sources"],
    }
    with sync_session() as session:
        moved = session.execute(
            update(Task)
            .where(Task.id == task_id, Task.status == TaskStatus.RUNNING)
            .values(
                status=status,
                result=result,
                error=None,
                revision_count=values["revision_count"],
            )
            .returning(Task.id)
        ).first()
        if moved is None:
            session.rollback()
            return current_status(task_id)
        emit_event(session, task_id, OUTCOME_EVENTS[status], "finalize", {"outcome": status.value})
    return status.value


def _fail_safely(task_id: uuid.UUID, error: BaseException) -> str:
    """_fail, without letting a failure to record it hide the error that caused it."""
    try:
        return _fail(task_id, error)
    except Exception:
        logger.exception("could not mark task %s failed", task_id)
        return TaskStatus.RUNNING.value  # left as it was


def fail_task(task_id: uuid.UUID, message: str) -> str:
    """Mark an unfinished task failed with `message` and emit task.failed; return its status."""
    return _fail(task_id, message)


def user_error_message(error: BaseException) -> str:
    """A safe, readable account of `error` for the task's owner."""
    if isinstance(error, ResearchFailed):
        return error.user_message
    known = USER_ERROR_MESSAGES.get(type(error).__name__)
    if known is not None:
        return known
    if isinstance(error, PROVIDER_BUSY_ERRORS):
        return PROVIDER_BUSY_MESSAGE
    if isinstance(error, RETRYABLE_ERRORS):
        return UNAVAILABLE_MESSAGE
    return INTERNAL_ERROR_MESSAGE


def _fail(task_id: uuid.UUID, error: BaseException | str) -> str:
    """Mark the task failed. A string is stored as given (callers write it for the user);
    an exception is stored as a user-facing message and logged in full."""
    if isinstance(error, str):
        message = error
    else:
        message = user_error_message(error)
        logger.error("task %s failed: %s: %s", task_id, type(error).__name__, error)
    with sync_session() as session:
        moved = session.execute(
            update(Task)
            .where(Task.id == task_id, Task.status.not_in(TERMINAL_STATUSES))
            .values(status=TaskStatus.FAILED, error=message)
            .returning(Task.id)
        ).first()
        if moved is None:
            session.rollback()
            return current_status(task_id)
        emit_event(session, task_id, "task.failed", None, {"error": message[:ERROR_EVENT_CHARS]})
    return TaskStatus.FAILED.value
