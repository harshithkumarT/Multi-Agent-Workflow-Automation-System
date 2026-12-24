"""Forgotten-password reset, password change, and the sessions they end."""

import hashlib
import json
import logging
import re
import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from celery.exceptions import Retry
from pydantic import ValidationError
from sqlalchemy import select, text, update

from app import worker
from app.config import Settings
from app.mailer import MailError, MailRejected, set_mailer_for_tests
from app.main import app
from app.models import PasswordResetToken, User
from app.redis_client import close_redis
from app.security import create_token, decode_claims

EMAIL = "owner@example.com"
PASSWORD = "correct horse battery"
NEW_PASSWORD = "an entirely new password"
ACCEPTED = {"detail": "If that address has an account, a reset link is on its way."}
BAD_LINK = {"detail": "This reset link is invalid or has expired."}
LINK = re.compile(r"http://localhost:8080/reset-password\?token=([\w-]+)")


@pytest.fixture
def outbox():
    sent: list[dict] = []
    set_mailer_for_tests(lambda **message: sent.append(message))
    yield sent
    set_mailer_for_tests(None)


@pytest.fixture
def jobs(enqueued):
    """`jobs()` runs the mail jobs enqueued so far, as the worker would."""

    def run() -> None:
        pending, enqueued[:] = list(enqueued), []
        for name, args in pending:
            getattr(worker, name).apply(args=args, throw=True)

    return run


@pytest.fixture
async def owner(client):
    """A registered, logged-in client."""
    credentials = {"email": EMAIL, "password": PASSWORD}
    (await client.post("/auth/register", json=credentials)).raise_for_status()
    (await client.post("/auth/login", json=credentials)).raise_for_status()
    return client


def browser(address: str = "203.0.113.9") -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, client=(address, 50000)), base_url="http://test"
    )


async def log_in(http, password=PASSWORD, email=EMAIL):
    return await http.post("/auth/login", json={"email": email, "password": password})


async def forgot(http, email=EMAIL):
    return await http.post("/auth/password/forgot", json={"email": email})


async def reset(http, token, new_password=NEW_PASSWORD):
    return await http.post(
        "/auth/password/reset", json={"token": token, "new_password": new_password}
    )


async def change(http, current=PASSWORD, new=NEW_PASSWORD):
    return await http.post(
        "/auth/password/change", json={"current_password": current, "new_password": new}
    )


def token_in(message: dict) -> str:
    [token] = LINK.findall(message["body"])
    return token


@pytest.fixture
def new_link(jobs, outbox):
    async def request(http, email=EMAIL) -> str:
        assert (await forgot(http, email)).status_code == 202
        jobs()
        return token_in(outbox[-1])

    return request


# --- forgot -----------------------------------------------------------------


async def test_forgot_emails_a_link_and_stores_only_the_hash(owner, db, jobs, outbox):
    response = await forgot(owner, "  Owner@Example.com ")

    assert response.status_code == 202
    assert response.json() == ACCEPTED
    assert outbox == []  # sent by the job, after the response
    jobs()

    [message] = outbox
    assert message["to"] == EMAIL
    assert message["subject"] == "Reset your AgentFlow password"
    assert "expires in 30 minutes" in message["body"]
    assert "ignore" in message["body"]
    token = token_in(message)
    assert len(token) == 43  # 32 bytes, urlsafe
    row = db.scalars(select(PasswordResetToken)).one()
    assert row.token_hash == hashlib.sha256(token.encode()).hexdigest()
    assert row.used_at is None
    lifetime = row.expires_at - row.created_at
    assert timedelta(minutes=29) < lifetime <= timedelta(minutes=30, seconds=5)
    stored = db.execute(text("SELECT t::text FROM password_reset_tokens t")).scalar_one()
    assert token not in stored


async def test_forgot_is_the_same_for_an_unknown_address(owner, db, enqueued, jobs, outbox):
    known = await forgot(owner)
    unknown = await forgot(owner, "nobody@example.com")

    assert (unknown.status_code, unknown.json()) == (known.status_code, known.json())
    # The request does the same work for both; only the job looks the address up.
    assert enqueued == [
        ("send_password_reset", (EMAIL,)),
        ("send_password_reset", ("nobody@example.com",)),
    ]
    jobs()
    assert [message["to"] for message in outbox] == [EMAIL]
    assert len(db.scalars(select(PasswordResetToken)).all()) == 1


async def test_forgot_is_limited_per_address_known_or_not(client, enqueued):
    for email in (EMAIL, "nobody@example.com"):
        for _ in range(3):
            assert (await forgot(client, email)).status_code == 202
        refused = await forgot(client, email.upper())
        assert refused.status_code == 429
        assert 3500 < int(refused.headers["retry-after"]) <= 3600


async def test_forgot_is_limited_per_ip(client, enqueued):
    for number in range(10):
        assert (await forgot(client, f"user{number}@example.com")).status_code == 202
    assert (await forgot(client, "user10@example.com")).status_code == 429
    async with browser() as elsewhere:
        assert (await forgot(elsewhere, "user10@example.com")).status_code == 202


