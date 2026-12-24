"""Fixed-window rate limiting backed by Redis."""

from functools import lru_cache

from fastapi import HTTPException
from redis.asyncio import Redis

from app.config import get_settings

KEY_PREFIX = "ratelimit:"
REDIS_TIMEOUT_SECONDS = 2


@lru_cache
def _client() -> Redis:
    return Redis.from_url(
        get_settings().redis_url,
        socket_timeout=REDIS_TIMEOUT_SECONDS,
        socket_connect_timeout=REDIS_TIMEOUT_SECONDS,
    )


async def limit(key: str, max_calls: int, window_seconds: int) -> None:
    """Count one call against `key`; raise 429 once the window's allowance is used up.

    If Redis is unreachable the error propagates, so callers fail closed.
    """
    name = KEY_PREFIX + key
    # One MULTI transaction: a crash cannot leave a counter that never expires.
    # EXPIRE NX sets the expiry only on a new counter, so the window is fixed.
    async with _client().pipeline(transaction=True) as pipeline:
        pipeline.incr(name)
        pipeline.expire(name, window_seconds, nx=True)
        pipeline.ttl(name)
        calls, _, ttl = await pipeline.execute()

    if calls > max_calls:
        raise HTTPException(
            status_code=429,
            detail="Too many attempts. Try again later.",
            headers={"Retry-After": str(max(ttl, 1))},
        )


async def close_rate_limiter() -> None:
    """Close pooled connections; the next call builds a fresh client."""
    if _client.cache_info().currsize:
        await _client().aclose()
        _client.cache_clear()
