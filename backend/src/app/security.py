"""Password hashing (Argon2id) and access tokens (HS256 JWT)."""

from datetime import UTC, datetime, timedelta
from functools import lru_cache
from typing import NamedTuple
from uuid import UUID, uuid4

import jwt
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError

from app.config import get_settings

JWT_ALGORITHM = "HS256"

_hasher = PasswordHasher()


class InvalidToken(Exception):
    """The token is missing a claim, expired, malformed or not signed by us."""


class TokenClaims(NamedTuple):
    user_id: UUID
    jti: str
    expires_at: datetime
    issued_at: datetime


def hash_password(pw: str) -> str:
    return _hasher.hash(pw)


def verify_password(pw: str, hashed: str) -> bool:
    try:
        return _hasher.verify(hashed, pw)
    except (VerificationError, InvalidHashError):
        return False


@lru_cache
def dummy_password_hash() -> str:
    """Verified against when there is no such user, so that case takes as long."""
    return hash_password("no account has this password")


def create_token(user_id: UUID, issued_at: datetime | None = None) -> str:
    """`issued_at` (default: now) must not be before the user's last password change."""
    settings = get_settings()
    now = datetime.now(UTC)
    claims = {
        "sub": str(user_id),
        "jti": str(uuid4()),
        "exp": now + timedelta(minutes=settings.jwt_ttl_minutes),
        # A float keeps the microseconds, which PyJWT drops from a datetime: a session
        # and a password change in the same second can then still be told apart.
        "iat": (issued_at or now).timestamp(),
    }
    return jwt.encode(claims, settings.jwt_secret, algorithm=JWT_ALGORITHM)


def decode_token(token: str) -> UUID:
    return decode_claims(token).user_id


def decode_claims(token: str) -> TokenClaims:
    """Check signature and expiry. Revocation is checked by the caller."""
    try:
        claims = jwt.decode(
            token,
            get_settings().jwt_secret,
            algorithms=[JWT_ALGORITHM],
            # Not checked against this host's clock, which may be behind the issuer's.
            options={"require": ["sub", "jti", "exp"], "verify_iat": False},
        )
        return TokenClaims(
            user_id=UUID(claims["sub"]),
            jti=claims["jti"],
            expires_at=datetime.fromtimestamp(claims["exp"], UTC),
            # Tokens from before this claim existed count as older than any change.
            issued_at=datetime.fromtimestamp(claims.get("iat", 0), UTC),
        )
    except (jwt.InvalidTokenError, ValueError) as error:
        raise InvalidToken(str(error)) from error
