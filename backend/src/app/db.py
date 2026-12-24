"""Database engines and session factories.

The API uses async sessions; the worker and the graph use sync sessions. Callers
commit explicitly. Engines are created on first use.
"""

import json
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from datetime import date, datetime
from decimal import Decimal
from functools import lru_cache
from typing import Any

from sqlalchemy import Engine, create_engine, make_url
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine
from sqlalchemy.orm import Session

from app.config import get_settings


def _json_default(value: Any) -> str:
    if isinstance(value, uuid.UUID | Decimal):
        return str(value)
    if isinstance(value, datetime | date):
        return value.isoformat()
    raise TypeError(f"Object of type {type(value).__name__} is not JSON serializable")


def json_dumps(value: Any) -> str:
    """JSONB serializer: ids, timestamps and money are stored as strings."""
    return json.dumps(value, default=_json_default)


# Managed Postgres (Neon) suspends an idle compute after about 5 minutes and drops its
# connections: each pooled connection is checked before use and replaced after 4
# minutes. Connection budget: every process (the api, each worker process, beat) has
# its own pool of up to pool_size + max_overflow connections, plus one per running
# segment for its task lock and checkpointer, and the total must stay under the
# database plan's limit.
ENGINE_OPTIONS = {
    "pool_pre_ping": True,
    "pool_recycle": 240,
    "pool_size": 5,
    "max_overflow": 5,
    "connect_args": {"connect_timeout": 5},
    "json_serializer": json_dumps,
    # Bound values (memory text, embeddings, email drafts) stay out of logs and errors.
    "hide_parameters": True,
}


@lru_cache
def get_async_engine() -> AsyncEngine:
    return create_async_engine(get_settings().database_url, **ENGINE_OPTIONS)


@lru_cache
def get_sync_engine() -> Engine:
    return create_engine(get_settings().database_url, **ENGINE_OPTIONS)


@asynccontextmanager
async def async_session() -> AsyncIterator[AsyncSession]:
    async with AsyncSession(get_async_engine(), expire_on_commit=False) as session:
        yield session


@contextmanager
def sync_session() -> Iterator[Session]:
    with Session(get_sync_engine(), expire_on_commit=False) as session:
        yield session


def psycopg_dsn() -> str:
    """Plain postgresql:// DSN for libraries that use psycopg directly."""
    url = make_url(get_settings().database_url).set(drivername="postgresql")
    return url.render_as_string(hide_password=False)


async def dispose_engines() -> None:
    """Close pooled connections; the next session builds a fresh engine."""
    if get_async_engine.cache_info().currsize:
        await get_async_engine().dispose()
        get_async_engine.cache_clear()
    if get_sync_engine.cache_info().currsize:
        get_sync_engine().dispose()
        get_sync_engine.cache_clear()
