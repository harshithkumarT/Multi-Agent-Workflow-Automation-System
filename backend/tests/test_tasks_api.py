import uuid

import pytest
from sqlalchemy import select, update

from app.models import Approval, ApprovalStatus, Task, TaskEvent, TaskStatus, User

BODY = {"prompt": "Compare LangGraph and CrewAI", "recipient_email": "boss@example.com"}


async def new_user(auth_client):
    return await auth_client(f"{uuid.uuid4()}@example.com")


def event_types(db, task_id) -> list[str]:
    db.expire_all()
    return list(
        db.scalars(
            select(TaskEvent.type).where(TaskEvent.task_id == task_id).order_by(TaskEvent.id)
        )
    )


def set_status(db, task_id, status: TaskStatus) -> None:
    db.execute(update(Task).where(Task.id == task_id).values(status=status))
    db.commit()


async def test_create_returns_202_queues_the_task_and_emits_created(auth_client, db, enqueued):
    user = await new_user(auth_client)

    response = await user.post("/tasks", json={**BODY, "prompt": "  Compare frameworks  "})

    assert response.status_code == 202
    body = response.json()
    assert body["status"] == "queued"
    assert body["prompt"] == "Compare frameworks"
    assert body["recipient_email"] == "boss@example.com"
    assert enqueued == [("run_task", (body["id"],))]
    assert event_types(db, uuid.UUID(body["id"])) == ["task.created"]
    task = db.get(Task, uuid.UUID(body["id"]))
    me = (await user.get("/auth/me")).json()
    assert str(task.user_id) == me["id"]


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("prompt", ""),
        ("prompt", "   \n\t "),
        ("prompt", "x" * 4001),
        ("recipient_email", "not-an-email"),
    ],
)
async def test_invalid_create_returns_422_naming_the_field(auth_client, db, enqueued, field, value):
    user = await new_user(auth_client)

    response = await user.post("/tasks", json={**BODY, field: value})

    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"] == ["body", field]
    assert enqueued == []
    assert db.scalars(select(Task)).all() == []


async def test_a_4000_character_prompt_is_accepted(auth_client, enqueued):
    user = await new_user(auth_client)

    response = await user.post("/tasks", json={**BODY, "prompt": "x" * 4000})

    assert response.status_code == 202


async def test_create_requires_authentication(client, enqueued):
    response = await client.post("/tasks", json=BODY)

    assert response.status_code == 401
    assert enqueued == []


async def test_the_same_idempotency_key_returns_the_first_task(auth_client, db, enqueued):
    user = await new_user(auth_client)
    headers = {"Idempotency-Key": "create-1"}

    first = await user.post("/tasks", json=BODY, headers=headers)
    second = await user.post("/tasks", json=BODY, headers=headers)

    assert first.status_code == second.status_code == 202
    assert first.json()["id"] == second.json()["id"]
    assert len(enqueued) == 1
    assert len(db.scalars(select(Task)).all()) == 1


async def test_idempotency_keys_are_per_user(auth_client, enqueued):
    alice = await new_user(auth_client)
    bob = await new_user(auth_client)
    headers = {"Idempotency-Key": "same-key"}

    first = await alice.post("/tasks", json=BODY, headers=headers)
    second = await bob.post("/tasks", json=BODY, headers=headers)

    assert first.json()["id"] != second.json()["id"]
    assert len(enqueued) == 2


async def test_the_idempotency_key_expires_after_24_hours(auth_client, settings, enqueued):
    import redis

    user = await new_user(auth_client)
    await user.post("/tasks", json=BODY, headers={"Idempotency-Key": "k"})

    with redis.Redis.from_url(settings.redis_url) as client:
        [key] = client.keys("idempotency:*")
        assert 86000 < client.ttl(key) <= 86400


async def test_the_eleventh_create_in_a_minute_returns_429(auth_client, enqueued):
    user = await new_user(auth_client)

    for _ in range(10):
        assert (await user.post("/tasks", json=BODY)).status_code == 202
    response = await user.post("/tasks", json=BODY)

    assert response.status_code == 429
    assert "Retry-After" in response.headers
    assert len(enqueued) == 10


