import uuid
from datetime import UTC, datetime, timedelta

import jwt
import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from redis.asyncio import Redis
from sqlalchemy import select

from app.config import DEV_JWT_SECRET, get_settings
from app.main import create_app
from app.models import User
from app.ratelimit import limit
from app.security import InvalidToken, create_token, decode_token, hash_password, verify_password

EMAIL = "a@example.com"
PASSWORD = "correct horse battery"


async def register(client, email=EMAIL, password=PASSWORD):
    return await client.post("/auth/register", json={"email": email, "password": password})


async def login(client, email=EMAIL, password=PASSWORD):
    return await client.post("/auth/login", json={"email": email, "password": password})


# --- register ---------------------------------------------------------------


async def test_register_returns_the_user_without_the_password_hash(client, db):
    response = await register(client)

    assert response.status_code == 201
    body = response.json()
    assert set(body) == {"id", "email", "created_at"}
    assert body["email"] == EMAIL
    stored = db.scalars(select(User)).one()
    assert str(stored.id) == body["id"]
    assert stored.password_hash.startswith("$argon2id$")


async def test_emails_are_stored_trimmed_and_lowercase(client):
    response = await register(client, email="  Mixed.Case@Example.COM ")

    assert response.json()["email"] == "mixed.case@example.com"
    assert (await login(client, email="MIXED.CASE@example.com")).status_code == 200


async def test_a_duplicate_email_returns_409_whatever_its_case(client):
    await register(client)

    response = await register(client, email=EMAIL.upper())

    assert response.status_code == 409


@pytest.mark.parametrize(
    ("field", "value"),
    [("password", "seven77"), ("password", "x" * 129), ("email", "not-an-email")],
)
async def test_invalid_registration_returns_422_naming_the_field(client, field, value):
    payload = {"email": EMAIL, "password": PASSWORD, field: value}

    response = await client.post("/auth/register", json=payload)

    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"] == ["body", field]


# --- login, me, logout ------------------------------------------------------


async def test_wrong_password_and_unknown_email_are_indistinguishable(client):
    await register(client)

    wrong_password = await login(client, password="not the password")
    unknown_email = await login(client, email="nobody@example.com")

    assert wrong_password.status_code == unknown_email.status_code == 401
    assert wrong_password.json() == unknown_email.json()
    assert "set-cookie" not in wrong_password.headers


async def test_login_sets_a_protected_cookie(client):
    await register(client)

    response = await login(client)

    assert response.status_code == 200
    assert response.json()["email"] == EMAIL
    cookie = response.headers["set-cookie"].lower()
    assert cookie.startswith("access_token=")
    assert "httponly" in cookie
    assert "samesite=lax" in cookie
    assert "max-age=3600" in cookie
    assert "secure" not in cookie


async def test_the_cookie_is_secure_in_production(client, settings, monkeypatch):
    await register(client)
    monkeypatch.setattr(settings, "app_env", "production")

    response = await login(client)

    assert "; secure" in response.headers["set-cookie"].lower()


async def test_me_requires_the_cookie(client):
    assert (await client.get("/auth/me")).status_code == 401

    await register(client)
    await login(client)
    response = await client.get("/auth/me")

    assert response.status_code == 200
    assert response.json()["email"] == EMAIL
    assert "password_hash" not in response.json()


async def test_logout_clears_the_cookie(client):
    await register(client)
    await login(client)

    response = await client.post("/auth/logout")

    assert response.status_code == 204
    assert "max-age=0" in response.headers["set-cookie"].lower()
    assert "access_token" not in client.cookies
    assert (await client.get("/auth/me")).status_code == 401


@pytest.mark.parametrize("token", ["garbage", None])
async def test_me_rejects_bad_tokens_and_tokens_of_missing_users(client, token):
    client.cookies.set("access_token", token or create_token(uuid.uuid4()))

    assert (await client.get("/auth/me")).status_code == 401


async def test_auth_client_gives_each_user_a_separate_session(auth_client):
    first = await auth_client("first@example.com")
    second = await auth_client("second@example.com")

    assert (await first.get("/auth/me")).json()["email"] == "first@example.com"
    assert (await second.get("/auth/me")).json()["email"] == "second@example.com"


# --- rate limiting ----------------------------------------------------------


async def test_the_sixth_login_attempt_for_one_email_returns_429(client):
    await register(client)
    for _ in range(5):
        assert (await login(client, password="not the password")).status_code == 401

    # Even the right password is refused, and changing case does not help.
    response = await login(client, email=EMAIL.upper())

    assert response.status_code == 429
    assert 1 <= int(response.headers["retry-after"]) <= 60
    assert (await login(client, email="other@example.com")).status_code == 401


async def test_the_window_is_fixed_and_always_expires(client, settings):
    await limit("test:window", max_calls=2, window_seconds=60)
    async with Redis.from_url(settings.redis_url) as redis:
        await redis.expire("ratelimit:test:window", 30)

        await limit("test:window", max_calls=2, window_seconds=60)
        with pytest.raises(HTTPException) as refused:
            await limit("test:window", max_calls=2, window_seconds=60)

        # Later calls count against the window without extending it.
        assert 0 < await redis.ttl("ratelimit:test:window") <= 30
    assert refused.value.status_code == 429
    assert 0 < int(refused.value.headers["Retry-After"]) <= 30


# --- security ---------------------------------------------------------------


def test_password_hashes_verify_only_the_right_password():
    hashed = hash_password(PASSWORD)

    assert hashed != hash_password(PASSWORD)
    assert verify_password(PASSWORD, hashed)
    assert not verify_password("not the password", hashed)
    assert not verify_password(PASSWORD, "not-a-hash")


def test_a_token_round_trips_the_user_id():
    user_id = uuid.uuid4()

    assert decode_token(create_token(user_id)) == user_id


def signed(claims, secret=None, algorithm="HS256"):
    return jwt.encode(claims, secret or get_settings().jwt_secret, algorithm=algorithm)


def in_one_hour():
    return datetime.now(UTC) + timedelta(hours=1)


@pytest.mark.parametrize(
    "make_token",
    [
        lambda: signed({"sub": str(uuid.uuid4()), "exp": datetime.now(UTC) - timedelta(seconds=1)}),
        lambda: signed({"sub": str(uuid.uuid4()), "exp": in_one_hour()}, secret="z" * 40),
        lambda: signed({"sub": str(uuid.uuid4())}),
        lambda: signed({"exp": in_one_hour()}),
        lambda: signed({"sub": "not-a-uuid", "exp": in_one_hour()}),
        lambda: jwt.encode({"sub": str(uuid.uuid4()), "exp": in_one_hour()}, None, "none"),
    ],
    ids=["expired", "wrong-secret", "no-exp", "no-sub", "bad-sub", "unsigned"],
)
def test_untrustworthy_tokens_are_rejected(make_token):
    with pytest.raises(InvalidToken):
        decode_token(make_token())


# --- startup ----------------------------------------------------------------


def test_the_app_refuses_to_start_in_production_with_the_default_secret(monkeypatch):
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("JWT_SECRET", DEV_JWT_SECRET)
    get_settings.cache_clear()
    try:
        with pytest.raises(ValidationError, match="JWT_SECRET"):
            create_app()
    finally:
        get_settings.cache_clear()
