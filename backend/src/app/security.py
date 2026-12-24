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


def create_token(user_id: UUID) -> str:
    settings = get_settings()
    expires = datetime.now(UTC) + timedelta(minutes=settings.jwt_ttl_minutes)
    claims = {"sub": str(user_id), "jti": str(uuid4()), "exp": expires}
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
            options={"require": ["sub", "jti", "exp"]},
        )
        return TokenClaims(
            user_id=UUID(claims["sub"]),
            jti=claims["jti"],
            expires_at=datetime.fromtimestamp(claims["exp"], UTC),
        )
    except (jwt.InvalidTokenError, ValueError) as error:
        raise InvalidToken(str(error)) from error
