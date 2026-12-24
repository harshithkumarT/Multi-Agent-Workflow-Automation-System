"""FastAPI dependencies."""

import uuid
from collections.abc import AsyncIterator
from typing import Annotated

from fastapi import Cookie, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import async_session
from app.models import Task, User
from app.revocation import is_revoked
from app.security import InvalidToken, decode_claims

ACCESS_TOKEN_COOKIE = "access_token"


async def get_db() -> AsyncIterator[AsyncSession]:
    async with async_session() as session:
        yield session


DbSession = Annotated[AsyncSession, Depends(get_db)]


async def get_current_user(
    db: DbSession,
    access_token: Annotated[str | None, Cookie(alias=ACCESS_TOKEN_COOKIE)] = None,
) -> User:
    unauthenticated = HTTPException(status_code=401, detail="Not authenticated")
    if access_token is None:
        raise unauthenticated
    try:
        claims = decode_claims(access_token)
    except InvalidToken:
        raise unauthenticated from None

    if await is_revoked(claims.jti):
        raise unauthenticated

    user = await db.get(User, claims.user_id)
    if user is None:
        raise unauthenticated
    if user.password_changed_at is not None and claims.issued_at < user.password_changed_at:
        raise unauthenticated
    # Ends the read transaction, so long-lived responses (event streams) do not
    # keep a pooled connection checked out.
    await db.commit()
    return user


CurrentUser = Annotated[User, Depends(get_current_user)]


async def get_owned_task(task_id: uuid.UUID, user: CurrentUser, db: DbSession) -> Task:
    """The caller's task; 404 if it does not exist or belongs to someone else."""
    task = await db.scalar(select(Task).where(Task.id == task_id, Task.user_id == user.id))
    # Release the connection: an event stream that follows can stay open for hours.
    await db.commit()
    if task is None:
        raise HTTPException(status_code=404, detail="Task not found")
    return task


OwnedTask = Annotated[Task, Depends(get_owned_task)]
