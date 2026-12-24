"""Live task progress as Server-Sent Events, replayed from the event log."""

from collections.abc import AsyncIterator
from contextlib import aclosing
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response
from fastapi.sse import EventSourceResponse, ServerSentEvent

from app.deps import DbSession, OwnedTask
from app.events import follow_events, has_ended

# Event ids are bigints; a larger cursor could not be compared with them.
MAX_EVENT_ID = 2**63 - 1

router = APIRouter(tags=["events"])


async def stream_cursor(
    response: Response,
    task: OwnedTask,
    db: DbSession,
    after: Annotated[int, Query(ge=0, le=MAX_EVENT_ID)] = 0,
    last_event_id: Annotated[
        int | None, Header(alias="Last-Event-ID", ge=0, le=MAX_EVENT_ID)
    ] = None,
) -> int:
    """The id to replay after: Last-Event-ID (a reconnecting browser) wins over `after`.

    Once the client has seen the task's final event, answers 204, which tells a
    browser's EventSource to stop reconnecting instead of waiting forever.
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
    return cursor


@router.get("/tasks/{task_id}/events", response_class=EventSourceResponse)
async def stream_task_events(
    request: Request,
    task: OwnedTask,
    cursor: Annotated[int, Depends(stream_cursor)],
) -> AsyncIterator[ServerSentEvent]:
    """Events after the cursor, then live ones; ends after the task's final event.

    FastAPI sends a `: ping` comment whenever the stream is idle for 15 seconds.
    """
    async with aclosing(follow_events(task.id, cursor, request.is_disconnected)) as stream:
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
