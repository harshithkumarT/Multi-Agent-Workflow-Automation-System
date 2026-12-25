import asyncio
import json
import random
import threading
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from decimal import Decimal

import httpx
import pytest
import redis
import redis.asyncio
import uvicorn
from redis.exceptions import ConnectionError as RedisConnectionError
from sqlalchemy import event as orm_event
from sqlalchemy import func, select

from app import events
from app.db import async_session, dispose_engines, sync_session
from app.models import Task, TaskEvent, User
from app.redis_client import close_redis

STREAM_TIMEOUT = httpx.Timeout(10.0)


def new_task(db, user_id: uuid.UUID | None = None) -> Task:
    if user_id is None:
        user = User(email=f"{uuid.uuid4()}@example.com", password_hash="not-a-real-hash")
        db.add(user)
        db.flush()
        user_id = user.id
    task = Task(user_id=user_id, prompt="research things", recipient_email="boss@example.com")
    db.add(task)
    db.commit()
    return task


def emit_in_new_session(task_id: uuid.UUID, type: str, **kwargs) -> int:
    with sync_session() as session:
        return events.emit_event(session, task_id, type, **kwargs)


async def emit(task_id: uuid.UUID, type: str, **kwargs) -> int:
    """Emit from a worker thread, as the Celery worker does, leaving the loop free."""
    return await asyncio.to_thread(emit_in_new_session, task_id, type, **kwargs)


def refuse_publish(*args, **kwargs):
    raise RedisConnectionError("redis is down")


@pytest.fixture
async def async_clients():
    """For tests that use the async engine or Redis client without the `client` fixture."""
    yield
    # Pooled connections belong to this test's event loop.
    await close_redis()
    await dispose_engines()


# --- emit_event and read_events ---------------------------------------------


async def test_read_events_returns_events_in_order_after_the_cursor(async_clients, db):
    task = new_task(db)
    ids = [
        events.emit_event(db, task.id, "task.created"),
        events.emit_event(db, task.id, "agent.started", agent="planner"),
        events.emit_event(db, task.id, "agent.completed", agent="planner", payload={"steps": 3}),
    ]

    async with async_session() as session:
        everything = await events.read_events(session, task.id, after_id=0)
        later = await events.read_events(session, task.id, after_id=ids[0])
        limited = await events.read_events(session, task.id, after_id=0, limit=1)

    assert [e.id for e in everything] == ids
    assert [e.type for e in everything] == ["task.created", "agent.started", "agent.completed"]
    assert everything[1].agent == "planner"
    assert everything[2].payload == {"steps": 3}
    assert everything[0].payload == {}
    assert [e.id for e in later] == ids[1:]
    assert [e.id for e in limited] == ids[:1]


async def test_read_events_ignores_other_tasks(async_clients, db):
    task, other = new_task(db), new_task(db)
    events.emit_event(db, other.id, "task.created")
    mine = events.emit_event(db, task.id, "task.created")

    async with async_session() as session:
        found = await events.read_events(session, task.id, after_id=0)

    assert [e.id for e in found] == [mine]


def test_emit_event_rejects_unknown_types(db):
    task = new_task(db)

    with pytest.raises(ValueError, match="unknown event type"):
        events.emit_event(db, task.id, "task.exploded")

    assert db.scalar(select(func.count()).select_from(TaskEvent)) == 0


def test_event_types_are_exact():
    assert events.EVENT_TYPES == {
        "task.created",
        "task.started",
        "agent.started",
        "agent.completed",
        "agent.note",
        "memory.recalled",
        "memory.saved",
        "tool.called",
        "tool.result",
        "review.verdict",
        "approval.requested",
        "approval.decided",
        "approval.reopened",
        "side_effect.done",
        "task.completed",
        "task.failed",
        "task.rejected",
        "task.cancelled",
    }


