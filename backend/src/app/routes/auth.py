"""Register, log in, log out, identify the current user, and reset or change a password."""

import logging
from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Cookie, HTTPException, Request, Response
from fastapi.concurrency import run_in_threadpool
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app import worker
from app.config import get_settings
from app.deps import ACCESS_TOKEN_COOKIE, CurrentUser, DbSession
from app.models import User
from app.passwords import lock_user, reset_token_owner, set_password, use_reset_token
from app.ratelimit import client_ip, limit
from app.revocation import revoke
from app.schemas import (
    ChangePasswordRequest,
    Detail,
    ForgotPasswordRequest,
    LoginRequest,
    RegisterRequest,
    ResetPasswordRequest,
    UserResponse,
)
from app.security import (
    InvalidToken,
    create_token,
    decode_claims,
    dummy_password_hash,
    hash_password,
    verify_password,
)

LOGIN_MAX_ATTEMPTS = 5
LOGIN_WINDOW_SECONDS = 60
# Across all emails, so one address cannot try a password against many accounts.
LOGIN_MAX_ATTEMPTS_PER_IP = 20
# Also bounds how fast the 409 can be used to discover registered emails.
REGISTER_MAX_ATTEMPTS_PER_IP = 5
REGISTER_WINDOW_SECONDS = 3600
FORGOT_MAX_PER_EMAIL = 3
FORGOT_MAX_PER_IP = 10
FORGOT_WINDOW_SECONDS = 3600
CHANGE_MAX_ATTEMPTS = 5
CHANGE_WINDOW_SECONDS = 15 * 60

RESET_REQUESTED = "If that address has an account, a reset link is on its way."
RESET_LINK_INVALID = "This reset link is invalid or has expired."
WRONG_CURRENT_PASSWORD = "The current password is incorrect."

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/auth", tags=["auth"])


def _cookie_attributes() -> dict[str, Any]:
    return {
        "key": ACCESS_TOKEN_COOKIE,
        "httponly": True,
        "samesite": "lax",
        "secure": get_settings().app_env == "production",
    }


def _start_session(response: Response, user: User, started_at: datetime) -> None:
    # Never before the user's last password change, which would refuse the session: the
    # change may have been timed by a host whose clock is ahead of this one.
    issued_at = max(started_at, user.password_changed_at or started_at)
    response.set_cookie(
        value=create_token(user.id, issued_at),
        max_age=get_settings().jwt_ttl_minutes * 60,
        **_cookie_attributes(),
    )


async def _enqueue_mail(job: Any, argument: str) -> None:
    """Mail is best effort: a failure to queue it never changes the response."""
    try:
        await run_in_threadpool(job.delay, argument)
    except Exception:
        logger.exception("could not enqueue %s", job.name)


@router.post("/register", status_code=201, response_model=UserResponse)
async def register(body: RegisterRequest, request: Request, db: DbSession) -> User:
    await limit(
        f"register:{client_ip(request)}", REGISTER_MAX_ATTEMPTS_PER_IP, REGISTER_WINDOW_SECONDS
    )
    # Argon2 is deliberately slow; keep it off the event loop.
    password_hash = await run_in_threadpool(hash_password, body.password)
    user = User(email=body.email, password_hash=password_hash)
    db.add(user)
    try:
        await db.commit()
    except IntegrityError:
        # The unique constraint decides, so concurrent registrations cannot both win.
        raise HTTPException(status_code=409, detail="Email already registered") from None
    return user


@router.post("/login", response_model=UserResponse)
async def login(body: LoginRequest, request: Request, response: Response, db: DbSession) -> User:
    # IP first: a blocked caller must not use up the account owner's attempts.
    await limit(f"login-ip:{client_ip(request)}", LOGIN_MAX_ATTEMPTS_PER_IP, LOGIN_WINDOW_SECONDS)
    await limit(f"login:{body.email}", LOGIN_MAX_ATTEMPTS, LOGIN_WINDOW_SECONDS)

    # Timed before the read, and FOR SHARE waits for a password change in progress: a
    # session granted for the old password is therefore always older than the change.
    started_at = datetime.now(UTC)
    user = await db.scalar(select(User).where(User.email == body.email).with_for_update(read=True))
    await db.commit()  # do not hold a connection while hashing
    password_hash = user.password_hash if user else dummy_password_hash()
    password_matches = await run_in_threadpool(verify_password, body.password, password_hash)
    if user is None or not password_matches:
        raise HTTPException(status_code=401, detail="Incorrect email or password")

    _start_session(response, user, started_at)
    return user


@router.post("/password/forgot", status_code=202, response_model=Detail)
async def forgot_password(body: ForgotPasswordRequest, request: Request) -> Detail:
    """Email a reset link. The answer and its timing never tell whether the account exists."""
    await limit(f"forgot-ip:{client_ip(request)}", FORGOT_MAX_PER_IP, FORGOT_WINDOW_SECONDS)
    await limit(f"forgot:{body.email}", FORGOT_MAX_PER_EMAIL, FORGOT_WINDOW_SECONDS)
    await _enqueue_mail(worker.send_password_reset, body.email)
    return Detail(detail=RESET_REQUESTED)


@router.post("/password/reset", status_code=204)
async def reset_password(body: ResetPasswordRequest, db: DbSession) -> None:
    """Set a new password with a reset link; every session ends and none is started."""
    invalid = HTTPException(status_code=400, detail=RESET_LINK_INVALID)
    # Checked first, so a made-up token cannot make us hash passwords.
    user_id = await reset_token_owner(db, body.token)
    await db.commit()
    if user_id is None:
        raise invalid
    password_hash = await run_in_threadpool(hash_password, body.new_password)

    user = await lock_user(db, user_id)
    if user is None or not await use_reset_token(db, body.token):
        await db.rollback()
        raise invalid
    await set_password(db, user, password_hash)
    await db.commit()
    await _enqueue_mail(worker.send_password_changed, str(user_id))


@router.post("/password/change", status_code=204)
async def change_password(
    body: ChangePasswordRequest, response: Response, user: CurrentUser, db: DbSession
) -> None:
    """Change the password, keep this session (with a new cookie) and end all others."""
    await limit(f"change-password:{user.id}", CHANGE_MAX_ATTEMPTS, CHANGE_WINDOW_SECONDS)
    wrong = HTTPException(status_code=400, detail=WRONG_CURRENT_PASSWORD)
    verified_hash = user.password_hash
    if not await run_in_threadpool(verify_password, body.current_password, verified_hash):
        raise wrong
    password_hash = await run_in_threadpool(hash_password, body.new_password)

    locked = await lock_user(db, user.id)
    # Another change or reset may have won meanwhile; then this password is not current.
    if locked is None or locked.password_hash != verified_hash:
        await db.rollback()
        raise wrong
    await set_password(db, locked, password_hash)
    await db.commit()
    _start_session(response, locked, datetime.now(UTC))
    await _enqueue_mail(worker.send_password_changed, str(locked.id))


@router.post("/logout", status_code=204)
async def logout(
    response: Response,
    access_token: Annotated[str | None, Cookie(alias=ACCESS_TOKEN_COOKIE)] = None,
) -> None:
    if access_token is not None:
        try:
            claims = decode_claims(access_token)
        except InvalidToken:
            pass  # already unusable
        else:
            # On failure this raises and the cookie stays, so logout can be retried.
            await revoke(claims.jti, claims.expires_at)
    response.delete_cookie(**_cookie_attributes())


@router.get("/me", response_model=UserResponse)
async def me(user: CurrentUser) -> User:
    return user
