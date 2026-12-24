"""Database engines and session factories.

The API uses async sessions; the worker and the graph use sync sessions. Callers
commit explicitly. Engines are created on first use.
"""

from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from functools import lru_cache

from sqlalchemy import Engine, create_engine, make_url
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine
from sqlalchemy.orm import Session

from app.config import get_settings

ENGINE_OPTIONS = {"pool_pre_ping": True, "connect_args": {"connect_timeout": 5}}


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
