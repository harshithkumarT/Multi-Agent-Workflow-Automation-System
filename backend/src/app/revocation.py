"""Access tokens revoked before their expiry, such as at logout."""

import math
from datetime import UTC, datetime

from app.redis_client import redis_or_503

KEY_PREFIX = "revoked:"


async def revoke(jti: str, expires_at: datetime) -> None:
    # The entry only has to outlive the token it blocks.
    seconds_left = math.ceil((expires_at - datetime.now(UTC)).total_seconds())
    if seconds_left > 0:
        async with redis_or_503() as redis:
            await redis.set(KEY_PREFIX + jti, 1, ex=seconds_left)


async def is_revoked(jti: str) -> bool:
    async with redis_or_503() as redis:
        return bool(await redis.exists(KEY_PREFIX + jti))