async def test_list_returns_the_callers_tasks_newest_first_in_pages(auth_client, enqueued):
    user = await new_user(auth_client)
    other = await new_user(auth_client)
    ids = [(await user.post("/tasks", json=BODY)).json()["id"] for _ in range(5)]
    await other.post("/tasks", json=BODY)

    first = (await user.get("/tasks", params={"limit": 2})).json()
    second = (await user.get("/tasks", params={"limit": 2, "cursor": first["next_cursor"]})).json()
    third = (await user.get("/tasks", params={"limit": 2, "cursor": second["next_cursor"]})).json()

    seen = [t["id"] for page in (first, second, third) for t in page["items"]]
    assert seen == ids[::-1]
    assert third["next_cursor"] is None


async def test_list_rejects_a_bad_cursor_or_limit(auth_client):
    user = await new_user(auth_client)

    assert (await user.get("/tasks", params={"cursor": "garbage"})).status_code == 422
    assert (await user.get("/tasks", params={"limit": 0})).status_code == 422
    assert (await user.get("/tasks", params={"limit": 101})).status_code == 422


async def test_detail_includes_result_totals_and_the_pending_approval(auth_client, db, enqueued):
    user = await new_user(auth_client)
    task_id = uuid.UUID((await user.post("/tasks", json=BODY)).json()["id"])
    set_status(db, task_id, TaskStatus.AWAITING_APPROVAL)
    approval = Approval(
        task_id=task_id,
        payload={"kind": "send_email", "email_subject": "S", "email_body": "B", "report": "R"},
    )
    db.add(approval)
    db.commit()

    body = (await user.get(f"/tasks/{task_id}")).json()

    assert body["status"] == "awaiting_approval"
    assert body["result"] is None
    assert body["error"] is None
    assert body["total_input_tokens"] == 0
    assert body["total_output_tokens"] == 0
    assert float(body["cost_usd"]) == 0
    assert body["pending_approval"]["id"] == str(approval.id)
    assert body["pending_approval"]["payload"]["email_subject"] == "S"
    assert body["change_request_count"] == 0
    assert body["max_change_requests"] == 3


async def test_cancel_from_awaiting_approval_rejects_the_pending_approval(
    auth_client, db, enqueued
):
    user = await new_user(auth_client)
    task_id = uuid.UUID((await user.post("/tasks", json=BODY)).json()["id"])
    set_status(db, task_id, TaskStatus.AWAITING_APPROVAL)
    approval = Approval(task_id=task_id, payload={"kind": "send_email"})
    db.add(approval)
    db.commit()

    response = await user.post(f"/tasks/{task_id}/cancel")

    assert response.status_code == 200
    assert response.json()["status"] == "cancelled"
    db.expire_all()
    assert db.get(Approval, approval.id).status == ApprovalStatus.REJECTED
    assert event_types(db, task_id)[-1] == "task.cancelled"


@pytest.mark.parametrize("status", [TaskStatus.QUEUED, TaskStatus.RUNNING])
async def test_cancel_from_an_active_status(auth_client, db, enqueued, status):
    user = await new_user(auth_client)
    task_id = uuid.UUID((await user.post("/tasks", json=BODY)).json()["id"])
    set_status(db, task_id, status)

    response = await user.post(f"/tasks/{task_id}/cancel")

    assert response.status_code == 200
    db.expire_all()
    assert db.get(Task, task_id).status == TaskStatus.CANCELLED


@pytest.mark.parametrize(
    "status",
    [TaskStatus.COMPLETED, TaskStatus.REJECTED, TaskStatus.FAILED, TaskStatus.CANCELLED],
)
async def test_cancel_from_a_terminal_status_is_409(auth_client, db, enqueued, status):
    user = await new_user(auth_client)
    task_id = uuid.UUID((await user.post("/tasks", json=BODY)).json()["id"])
    set_status(db, task_id, status)

    response = await user.post(f"/tasks/{task_id}/cancel")

    assert response.status_code == 409
    assert "task.cancelled" not in event_types(db, task_id)