def test_emit_event_commits_then_publishes_the_task_id(db, settings):
    task = new_task(db)
    with redis.Redis.from_url(settings.redis_url) as client, client.pubsub() as pubsub:
        pubsub.subscribe(f"task_events:{task.id}")
        assert pubsub.get_message(timeout=2)["type"] == "subscribe"

        event_id = events.emit_event(db, task.id, "task.created")

        message = pubsub.get_message(timeout=2)
    assert message["data"] == str(task.id).encode()
    # Committed: visible from another connection.
    with sync_session() as other:
        assert other.get(TaskEvent, event_id).type == "task.created"


def test_emit_event_swallows_redis_failures(db, monkeypatch):
    task = new_task(db)
    monkeypatch.setattr(redis.Redis, "publish", refuse_publish)

    event_id = events.emit_event(db, task.id, "task.created")

    with sync_session() as other:
        assert other.get(TaskEvent, event_id) is not None


async def test_emit_event_async_commits_then_publishes(async_clients, db, settings):
    task = new_task(db)
    with redis.Redis.from_url(settings.redis_url) as client, client.pubsub() as pubsub:
        pubsub.subscribe(f"task_events:{task.id}")
        assert pubsub.get_message(timeout=2)["type"] == "subscribe"

        async with async_session() as session:
            event_id = await events.emit_event_async(
                session, task.id, "task.created", payload={"source": "api"}
            )

        message = pubsub.get_message(timeout=2)
    assert message["data"] == str(task.id).encode()
    with sync_session() as other:
        assert other.get(TaskEvent, event_id).payload == {"source": "api"}


async def test_emit_event_async_swallows_redis_failures(async_clients, db, monkeypatch):
    task = new_task(db)
    monkeypatch.setattr(redis.asyncio.Redis, "publish", refuse_publish)

    async with async_session() as session:
        event_id = await events.emit_event_async(session, task.id, "task.created")

    with sync_session() as other:
        assert other.get(TaskEvent, event_id) is not None


async def test_emit_event_async_rejects_unknown_types(async_clients, db):
    task = new_task(db)

    async with async_session() as session:
        with pytest.raises(ValueError, match="unknown event type"):
            await events.emit_event_async(session, task.id, "nope")


async def test_payload_values_are_stored_as_json_strings(async_clients, db):
    task = new_task(db)
    approval_id = uuid.uuid4()
    decided_at = datetime(2026, 12, 25, 9, 30, tzinfo=UTC)
    payload = {"approval_id": approval_id, "decided_at": decided_at, "cost": Decimal("0.0123")}

    sync_id = events.emit_event(db, task.id, "approval.decided", payload=payload)
    async with async_session() as session:
        async_id = await events.emit_event_async(
            session, task.id, "approval.decided", payload=payload
        )

    expected = {
        "approval_id": str(approval_id),
        "decided_at": "2026-12-25T09:30:00+00:00",
        "cost": "0.0123",
    }
    with sync_session() as other:
        assert other.get(TaskEvent, sync_id).payload == expected
        assert other.get(TaskEvent, async_id).payload == expected


def test_unserialisable_payload_is_rejected_and_nothing_is_written(db):
    task = new_task(db)

    with pytest.raises(TypeError, match="not JSON serializable"):
        events.emit_event(db, task.id, "tool.result", payload={"value": object()})
    db.rollback()

    assert db.scalar(select(func.count()).select_from(TaskEvent)) == 0


