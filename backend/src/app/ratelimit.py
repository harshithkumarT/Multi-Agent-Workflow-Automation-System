"""Fixed-window rate limiting backed by Redis."""

from fastapi import HTTPException, Request

from app.config import get_settings
from app.redis_client import redis_or_503

KEY_PREFIX = "ratelimit:"


def client_ip(request: Request) -> str:
    """The address to count a caller's requests under.

    Each trusted proxy appends the address it received the request from, so with N
    of them the client is the Nth entry from the right. Anything further left was
    sent by the client and proves nothing.
    """
    proxies = get_settings().trusted_proxy_count
    if proxies > 0:
        forwarded = ",".join(request.headers.getlist("x-forwarded-for")).split(",")
        if len(forwarded) >= proxies and forwarded[-proxies].strip():
            return forwarded[-proxies].strip()
    return request.client.host if request.client else "unknown"


async def limit(key: str, max_calls: int, window_seconds: int) -> None:
    """Count one call against `key`; raise 429 once the window's allowance is used up."""
    name = KEY_PREFIX + key
    # One MULTI transaction: a crash cannot leave a counter that never expires.
    # EXPIRE NX sets the expiry only on a new counter, so the window is fixed.
    async with redis_or_503() as redis, redis.pipeline(transaction=True) as pipeline:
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