async def test_another_users_task_is_404_everywhere(auth_client, db, enqueued):
    alice = await new_user(auth_client)
    bob = await new_user(auth_client)
    task_id = (await alice.post("/tasks", json=BODY)).json()["id"]

    assert (await bob.get(f"/tasks/{task_id}")).status_code == 404
    assert (await bob.post(f"/tasks/{task_id}/cancel")).status_code == 404
    assert (await bob.get(f"/tasks/{task_id}/events")).status_code == 404
    assert (await bob.get("/tasks")).json()["items"] == []
    db.expire_all()
    assert db.get(Task, uuid.UUID(task_id)).status == TaskStatus.QUEUED


async def test_missing_task_is_404(auth_client):
    user = await new_user(auth_client)

    assert (await user.get(f"/tasks/{uuid.uuid4()}")).status_code == 404
    assert (await user.post(f"/tasks/{uuid.uuid4()}/cancel")).status_code == 404


async def test_task_creation_is_stored_for_the_caller_only(auth_client, db, enqueued):
    user = await new_user(auth_client)
    await user.post("/tasks", json=BODY)

    [task] = db.scalars(select(Task)).all()
    owner = db.get(User, task.user_id)
    me = (await user.get("/auth/me")).json()
    assert owner.email == me["email"]


async def test_a_broker_failure_fails_the_task_and_frees_the_key(
    auth_client, db, enqueued, monkeypatch
):
    from app import worker

    user = await new_user(auth_client)

    def broker_down(*args, **kwargs):
        raise ConnectionError("broker unavailable")

    monkeypatch.setattr(worker.run_task, "delay", broker_down)
    headers = {"Idempotency-Key": "retry-me"}

    response = await user.post("/tasks", json=BODY, headers=headers)

    assert response.status_code == 503
    [task] = db.scalars(select(Task)).all()
    assert task.status == TaskStatus.FAILED
    assert event_types(db, task.id)[-1] == "task.failed"

    monkeypatch.setattr(worker.run_task, "delay", lambda *a, **k: enqueued.append(a))
    retry = await user.post("/tasks", json=BODY, headers=headers)
    assert retry.status_code == 202
    assert retry.json()["id"] != str(task.id)


async def test_a_replay_with_a_different_request_is_422(auth_client, db, enqueued):
    user = await new_user(auth_client)
    headers = {"Idempotency-Key": "create-2"}
    first = await user.post("/tasks", json=BODY, headers=headers)

    same = await user.post(
        "/tasks", json={**BODY, "prompt": f"  {BODY['prompt']} "}, headers=headers
    )
    other_prompt = await user.post("/tasks", json={**BODY, "prompt": "else"}, headers=headers)
    other_recipient = await user.post(
        "/tasks", json={**BODY, "recipient_email": "else@example.com"}, headers=headers
    )

    assert same.status_code == 202
    assert same.json()["id"] == first.json()["id"]
    for response in (other_prompt, other_recipient):
        assert response.status_code == 422
        assert response.json() == {"detail": "Idempotency-Key reused with a different request"}
    assert len(enqueued) == 1


async def test_the_key_is_claimed_briefly_until_the_task_is_committed(
    auth_client, settings, enqueued, monkeypatch
):
    import redis

    from app.routes import tasks as tasks_routes

    user = await new_user(auth_client)
    real_emit = tasks_routes.emit_event_async
    ttls = []

    async def emit_checking_the_claim(*args, **kwargs):
        with redis.Redis.from_url(settings.redis_url) as client:
            [key] = client.keys("idempotency:*")
            ttls.append(client.ttl(key))
        return await real_emit(*args, **kwargs)

    monkeypatch.setattr(tasks_routes, "emit_event_async", emit_checking_the_claim)

    response = await user.post("/tasks", json=BODY, headers={"Idempotency-Key": "k2"})

    assert response.status_code == 202
    assert 0 < ttls[0] <= 60
    with redis.Redis.from_url(settings.redis_url) as client:
        [key] = client.keys("idempotency:*")
        assert client.ttl(key) > 86000


async def test_detail_counts_the_change_requests_already_made(auth_client, db, enqueued):
    user = await new_user(auth_client)
    task_id = uuid.UUID((await user.post("/tasks", json=BODY)).json()["id"])
    set_status(db, task_id, TaskStatus.AWAITING_APPROVAL)
    payload = {"kind": "send_email", "email_subject": "S", "email_body": "B", "report": "R"}
    for status in (
        ApprovalStatus.CHANGES_REQUESTED,
        ApprovalStatus.CHANGES_REQUESTED,
        ApprovalStatus.PENDING,
    ):
        db.add(Approval(task_id=task_id, payload=payload, status=status))
    db.commit()

    body = (await user.get(f"/tasks/{task_id}")).json()

    assert body["change_request_count"] == 2
    assert body["max_change_requests"] == 3