async def test_cursor_reader_sees_every_event_once_with_concurrent_emitters(async_clients, db):
    """Ids are assigned at INSERT; the per-task lock makes commits follow id order."""
    task = new_task(db)
    emitters, per_emitter = 4, 15
    total = emitters * per_emitter
    start = threading.Barrier(emitters)

    def emit_many() -> None:
        with sync_session() as session:
            # Widen the gap between INSERT and COMMIT, where an unlocked writer with a
            # lower id could commit after a writer with a higher one.
            orm_event.listen(
                session, "before_commit", lambda s: time.sleep(random.uniform(0, 0.01))
            )
            start.wait()
            for _ in range(per_emitter):
                events.emit_event(session, task.id, "tool.called")

    writers = [asyncio.create_task(asyncio.to_thread(emit_many)) for _ in range(emitters)]
    seen: list[int] = []
    cursor = 0
    async with asyncio.timeout(30):
        async with async_session() as session:
            while len(seen) < total and not all(w.done() for w in writers):
                batch = await events.read_events(session, task.id, after_id=cursor)
                await session.commit()
                seen.extend(e.id for e in batch)
                if batch:
                    cursor = batch[-1].id
            await asyncio.gather(*writers)
            # Pick up whatever committed after the last poll.
            seen.extend(e.id for e in await events.read_events(session, task.id, cursor))

    with sync_session() as other:
        all_ids = other.scalars(
            select(TaskEvent.id).where(TaskEvent.task_id == task.id).order_by(TaskEvent.id)
        ).all()
    assert len(all_ids) == total
    assert seen == all_ids


# --- GET /tasks/{task_id}/events --------------------------------------------


@pytest.fixture
async def live_server(client) -> AsyncIterator[str]:
    """The app on a real socket, in the test's event loop.

    httpx's ASGITransport buffers a whole response before returning it, so it
    cannot observe a stream that is still open.
    """
    from app.main import app

    config = uvicorn.Config(
        app,
        host="127.0.0.1",
        port=0,
        lifespan="off",
        log_config=None,
        timeout_graceful_shutdown=2,
    )
    server = uvicorn.Server(config)
    serving = asyncio.create_task(server.serve())
    async with asyncio.timeout(10):
        while not server.started:
            if serving.done():
                serving.result()
            await asyncio.sleep(0.01)
    port = server.servers[0].sockets[0].getsockname()[1]
    yield f"http://127.0.0.1:{port}"
    server.should_exit = True
    await asyncio.wait_for(serving, 10)


@pytest.fixture
async def owner(auth_client, db):
    """A logged-in user: their API client, their session cookie and their id."""
    email = f"{uuid.uuid4()}@example.com"
    user_client = await auth_client(email)
    user_id = db.scalar(select(User.id).where(User.email == email))
    return user_client, user_client.cookies["access_token"], user_id


@asynccontextmanager
async def open_stream(
    base_url: str, token: str, task_id: uuid.UUID, headers=None, params=None
) -> AsyncIterator[httpx.Response]:
    async with (
        httpx.AsyncClient(
            base_url=base_url,
            headers={"Cookie": f"access_token={token}", **(headers or {})},
            timeout=STREAM_TIMEOUT,
        ) as http,
        http.stream("GET", f"/tasks/{task_id}/events", params=params) as response,
    ):
        yield response


async def messages(response: httpx.Response) -> AsyncIterator[dict[str, str]]:
    """SSE messages as field dicts; a comment line becomes {"comment": text}."""
    message: dict[str, str] = {}
    async for line in response.aiter_lines():
        if line == "":
            if message:
                yield message
                message = {}
        elif line.startswith(":"):
            message["comment"] = line[1:].strip()
        else:
            name, _, value = line.partition(":")
            message[name] = value.removeprefix(" ")


async def next_event(stream: AsyncIterator[dict[str, str]]) -> dict[str, str]:
    """The next message that is an event, skipping keep-alive comments."""
    async for message in stream:
        if "id" in message:
            return message
    raise AssertionError("stream ended")


