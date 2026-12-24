"""Shared Redis clients: async for the API, sync for the worker."""

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from functools import lru_cache

from fastapi import HTTPException
from redis import Redis as SyncRedis
from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.config import get_settings

REDIS_TIMEOUT_SECONDS = 2

logger = logging.getLogger(__name__)


@lru_cache
def get_redis() -> Redis:
    return Redis.from_url(
        get_settings().redis_url,
        socket_timeout=REDIS_TIMEOUT_SECONDS,
        socket_connect_timeout=REDIS_TIMEOUT_SECONDS,
    )


@lru_cache
def get_sync_redis() -> SyncRedis:
    """Blocking client, for code that runs on sync sessions (the worker and the graph)."""
    return SyncRedis.from_url(
        get_settings().redis_url,
        socket_timeout=REDIS_TIMEOUT_SECONDS,
        socket_connect_timeout=REDIS_TIMEOUT_SECONDS,
    )


@asynccontextmanager
async def redis_or_503() -> AsyncIterator[Redis]:
    """The shared client; a Redis failure inside the block becomes a 503.

    Rate limits and token revocation guard access, so they fail closed.
    """
    try:
        yield get_redis()
    except RedisError:
        logger.exception("redis unavailable")
        raise HTTPException(status_code=503, detail="Service temporarily unavailable") from None


async def close_redis() -> None:
    """Close pooled connections; the next call builds a fresh client."""
    if get_redis.cache_info().currsize:
        await get_redis().aclose()
        get_redis.cache_clear()