def refuse_enqueue(monkeypatch, before_raising=None):
    from app import worker

    def delay(task_id):
        if before_raising is not None:
            before_raising(uuid.UUID(task_id))
        raise ConnectionError("broker down")

    monkeypatch.setattr(worker.run_task, "delay", delay)


async def test_a_broker_failure_on_create_fails_the_task_with_one_event(
    auth_client, db, monkeypatch
):
    http = await new_user(auth_client)
    refuse_enqueue(monkeypatch)

    response = await http.post("/tasks", json=BODY)

    assert response.status_code == 503
    task = db.scalars(select(Task)).one()
    assert task.status == TaskStatus.FAILED
    assert event_types(db, task.id) == ["task.created", "task.failed"]


async def test_a_broker_failure_after_a_concurrent_cancel_emits_no_failure(
    auth_client, db, monkeypatch
):
    def cancel_meanwhile(task_id):
        set_status(db, task_id, TaskStatus.CANCELLED)

    http = await new_user(auth_client)
    refuse_enqueue(monkeypatch, cancel_meanwhile)

    response = await http.post("/tasks", json=BODY)

    assert response.status_code == 503
    task = db.scalars(select(Task)).one()
    db.refresh(task)
    assert task.status == TaskStatus.CANCELLED
    assert "task.failed" not in event_types(db, task.id)


async def race_with_an_event(db, task_id, request):
    """Run `request` while another session emits an event for the same task.

    The other session (standing in for a worker's emit_event) takes the task's event
    lock first; the request then locks the task row and waits for that event lock;
    and only then does the other session insert its event, whose foreign key needs a
    KEY SHARE lock on the task row. A request holding FOR UPDATE on the row would
    block that insert while the insert's session blocks the request: a deadlock.
    Returns the request's response and any error the event's session hit.
    """
    import asyncio

    from sqlalchemy import text

    from app.db import sync_session
    from app.events import _task_lock, emit_event

    with sync_session() as worker_session:
        await asyncio.to_thread(worker_session.execute, *_task_lock(task_id))
        pending = asyncio.create_task(request())
        for _ in range(100):
            waiting = db.scalar(
                text("SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND NOT granted")
            )
            db.commit()
            if waiting:
                break
            await asyncio.sleep(0.05)
        else:
            raise AssertionError("the request never waited for the event lock")
        error = None
        try:
            await asyncio.to_thread(emit_event, worker_session, task_id, "agent.started", "planner")
        except Exception as caught:  # a DeadlockDetected here is the bug
            error = caught
            await asyncio.to_thread(worker_session.rollback)
        return await pending, error


async def test_cancel_and_a_concurrent_event_do_not_deadlock(auth_client, db, enqueued):
    user = await new_user(auth_client)
    task_id = uuid.UUID((await user.post("/tasks", json=BODY)).json()["id"])
    set_status(db, task_id, TaskStatus.RUNNING)

    response, error = await race_with_an_event(
        db, task_id, lambda: user.post(f"/tasks/{task_id}/cancel")
    )

    assert error is None
    assert response.status_code == 200, response.text
    assert event_types(db, task_id)[-2:] == ["agent.started", "task.cancelled"]


async def test_a_decision_and_a_concurrent_event_do_not_deadlock(auth_client, db, enqueued):
    user = await new_user(auth_client)
    task_id = uuid.UUID((await user.post("/tasks", json=BODY)).json()["id"])
    set_status(db, task_id, TaskStatus.AWAITING_APPROVAL)
    approval = Approval(task_id=task_id, payload={"kind": "send_email"})
    db.add(approval)
    db.commit()

    response, error = await race_with_an_event(
        db,
        task_id,
        lambda: user.post(f"/approvals/{approval.id}/decision", json={"decision": "approved"}),
    )

    assert error is None
    assert response.status_code == 200, response.text
    assert event_types(db, task_id)[-2:] == ["agent.started", "approval.decided"]