async def test_stream_replays_after_last_event_id(live_server, owner, db):
    _, token, user_id = owner
    task = new_task(db, user_id)
    first = events.emit_event(db, task.id, "task.created")
    second = events.emit_event(db, task.id, "task.started")
    third = events.emit_event(db, task.id, "agent.started", agent="planner", payload={"n": 1})

    async with (
        asyncio.timeout(5),
        open_stream(live_server, token, task.id, headers={"Last-Event-ID": str(first)}) as r,
    ):
        assert r.status_code == 200
        assert r.headers["content-type"].startswith("text/event-stream")
        directives = {d.strip() for d in r.headers["cache-control"].split(",")}
        # no-transform stops a proxy (Next's rewrite) from gzipping, and so buffering, it.
        assert {"no-cache", "no-transform"} <= directives
        assert r.headers["x-accel-buffering"] == "no"
        stream = messages(r)
        received = [await next_event(stream), await next_event(stream)]

    assert [m["id"] for m in received] == [str(second), str(third)]
    assert [m["event"] for m in received] == ["task.started", "agent.started"]
    data = json.loads(received[1]["data"])
    assert data["id"] == third
    assert data["type"] == "agent.started"
    assert data["agent"] == "planner"
    assert data["payload"] == {"n": 1}
    assert set(data) == {"id", "type", "agent", "payload", "created_at"}


async def test_stream_uses_after_query_without_last_event_id(live_server, owner, db):
    _, token, user_id = owner
    task = new_task(db, user_id)
    first = events.emit_event(db, task.id, "task.created")
    second = events.emit_event(db, task.id, "task.started")

    async with (
        asyncio.timeout(5),
        open_stream(live_server, token, task.id, params={"after": first}) as r,
    ):
        assert (await next_event(messages(r)))["id"] == str(second)


async def test_last_event_id_wins_over_after_query(live_server, owner, db):
    _, token, user_id = owner
    task = new_task(db, user_id)
    first = events.emit_event(db, task.id, "task.created")
    second = events.emit_event(db, task.id, "task.started")
    third = events.emit_event(db, task.id, "agent.started")

    async with (
        asyncio.timeout(5),
        open_stream(
            live_server,
            token,
            task.id,
            headers={"Last-Event-ID": str(second)},
            params={"after": first},
        ) as r,
    ):
        assert (await next_event(messages(r)))["id"] == str(third)


async def test_event_emitted_while_open_arrives_through_redis(live_server, owner, db, monkeypatch):
    _, token, user_id = owner
    task = new_task(db, user_id)
    events.emit_event(db, task.id, "task.created")
    # Only the Redis wake-up can deliver within the deadline below.
    monkeypatch.setattr(events, "WAKEUP_TIMEOUT_SECONDS", 30)

    async with asyncio.timeout(10), open_stream(live_server, token, task.id) as r:
        stream = messages(r)
        await next_event(stream)  # The stream is subscribed once it has replayed.
        await asyncio.sleep(0.2)  # Let it settle into waiting for a wake-up.
        later = await emit(task.id, "task.started")
        async with asyncio.timeout(2):
            assert (await next_event(stream))["id"] == str(later)


async def test_event_arrives_by_polling_when_publish_fails(live_server, owner, db, monkeypatch):
    _, token, user_id = owner
    task = new_task(db, user_id)
    events.emit_event(db, task.id, "task.created")
    monkeypatch.setattr(redis.Redis, "publish", refuse_publish)

    async with asyncio.timeout(10), open_stream(live_server, token, task.id) as r:
        stream = messages(r)
        await next_event(stream)
        await asyncio.sleep(0.2)
        later = await emit(task.id, "task.started")
        async with asyncio.timeout(3):
            assert (await next_event(stream))["id"] == str(later)


async def test_events_arrive_by_polling_when_subscribe_fails(live_server, owner, db, monkeypatch):
    _, token, user_id = owner
    task = new_task(db, user_id)
    events.emit_event(db, task.id, "task.created")
    monkeypatch.setattr(redis.asyncio.client.PubSub, "subscribe", refuse_publish)

    async with asyncio.timeout(10), open_stream(live_server, token, task.id) as r:
        assert r.status_code == 200
        stream = messages(r)
        await next_event(stream)
        later = await emit(task.id, "task.started")
        async with asyncio.timeout(3):
            assert (await next_event(stream))["id"] == str(later)


