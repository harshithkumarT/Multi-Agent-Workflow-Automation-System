"""Register, log in, log out and identify the current user."""

from typing import Annotated, Any

from fastapi import APIRouter, Cookie, HTTPException, Request, Response
from fastapi.concurrency import run_in_threadpool
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.config import get_settings
from app.deps import ACCESS_TOKEN_COOKIE, CurrentUser, DbSession
from app.models import User
from app.ratelimit import client_ip, limit
from app.revocation import revoke
from app.schemas import LoginRequest, RegisterRequest, UserResponse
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

router = APIRouter(prefix="/auth", tags=["auth"])


def _cookie_attributes() -> dict[str, Any]:
    return {
        "key": ACCESS_TOKEN_COOKIE,
        "httponly": True,
        "samesite": "lax",
        "secure": get_settings().app_env == "production",
    }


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

    user = await db.scalar(select(User).where(User.email == body.email))
    await db.commit()  # do not hold a connection while hashing
    password_hash = user.password_hash if user else dummy_password_hash()
    password_matches = await run_in_threadpool(verify_password, body.password, password_hash)
    if user is None or not password_matches:
        raise HTTPException(status_code=401, detail="Incorrect email or password")

    response.set_cookie(
        value=create_token(user.id),
        max_age=get_settings().jwt_ttl_minutes * 60,
        **_cookie_attributes(),
    )
    return user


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