async def test_forgot_is_503_without_redis(client, settings, enqueued, monkeypatch):
    with monkeypatch.context() as patch:
        patch.setattr(settings, "redis_url", "redis://127.0.0.1:1/1")
        await close_redis()
        response = await forgot(client)
        await close_redis()
    assert response.status_code == 503
    assert enqueued == []


async def test_an_enqueue_failure_does_not_change_the_answer(owner, enqueued, monkeypatch, caplog):
    def broker_down(*args):
        raise ConnectionError("broker down")

    monkeypatch.setattr(worker.send_password_reset, "delay", broker_down)
    monkeypatch.setattr(worker.send_password_changed, "delay", broker_down)

    assert (await forgot(owner)).json() == ACCEPTED
    assert (await change(owner)).status_code == 204
    assert EMAIL not in caplog.text


# --- reset ------------------------------------------------------------------


async def test_reset_sets_the_password_without_logging_in(
    owner, db, jobs, outbox, enqueued, new_link
):
    token = await new_link(owner)
    async with browser() as visitor:
        response = await reset(visitor, token)

        assert response.status_code == 204
        assert "set-cookie" not in response.headers
        assert (await log_in(visitor)).status_code == 401
        assert (await log_in(visitor, NEW_PASSWORD)).status_code == 200
        assert (await visitor.get("/auth/me")).status_code == 200

    user = db.scalars(select(User)).one()
    assert enqueued == [("send_password_changed", (str(user.id),))]
    jobs()
    assert outbox[-1]["to"] == EMAIL
    assert outbox[-1]["subject"] == "Your AgentFlow password was changed"


async def test_a_link_works_once(owner, new_link):
    token = await new_link(owner)
    assert (await reset(owner, token)).status_code == 204

    again = await reset(owner, token, "yet another password")

    assert (again.status_code, again.json()) == (400, BAD_LINK)
    async with browser() as visitor:
        assert (await log_in(visitor, NEW_PASSWORD)).status_code == 200


async def test_two_simultaneous_uses_of_a_link_have_one_winner(owner, new_link):
    import asyncio

    token = await new_link(owner)
    responses = await asyncio.gather(
        reset(owner, token, "first password"), reset(owner, token, "second password")
    )
    assert sorted(r.status_code for r in responses) == [204, 400]


async def test_an_expired_link_is_refused(owner, db, new_link):
    token = await new_link(owner)
    db.execute(update(PasswordResetToken).values(expires_at=datetime.now(UTC)))
    db.commit()

    response = await reset(owner, token)

    assert (response.status_code, response.json()) == (400, BAD_LINK)
    assert (await owner.get("/auth/me")).status_code == 200


@pytest.mark.parametrize("token", ["", "unknown", "x" * 5000, "\u00e9\u4e16"])
async def test_an_unknown_link_is_refused(client, token):
    response = await reset(client, token)
    assert (response.status_code, response.json()) == (400, BAD_LINK)


async def test_a_newer_link_replaces_the_older_one(owner, new_link):
    older = await new_link(owner)
    newer = await new_link(owner)

    assert (await reset(owner, older)).status_code == 400
    assert (await reset(owner, newer)).status_code == 204


@pytest.mark.parametrize("password", ["seven77", "x" * 129])
async def test_reset_applies_the_password_rules_and_keeps_the_link(owner, new_link, password):
    token = await new_link(owner)

    response = await reset(owner, token, password)

    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"] == ["body", "new_password"]
    assert (await reset(owner, token)).status_code == 204


async def test_reset_ends_every_session(owner, new_link):
    async with browser() as other_device:
        assert (await log_in(other_device)).status_code == 200
        token = await new_link(owner)

        assert (await reset(other_device, token)).status_code == 204

        assert (await owner.get("/auth/me")).status_code == 401
        assert (await other_device.get("/auth/me")).status_code == 401


# --- change -----------------------------------------------------------------


async def test_change_keeps_this_session_and_ends_the_others(owner, db, jobs, outbox):
    old_cookie = owner.cookies["access_token"]
    async with browser() as other_device:
        assert (await log_in(other_device)).status_code == 200

        response = await change(owner)

        assert response.status_code == 204
        cookie = response.headers["set-cookie"].lower()
        assert "httponly" in cookie and "samesite=lax" in cookie and "max-age=3600" in cookie
        assert owner.cookies["access_token"] != old_cookie
        assert (await owner.get("/auth/me")).status_code == 200
        assert (await other_device.get("/auth/me")).status_code == 401
        # A copy of this device's old cookie is dead too.
        other_device.cookies.clear()
        other_device.cookies.set("access_token", old_cookie)
        assert (await other_device.get("/auth/me")).status_code == 401
        other_device.cookies.clear()
        assert (await log_in(other_device)).status_code == 401
        assert (await log_in(other_device, NEW_PASSWORD)).status_code == 200
    jobs()
    assert [(m["to"], m["subject"]) for m in outbox] == [
        (EMAIL, "Your AgentFlow password was changed")
    ]


