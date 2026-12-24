"""Reset links and password changes, as steps of the caller's transaction.

The database holds only the SHA-256 of a reset token; the token itself exists in the
email and nowhere else. It is created by the mail job, not by the request, so it
never passes through the job queue either. Never log a token or a link.

Every writer locks the user's row first, so creating a link, using one and changing
the password happen one after the other for a user.
"""

import hashlib
import secrets
import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import PasswordResetToken, User

RESET_TOKEN_BYTES = 32
RESET_TOKEN_MINUTES = 30

RESET_SUBJECT = "Reset your AgentFlow password"
CHANGED_SUBJECT = "Your AgentFlow password was changed"
CHANGED_BODY = """\
The password of your AgentFlow account was just changed, and every other device was
logged out.

If this was you, there is nothing to do. If it was not, reset your password now with
"Forgot password?" on the login page.
"""


def token_hash(token: str) -> str:
    # The token is 32 random bytes, so a fast unsalted hash is enough.
    return hashlib.sha256(token.encode()).hexdigest()


def reset_body(token: str) -> str:
    link = f"{get_settings().public_app_url}/reset-password?token={token}"
    return (
        "Someone asked to reset the password of your AgentFlow account. "
        f"To choose a new one, open:\n\n{link}\n\n"
        f"The link expires in {RESET_TOKEN_MINUTES} minutes and works once. If you did not "
        "ask for this, ignore this email; your password stays as it is.\n"
    )


def create_reset_token(session: Session, email: str) -> str | None:
    """A new token for the account, replacing its earlier ones; None if there is none."""
    user_id = session.scalar(
        select(User.id).where(User.email == email).with_for_update(key_share=True)
    )
    if user_id is None:
        return None
    # Deleted rather than marked, so the table holds at most one row per user.
    session.execute(delete(PasswordResetToken).where(PasswordResetToken.user_id == user_id))
    token = secrets.token_urlsafe(RESET_TOKEN_BYTES)
    session.add(
        PasswordResetToken(
            user_id=user_id,
            token_hash=token_hash(token),
            expires_at=func.now() + timedelta(minutes=RESET_TOKEN_MINUTES),
        )
    )
    session.flush()
    return token


def _usable(token: str) -> tuple:
    return (
        PasswordResetToken.token_hash == token_hash(token),
        PasswordResetToken.used_at.is_(None),
        PasswordResetToken.expires_at > func.now(),
    )


async def reset_token_owner(db: AsyncSession, token: str) -> uuid.UUID | None:
    """Whose usable token this is. Only `use_reset_token` decides; this is a cheap check."""
    return await db.scalar(select(PasswordResetToken.user_id).where(*_usable(token)))


async def use_reset_token(db: AsyncSession, token: str) -> bool:
    """Spend the token; False if it is unknown, expired or already spent."""
    spent = await db.scalar(
        update(PasswordResetToken)
        .where(*_usable(token))
        .values(used_at=func.now())
        .returning(PasswordResetToken.id)
    )
    return spent is not None


async def lock_user(db: AsyncSession, user_id: uuid.UUID) -> User | None:
    return await db.scalar(
        select(User)
        .where(User.id == user_id)
        .with_for_update(key_share=True)
        .execution_options(populate_existing=True)
    )


async def set_password(db: AsyncSession, user: User, password_hash: str) -> None:
    """Store the new hash on the locked user, ending every session issued before now."""
    changed_at = datetime.now(UTC)
    if user.password_changed_at is not None:
        # Always later than the last change, even if another host's clock is ahead.
        changed_at = max(changed_at, user.password_changed_at + timedelta(microseconds=1))
    user.password_hash = password_hash
    user.password_changed_at = changed_at
    # Links that were not used must not outlive the password they were meant to replace.
    await db.execute(
        delete(PasswordResetToken).where(
            PasswordResetToken.user_id == user.id, PasswordResetToken.used_at.is_(None)
        )
    )
