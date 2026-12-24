"""The append-only task event log.

Postgres is the source of truth: readers replay rows after a cursor (the row id).
Redis pub/sub only wakes readers early; if a publish is lost, readers still find
the row on their next poll.
"""

import asyncio
import logging
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AsyncExitStack
from typing import Any

import anyio
from redis.asyncio.client import PubSub
from redis.exceptions import RedisError
from sqlalchemy import TextClause, select, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from app import locks
from app.db import async_session
from app.models import TaskEvent
from app.redis_client import get_redis, get_sync_redis

EVENT_TYPES = frozenset(
    {
        "task.created",
        "task.started",
        "agent.started",
        "agent.completed",
        "agent.note",
        "memory.recalled",
        "memory.saved",
        "tool.called",
        "tool.result",
        "review.verdict",
        "approval.requested",
        "approval.decided",
        # Compensates an approval.decided whose resume could not be enqueued.
        "approval.reopened",
        "side_effect.done",
        "task.completed",
        "task.failed",
        "task.rejected",
        "task.cancelled",
    }
)
TERMINAL_EVENT_TYPES = frozenset(
    {"task.completed", "task.failed", "task.rejected", "task.cancelled"}
)

READ_LIMIT = 500
# Longest a reader waits for a wake-up before polling Postgres anyway.
WAKEUP_TIMEOUT_SECONDS = 2.0

# Ids are assigned at INSERT but become visible at COMMIT. Serialising each task's
# inserts until commit makes rows visible in id order, so a reader that keeps
# only `id > cursor` never skips a row that commits late.
_TASK_LOCK = text(f"SELECT pg_advisory_xact_lock({locks.TASK_EVENTS}, hashtext(:key))")

logger = logging.getLogger(__name__)


def channel(task_id: uuid.UUID) -> str:
    return f"task_events:{task_id}"


def _new_event(
    task_id: uuid.UUID, type: str, agent: str | None, payload: dict[str, Any] | None
) -> TaskEvent:
    if type not in EVENT_TYPES:
        raise ValueError(f"unknown event type {type!r}")
    return TaskEvent(task_id=task_id, type=type, agent=agent, payload=payload or {})


def _task_lock(task_id: uuid.UUID) -> tuple[TextClause, dict[str, str]]:
    return _TASK_LOCK, {"key": f"events:{task_id}"}


def _publish_failed(task_id: uuid.UUID) -> None:
    logger.warning("could not publish event wake-up for task %s", task_id, exc_info=True)


def emit_event(
    session: Session,
    task_id: uuid.UUID,
    type: str,
    agent: str | None = None,
    payload: dict[str, Any] | None = None,
) -> int:
    """Append an event and commit the session, then wake the task's readers."""
    event = _new_event(task_id, type, agent, payload)
    session.execute(*_task_lock(task_id))
    session.add(event)
    session.flush()
    event_id = event.id
    session.commit()
    try:
        get_sync_redis().publish(channel(task_id), str(task_id))
    except RedisError:
        _publish_failed(task_id)
    return event_id


async def emit_event_async(
    session: AsyncSession,
    task_id: uuid.UUID,
    type: str,
    agent: str | None = None,
    payload: dict[str, Any] | None = None,
) -> int:
    """emit_event for async sessions."""
    event = _new_event(task_id, type, agent, payload)
    await session.execute(*_task_lock(task_id))
    session.add(event)
    await session.flush()
    event_id = event.id
    await session.commit()
    try:
        await get_redis().publish(channel(task_id), str(task_id))
    except RedisError:
        _publish_failed(task_id)
    return event_id


async def read_events(
    session: AsyncSession, task_id: uuid.UUID, after_id: int, limit: int = READ_LIMIT
) -> list[TaskEvent]:
    result = await session.scalars(
        select(TaskEvent)
        .where(TaskEvent.task_id == task_id, TaskEvent.id > after_id)
        .order_by(TaskEvent.id)
        .limit(limit)
    )
    return list(result)


async def has_ended(session: AsyncSession, task_id: uuid.UUID, cursor: int) -> bool:
    """Whether the task's final event is at or before the cursor: nothing more will come."""
    terminal_id = await session.scalar(
        select(TaskEvent.id)
        .where(
            TaskEvent.task_id == task_id,
            TaskEvent.type.in_(TERMINAL_EVENT_TYPES),
            TaskEvent.id <= cursor,
        )
        .limit(1)
    )
    return terminal_id is not None


async def _subscribe(task_id: uuid.UUID) -> PubSub | None:
    pubsub = get_redis().pubsub(ignore_subscribe_messages=True)
    try:
        await pubsub.subscribe(channel(task_id))
    except RedisError:
        logger.warning("event wake-ups unavailable for task %s; polling", task_id, exc_info=True)
        await pubsub.aclose()
        return None
    return pubsub


async def _wait_for_wakeup(pubsub: PubSub | None, task_id: uuid.UUID) -> PubSub | None:
    """Wait up to WAKEUP_TIMEOUT_SECONDS for a publish. Returns the pubsub still usable."""
    if pubsub is None:
        await asyncio.sleep(WAKEUP_TIMEOUT_SECONDS)
        return None
    try:
        message = await pubsub.get_message(timeout=WAKEUP_TIMEOUT_SECONDS)
        # One read covers every wake-up already queued.
        while message is not None:
            message = await pubsub.get_message(timeout=0)
    except RedisError:
        logger.warning("event wake-ups lost for task %s; polling", task_id, exc_info=True)
        await pubsub.aclose()
        return None
    return pubsub


async def follow_events(
    task_id: uuid.UUID, after_id: int, is_disconnected: Callable[[], Awaitable[bool]]
) -> AsyncIterator[TaskEvent]:
    """Events after the cursor, then new ones as they commit.

    Ends after a terminal event or once the client has gone.
    """
    resources = AsyncExitStack()
    try:
        session = await resources.enter_async_context(async_session())
        # Subscribe before the first read, so nothing committed in between is missed.
        pubsub = await _subscribe(task_id)
        if pubsub is not None:
            # Closing twice is harmless, should the wait below already have closed it.
            resources.push_async_callback(pubsub.aclose)
        cursor = after_id
        while not await is_disconnected():
            batch = await read_events(session, task_id, cursor)
            # End the read transaction, so the connection goes back to the pool while
            # the stream waits.
            await session.commit()
            for event in batch:
                cursor = event.id
                yield event
                if event.type in TERMINAL_EVENT_TYPES:
                    return
            if len(batch) < READ_LIMIT:
                pubsub = await _wait_for_wakeup(pubsub, task_id)
    finally:
        # A disconnect cancels the stream; cleanup must still finish.
        # The stack runs every callback even if one fails.
        with anyio.CancelScope(shield=True):
            await resources.aclose()
