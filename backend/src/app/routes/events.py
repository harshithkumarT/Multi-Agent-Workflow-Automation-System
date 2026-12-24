"""Live task progress as Server-Sent Events, replayed from the event log."""

import logging
import uuid
from collections.abc import AsyncIterator
from contextlib import aclosing
from dataclasses import dataclass
from typing import Annotated

import anyio
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response
from fastapi.sse import EventSourceResponse, ServerSentEvent
from redis.exceptions import RedisError

from app.deps import DbSession, OwnedTask
from app.events import follow_events, has_ended
from app.redis_client import get_redis

# Event ids are bigints; a larger cursor could not be compared with them.
MAX_EVENT_ID = 2**63 - 1

# Each open stream holds a connection and a polling loop; a user needs one per open
# task page. Counted in Redis so the cap holds across API processes.
MAX_STREAMS_PER_USER = 5
# Safety net for a slot that is never given back (a process killed mid-stream). Longer
# than the edge's one-hour read timeout, so a live stream keeps its slot; every new
# stream renews it.
STREAM_COUNTER_TTL_SECONDS = 2 * 60 * 60
RELEASE_TIMEOUT_SECONDS = 2
TOO_MANY_STREAMS = "Too many live streams are open. Close another task tab and try again."

logger = logging.getLogger(__name__)

router = APIRouter(tags=["events"])


def _streams_key(user_id: uuid.UUID) -> str:
    return f"sse-open:{user_id}"


async def _give_back_stream_slot(user_id: uuid.UUID) -> None:
    key = _streams_key(user_id)
    try:
        redis = get_redis()
        if await redis.decr(key) < 0:  # the counter expired while streams were open
            await redis.delete(key)
    except RedisError:
        logger.warning("could not release a stream slot; it expires on its own", exc_info=True)


async def _take_stream_slot(user_id: uuid.UUID) -> bool:
    """Take one of the user's stream slots; 429 when all are in use.

    Returns whether a slot was taken (and so must be given back). Without Redis the
    cap is skipped: live progress matters more than the limit, and streams fall back
    to polling Postgres anyway.
    """
    key = _streams_key(user_id)
    try:
        async with get_redis().pipeline(transaction=True) as pipeline:
            pipeline.incr(key)
            pipeline.expire(key, STREAM_COUNTER_TTL_SECONDS)
            count, _ = await pipeline.execute()
    except RedisError:
        logger.warning("cannot count open streams; not limiting this one", exc_info=True)
        return False
    if count > MAX_STREAMS_PER_USER:
        await _give_back_stream_slot(user_id)
        raise HTTPException(status_code=429, detail=TOO_MANY_STREAMS, headers={"Retry-After": "5"})
    return True


@dataclass(frozen=True)
class StreamStart:
    cursor: int
    holds_slot: bool


async def stream_cursor(
    response: Response,
    task: OwnedTask,
    db: DbSession,
    after: Annotated[int, Query(ge=0, le=MAX_EVENT_ID)] = 0,
    last_event_id: Annotated[
        int | None, Header(alias="Last-Event-ID", ge=0, le=MAX_EVENT_ID)
    ] = None,
) -> StreamStart:
    """The id to replay after: Last-Event-ID (a reconnecting browser) wins over `after`.

    Once the client has seen the task's final event, answers 204, which tells a
    browser's EventSource to stop reconnecting instead of waiting forever. Otherwise
    takes one of the user's stream slots (429 when all are in use).
    """
    # Set here, not in the endpoint: a generator's body runs only after the headers
    # are sent. FastAPI already sends `Cache-Control: no-cache` and
    # `X-Accel-Buffering: no`; these headers are added to its own, so the response
    # carries `no-cache, no-transform`. no-transform stops a proxy that compresses
    # (the frontend's /api rewrite) from gzipping the stream, which would hold events
    # back until a buffer fills.
    response.headers["Cache-Control"] = "no-transform"
    cursor = last_event_id if last_event_id is not None else after
    ended = await has_ended(db, task.id, cursor)
    await db.commit()
    if ended:
        raise HTTPException(status_code=204)
    # Last, so nothing after it can fail and leak the slot before the stream starts.
    return StreamStart(cursor=cursor, holds_slot=await _take_stream_slot(task.user_id))


@router.get("/tasks/{task_id}/events", response_class=EventSourceResponse)
async def stream_task_events(
    request: Request,
    task: OwnedTask,
    start: Annotated[StreamStart, Depends(stream_cursor)],
) -> AsyncIterator[ServerSentEvent]:
    """Events after the cursor, then live ones; ends after the task's final event.

    FastAPI sends a `: ping` comment whenever the stream is idle for 15 seconds.
    """
    try:
        async with aclosing(
            follow_events(task.id, start.cursor, request.is_disconnected)
        ) as stream:
            async for event in stream:
                yield ServerSentEvent(
                    id=str(event.id),
                    event=event.type,
                    data={
                        "id": event.id,
                        "type": event.type,
                        "agent": event.agent,
                        "payload": event.payload,
                        "created_at": event.created_at,
                    },
                )
    finally:
        if start.holds_slot:
            # A disconnect cancels the stream, and every await in a cancelled scope is
            # cancelled again at once: shield the release, and bound it.
            with anyio.CancelScope(shield=True), anyio.move_on_after(RELEASE_TIMEOUT_SECONDS):
                await _give_back_stream_slot(task.user_id)