async def test_finished_task_replays_everything_then_reconnect_gets_204(live_server, owner, db):
    _, token, user_id = owner
    task = new_task(db, user_id)
    ids = [
        events.emit_event(db, task.id, "task.created"),
        events.emit_event(db, task.id, "task.started"),
        events.emit_event(db, task.id, "task.completed"),
    ]

    async with asyncio.timeout(5), open_stream(live_server, token, task.id) as r:
        assert r.status_code == 200
        received = [m async for m in messages(r) if "id" in m]
    assert [m["id"] for m in received] == [str(i) for i in ids]

    # A browser's EventSource reconnects with the last id it saw; 204 tells it to stop.
    for cursor in ({"headers": {"Last-Event-ID": str(ids[-1])}}, {"params": {"after": ids[-1]}}):
        async with asyncio.timeout(2), open_stream(live_server, token, task.id, **cursor) as r:
            assert r.status_code == 204
            assert await r.aread() == b""


async def test_cursor_past_the_terminal_event_gets_204(live_server, owner, db):
    _, token, user_id = owner
    task = new_task(db, user_id)
    events.emit_event(db, task.id, "task.failed")
    straggler = events.emit_event(db, task.id, "agent.completed")

    async with (
        asyncio.timeout(2),
        open_stream(live_server, token, task.id, headers={"Last-Event-ID": str(straggler)}) as r,
    ):
        assert r.status_code == 204


@pytest.mark.parametrize(
    "cursor",
    [
        {"headers": {"Last-Event-ID": "abc"}},
        {"headers": {"Last-Event-ID": "-1"}},
        {"params": {"after": "abc"}},
        {"params": {"after": "-1"}},
        # Past the largest bigint, which the event ids are.
        {"headers": {"Last-Event-ID": str(2**63)}},
        {"params": {"after": str(2**63)}},
    ],
)
async def test_invalid_cursor_is_422(auth_client, db, cursor):
    email = f"{uuid.uuid4()}@example.com"
    user_client = await auth_client(email)
    user_id = db.scalar(select(User.id).where(User.email == email))
    task = new_task(db, user_id)

    response = await user_client.get(f"/tasks/{task.id}/events", **cursor)

    assert response.status_code == 422


async def test_stream_ends_after_a_terminal_event(live_server, owner, db):
    _, token, user_id = owner
    task = new_task(db, user_id)
    events.emit_event(db, task.id, "task.created")
    events.emit_event(db, task.id, "task.completed")
    events.emit_event(db, task.id, "agent.started")  # Never sent: the stream has ended.

    async with asyncio.timeout(5), open_stream(live_server, token, task.id) as r:
        received = [m async for m in messages(r) if "id" in m]

    assert [m["event"] for m in received] == ["task.created", "task.completed"]


@pytest.mark.parametrize("terminal", ["task.failed", "task.rejected", "task.cancelled"])
async def test_stream_ends_after_every_terminal_type(live_server, owner, db, terminal):
    _, token, user_id = owner
    task = new_task(db, user_id)
    events.emit_event(db, task.id, terminal)

    async with asyncio.timeout(5), open_stream(live_server, token, task.id) as r:
        received = [m async for m in messages(r) if "id" in m]

    assert [m["event"] for m in received] == [terminal]


async def test_live_terminal_event_closes_the_stream(live_server, owner, db):
    _, token, user_id = owner
    task = new_task(db, user_id)
    events.emit_event(db, task.id, "task.created")

    async with asyncio.timeout(10), open_stream(live_server, token, task.id) as r:
        stream = messages(r)
        await next_event(stream)
        await emit(task.id, "task.completed")
        rest = [m async for m in stream if "id" in m]

    assert [m["event"] for m in rest] == ["task.completed"]


async def test_stream_sends_keepalive_comments(live_server, owner, db, monkeypatch):
    import fastapi.routing

    _, token, user_id = owner
    task = new_task(db, user_id)
    monkeypatch.setattr(fastapi.routing, "_PING_INTERVAL", 0.2)

    async with asyncio.timeout(5), open_stream(live_server, token, task.id) as r:
        async for message in messages(r):
            assert message == {"comment": "ping"}
            break


