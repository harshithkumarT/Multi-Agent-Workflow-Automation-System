"""Live task progress as Server-Sent Events, replayed from the event log."""

import uuid
from collections.abc import AsyncIterator
from contextlib import aclosing
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.sse import EventSourceResponse, ServerSentEvent
from sqlalchemy import select

from app.deps import CurrentUser, DbSession
from app.events import follow_events, has_ended
from app.models import Task

router = APIRouter(tags=["events"])


async def owned_task_id(task_id: uuid.UUID, user: CurrentUser, db: DbSession) -> uuid.UUID:
    owned = await db.scalar(select(Task.id).where(Task.id == task_id, Task.user_id == user.id))
    # Release the connection; the stream that follows can stay open for hours.
    await db.commit()
    if owned is None:
        raise HTTPException(status_code=404, detail="Task not found")
    return owned


async def stream_cursor(
    task_id: Annotated[uuid.UUID, Depends(owned_task_id)],
    db: DbSession,
    after: Annotated[int, Query(ge=0)] = 0,
    last_event_id: Annotated[int | None, Header(alias="Last-Event-ID", ge=0)] = None,
) -> int:
    """The id to replay after: Last-Event-ID (a reconnecting browser) wins over `after`.

    Once the client has seen the task's final event, answers 204, which tells a
    browser's EventSource to stop reconnecting instead of waiting forever.
    """
    cursor = last_event_id if last_event_id is not None else after
    ended = await has_ended(db, task_id, cursor)
    await db.commit()
    if ended:
        raise HTTPException(status_code=204)
    return cursor


@router.get("/tasks/{task_id}/events", response_class=EventSourceResponse)
async def stream_task_events(
    request: Request,
    task_id: Annotated[uuid.UUID, Depends(owned_task_id)],
    cursor: Annotated[int, Depends(stream_cursor)],
) -> AsyncIterator[ServerSentEvent]:
    """Events after the cursor, then live ones; ends after the task's final event.

    FastAPI sends a `: ping` comment whenever the stream is idle for 15 seconds.
    """
    async with aclosing(follow_events(task_id, cursor, request.is_disconnected)) as stream:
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