async def test_change_with_a_wrong_current_password_changes_nothing(owner, enqueued):
    response = await change(owner, current="not the password")

    assert response.status_code == 400
    assert response.json() == {"detail": "The current password is incorrect."}
    assert "set-cookie" not in response.headers
    assert (await owner.get("/auth/me")).status_code == 200
    assert enqueued == []


@pytest.mark.parametrize("new", ["seven77", "x" * 129, PASSWORD])
async def test_change_applies_the_password_rules(owner, new):
    response = await change(owner, new=new)

    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"] == ["body", "new_password"]


async def test_change_requires_a_session(client):
    assert (await change(client)).status_code == 401


async def test_change_is_limited_per_user(owner):
    for _ in range(5):
        assert (await change(owner, current="not the password")).status_code == 400
    refused = await change(owner)
    assert refused.status_code == 429
    assert 800 < int(refused.headers["retry-after"]) <= 900


async def test_change_cancels_an_outstanding_reset_link(owner, new_link):
    token = await new_link(owner)
    assert (await change(owner)).status_code == 204
    assert (await reset(owner, token, "yet another password")).status_code == 400


# --- sessions and the change time -------------------------------------------


async def test_session_validity_is_exact_to_the_microsecond(owner, db):
    user = db.scalars(select(User)).one()
    changed_at = datetime.now(UTC) - timedelta(seconds=10)
    db.execute(update(User).values(password_changed_at=changed_at))
    db.commit()

    async def status(issued_at) -> int:
        owner.cookies.clear()
        owner.cookies.set("access_token", create_token(user.id, issued_at))
        return (await owner.get("/auth/me")).status_code

    assert await status(changed_at - timedelta(microseconds=1)) == 401
    assert await status(changed_at) == 200
    assert await status(changed_at + timedelta(microseconds=1)) == 200


async def test_login_works_when_the_change_time_is_ahead_of_this_clock(owner, db):
    """Another API host, its clock ahead by a little, changed the password."""
    db.execute(update(User).values(password_changed_at=datetime.now(UTC) + timedelta(seconds=2)))
    db.commit()

    assert (await owner.get("/auth/me")).status_code == 401
    assert (await log_in(owner)).status_code == 200
    assert (await owner.get("/auth/me")).status_code == 200


def test_tokens_carry_when_they_were_issued():
    issued_at = datetime(2026, 12, 25, 10, 0, 0, 123456, tzinfo=UTC)
    before = datetime.now(UTC)
    assert before <= decode_claims(create_token(uuid.uuid4())).issued_at <= datetime.now(UTC)
    future = datetime.now(UTC) + timedelta(seconds=5)
    assert decode_claims(create_token(uuid.uuid4(), future)).issued_at == future
    assert issued_at.microsecond == datetime.fromtimestamp(issued_at.timestamp(), UTC).microsecond


# --- the mail jobs ----------------------------------------------------------


def fail_mail(error: Exception) -> None:
    def send(**message):
        raise error

    set_mailer_for_tests(send)


async def test_mail_jobs_retry_a_temporary_failure_only(owner, db, outbox, enqueued):
    user_id = str(db.scalars(select(User)).one().id)
    for job, argument in (
        (worker.send_password_reset, EMAIL),
        (worker.send_password_changed, user_id),
    ):
        fail_mail(MailError("connection refused"))
        with pytest.raises(Retry):
            job.apply(args=[argument], throw=True, retries=0).get()
        fail_mail(MailRejected("no such mailbox"))
        job.apply(args=[argument], throw=True)  # ends quietly; retrying cannot help


async def test_the_token_is_never_logged(owner, enqueued, caplog, capfd, db, new_link, outbox):
    caplog.set_level(logging.DEBUG)
    token = await new_link(owner)
    await reset(owner, token)
    await reset(owner, token)

    bodies = []

    def fail(**message):
        bodies.append(message["body"])
        raise MailError("connection refused")

    set_mailer_for_tests(fail)
    await forgot(owner)
    [(_, args)] = [call for call in enqueued if call[0] == "send_password_reset"]
    with pytest.raises(MailError):
        # Every retry fails, so the job itself fails and Celery logs its error.
        worker.send_password_reset.apply(args=args, retries=3, throw=True)

    captured = capfd.readouterr()
    logs = caplog.text + captured.out + captured.err
    for secret in (token, token_in({"body": bodies[0]})):
        assert secret not in logs
        assert secret not in json.dumps(enqueued)
    assert "reset-password?token" not in logs
    assert db.execute(text("SELECT count(*) FROM task_events")).scalar_one() == 0


# --- settings ---------------------------------------------------------------


def test_public_app_url_defaults_and_is_checked(monkeypatch):
    monkeypatch.delenv("PUBLIC_APP_URL")
    assert Settings(_env_file=None).public_app_url == "http://localhost:8080"
    production = {"_env_file": None, "app_env": "production", "jwt_secret": "x" * 40}
    kept = Settings(**production, public_app_url="https://app.example.com/")
    assert kept.public_app_url == "https://app.example.com"
    for bad in ("javascript:alert(1)", "ftp://x.example", "app.example.com", "https://", ""):
        with pytest.raises(ValidationError, match="PUBLIC_APP_URL"):
            Settings(**production, public_app_url=bad)
