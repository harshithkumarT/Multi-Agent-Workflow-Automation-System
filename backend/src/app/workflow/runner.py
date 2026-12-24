"""Run one segment of a task's workflow: from where its checkpoint stands to the next pause.

A segment ends at the approval gate (the task waits for a human, holding no worker)
or at the end of the graph. Each segment is a Celery job; see app.worker.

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
from langgraph.checkpoint.postgres import PostgresSaver
from langgraph.types import Command
from pydantic import ValidationError
from sqlalchemy import select, text, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.db import get_sync_engine, psycopg_dsn, sync_session
from app.events import emit_event
from app.llm import LLMOutputError
from app.logging import bind
from app.mailer import MailError
from app.models import Approval, ApprovalStatus, Task, TaskStatus
from app.workflow.graph import build_graph
from app.workflow.nodes import ResearchFailed
from app.workflow.sender import ApprovalMissing
from app.workflow.state import new_state

logger = logging.getLogger(__name__)


class SegmentError(Exception):
    """The checkpoint is not in a state this segment can continue from."""


# Transient: the job is retried with backoff, and the task stays `running` meanwhile.
RETRYABLE_ERRORS: tuple[type[BaseException], ...] = (
    OperationalError,
    psycopg.OperationalError,
    MailError,
    ConnectionError,
    redis.exceptions.ConnectionError,
    redis.exceptions.TimeoutError,
    groq.APIConnectionError,
)
# Retrying cannot help: the task fails and the job ends normally.
DETERMINISTIC_ERRORS: tuple[type[Exception], ...] = (
    LLMOutputError,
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
NOT_FOUND = "not_found"
_NOTHING_TO_RUN = object()

_TRY_LOCK = text("SELECT pg_try_advisory_lock(hashtext(:key))")
_UNLOCK = text("SELECT pg_advisory_unlock(hashtext(:key))")
_SETUP_LOCK = "SELECT pg_advisory_lock(hashtext('langgraph_checkpointer_setup'))"
_SETUP_UNLOCK = "SELECT pg_advisory_unlock(hashtext('langgraph_checkpointer_setup'))"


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
        if acquired:
            try:
                released = bool(connection.scalar(_UNLOCK, key))
            except Exception:
                logger.exception("could not release the lock on task %s", task_id)
        if acquired and not released:
            # A session lock outlives the checkout: never pool a connection still holding it.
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

    `resume` is the human decision to answer the approval gate with. On a retryable
    error the exception propagates and the task stays `running`, unless
    `final_attempt` is set, in which case the task is marked `failed` first.
    """
    with bind(task_id=task_id), task_lock(task_id) as acquired:
        if not acquired:
            logger.info("task %s is already being run; skipping", task_id)
            return current_status(task_id)
        return _run_locked(task_id, resume, final_attempt)


def _run_locked(task_id: uuid.UUID, resume: dict | None, final_attempt: bool) -> str:
    task = _start(task_id, resume)
    if isinstance(task, str):
        return task
    try:
        return _run_graph(task, resume)
    except RETRYABLE_ERRORS as error:
        if final_attempt:
            _fail(task_id, error)
        else:
            logger.warning("task %s hit a retryable error", task_id, exc_info=True)
        raise
    except DETERMINISTIC_ERRORS as error:
        logger.warning("task %s failed", task_id, exc_info=True)
        return _fail(task_id, error)
    except Exception as error:
        # Not retried either; keep the traceback for the job's own failure record.
        logger.exception("task %s failed unexpectedly", task_id)
        _fail(task_id, error)
        raise


def _start(task_id: uuid.UUID, resume: dict | None) -> Task | str:
    """Mark the task `running`; or return the status to report if there is nothing to run."""
    with sync_session() as session:
        task = session.scalar(select(Task).where(Task.id == task_id).with_for_update())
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
            # Without a decision there is nothing to do but record the pause again.
            graph_input = _NOTHING_TO_RUN if resume is None else Command(resume=resume)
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
        return _pause(task.id, snapshot.values, snapshot.interrupts[0].value)
    return _finish(task.id, snapshot.values)


def _pause(task_id: uuid.UUID, values: dict, draft: dict) -> str:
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
        # The draft exactly as the graph will send it once approved.
        approval = Approval(task_id=task_id, payload=draft)
        session.add(approval)
        session.flush()
        emit_event(
            session,
            task_id,
            "approval.requested",
            "approval_gate",
            {"approval_id": str(approval.id), "kind": draft.get("kind")},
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


def _fail(task_id: uuid.UUID, error: BaseException) -> str:
    message = f"{type(error).__name__}: {error}"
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