async def test_disconnect_releases_the_subscription(live_server, owner, db, settings):
    _, token, user_id = owner
    task = new_task(db, user_id)
    events.emit_event(db, task.id, "task.created")
    channel = f"task_events:{task.id}"

    def subscribers() -> int:
        with redis.Redis.from_url(settings.redis_url) as client:
            return dict(client.pubsub_numsub(channel))[channel.encode()]

    async with asyncio.timeout(5), open_stream(live_server, token, task.id) as r:
        await next_event(messages(r))
        assert subscribers() == 1

    for _ in range(100):
        if subscribers() == 0:
            break
        await asyncio.sleep(0.05)
    else:
        pytest.fail("the stream kept its Redis subscription after the client left")


async def test_stream_for_another_users_task_is_404(auth_client, db):
    await auth_client("alice@example.com")
    bob = await auth_client("bob@example.com")
    alice_id = db.scalar(select(User.id).where(User.email == "alice@example.com"))
    task = new_task(db, alice_id)

    response = await bob.get(f"/tasks/{task.id}/events")

    assert response.status_code == 404


async def test_stream_for_a_missing_task_is_404(auth_client):
    user_client = await auth_client("carol@example.com")

    response = await user_client.get(f"/tasks/{uuid.uuid4()}/events")

    assert response.status_code == 404


async def test_stream_requires_authentication(client, db):
    task = new_task(db)

    response = await client.get(f"/tasks/{task.id}/events")

    assert response.status_code == 401


async def open_streams_count(settings, user_id) -> int:
    async with redis.asyncio.Redis.from_url(settings.redis_url) as client:
        value = await client.get(f"sse-open:{user_id}")
    return int(value or 0)


async def test_a_user_may_hold_five_streams_and_the_sixth_gets_429(
    live_server, owner, db, settings
):
    from contextlib import AsyncExitStack

    from app.routes.events import MAX_STREAMS_PER_USER

    _, token, user_id = owner
    task = new_task(db, user_id)
    events.emit_event(db, task.id, "task.created")

    assert MAX_STREAMS_PER_USER == 5
    async with asyncio.timeout(20), AsyncExitStack() as stack:
        streams = []
        for _ in range(MAX_STREAMS_PER_USER):
            response = await stack.enter_async_context(open_stream(live_server, token, task.id))
            assert response.status_code == 200
            # Keep the reader: a collected one closes its stream.
            reader = messages(response)
            await next_event(reader)
            streams.append(reader)
        assert await open_streams_count(settings, user_id) == 5

        async with open_stream(live_server, token, task.id) as sixth:
            assert sixth.status_code == 429
            assert "streams" in (await sixth.aread()).decode()
        assert await open_streams_count(settings, user_id) == 5

    # Closed streams give their slots back once the server notices the disconnect.
    remaining = []
    for _ in range(50):  # up to 10 s
        remaining.append(await open_streams_count(settings, user_id))
        if remaining[-1] == 0:
            break
        await asyncio.sleep(0.2)  # noqa: ASYNC110 (polling another process's counter)
    assert remaining[-1] == 0, remaining
    async with asyncio.timeout(5), open_stream(live_server, token, task.id) as again:
        assert again.status_code == 200


async def test_the_open_stream_counter_expires_as_a_safety_net(live_server, owner, db, settings):
    from app.routes.events import STREAM_COUNTER_TTL_SECONDS

    _, token, user_id = owner
    task = new_task(db, user_id)
    events.emit_event(db, task.id, "task.created")

    async with asyncio.timeout(5), open_stream(live_server, token, task.id) as response:
        await next_event(messages(response))
        async with redis.asyncio.Redis.from_url(settings.redis_url) as client:
            ttl = await client.ttl(f"sse-open:{user_id}")
    # Longer than the edge's one-hour read timeout, so a live stream never loses its slot.
    assert 3600 < ttl <= STREAM_COUNTER_TTL_SECONDS
