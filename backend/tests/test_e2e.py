"""The whole HTTP path with the real app, database, Redis and Celery jobs (run eagerly).

Only the paid edges are replaced: the model (FakeLLM), the web tools and the mailer.
"""

import asyncio
import json
import uuid

import httpx
import pytest

from app import worker
from app.llm import FakeLLM, ToolCall, ToolTurn, set_llm_for_tests
from app.mailer import set_mailer_for_tests
from app.memory import HashEmbedder, PgVectorMemoryStore, set_memory_store_for_tests
from app.tools.sanitize import wrap_untrusted
from app.workflow import nodes
from app.workflow.nodes import Draft, Plan, Review

RECIPIENT = "boss@example.com"
POLL_ATTEMPTS = 50
POLL_INTERVAL_SECONDS = 0.1


@pytest.fixture
def eager_celery():
    """Jobs run inside the request that enqueues them, and their errors propagate."""
    conf = worker.celery_app.conf
    saved = (conf.task_always_eager, conf.task_eager_propagates)
    conf.task_always_eager = True
    conf.task_eager_propagates = True
    yield
    conf.task_always_eager, conf.task_eager_propagates = saved


@pytest.fixture
def fakes(monkeypatch):
    """FakeLLM, offline tools and memory, and a mailer that records instead of sending."""

    def fake_run_tool(name: str, arguments: dict) -> str:
        return wrap_untrusted(f"{name}: {arguments}", "LangGraph https://x.dev")

    monkeypatch.setattr(nodes, "run_tool", fake_run_tool)
    set_memory_store_for_tests(PgVectorMemoryStore(HashEmbedder()))
    set_llm_for_tests(
        FakeLLM(
            {
                "planner": [Plan(steps=["search for frameworks", "write the report"])],
                "researcher": [
                    ToolTurn(
                        text=None,
                        tool_calls=[
                            ToolCall(
                                id="call-1",
                                name="web_search",
                                arguments={"query": "agent frameworks"},
                            )
                        ],
                    ),
                    ToolTurn(text="LangGraph is a framework."),
                ],
                "reviewer": [Review(verdict="approve", feedback="good")],
                "executor": [
                    Draft(
                        report="# Agent frameworks",
                        email_subject="Agent frameworks",
                        email_body="Here is the comparison.",
                    )
                ],
            }
        )
    )
    outbox: list[dict] = []
    set_mailer_for_tests(lambda **message: outbox.append(message))
    yield outbox
    set_mailer_for_tests(None)
    set_llm_for_tests(None)
    set_memory_store_for_tests(None)


async def wait_for_status(http: httpx.AsyncClient, task_id: str, status: str) -> dict:
    for _ in range(POLL_ATTEMPTS):
        response = await http.get(f"/tasks/{task_id}")
        response.raise_for_status()
        task = response.json()
        if task["status"] == status:
            return task
        await asyncio.sleep(POLL_INTERVAL_SECONDS)
    raise AssertionError(f"task {task_id} is {task['status']}, never reached {status}")


def sse_events(body: str) -> list[dict]:
    """The events of a finished SSE response, skipping keep-alive comments."""
    found = []
    for block in body.split("\n\n"):
        fields = {}
        for line in block.splitlines():
            if line and not line.startswith(":"):
                name, _, value = line.partition(":")
                fields[name] = value.removeprefix(" ")
        if "id" in fields:
            found.append({**fields, "id": int(fields["id"]), "type": fields["event"]})
    return found


async def test_register_create_approve_complete_and_replay(client, eager_celery, fakes):
    from app.main import app

    outbox = fakes
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, client=("10.0.1.1", 50000)),
        base_url="http://test",
    ) as http:
        credentials = {"email": f"{uuid.uuid4()}@example.com", "password": "test-password-123"}
        assert (await http.post("/auth/register", json=credentials)).status_code == 201
        assert (await http.post("/auth/login", json=credentials)).status_code == 200

        created = await http.post(
            "/tasks",
            json={"prompt": "Compare agent frameworks", "recipient_email": RECIPIENT},
        )
        assert created.status_code == 202, created.text
        task_id = created.json()["id"]

        paused = await wait_for_status(http, task_id, "awaiting_approval")
        approval = paused["pending_approval"]
        assert approval["payload"]["email_subject"] == "Agent frameworks"
        assert outbox == []

        decided = await http.post(
            f"/approvals/{approval['id']}/decision", json={"decision": "approved"}
        )
        assert decided.status_code == 200, decided.text

        done = await wait_for_status(http, task_id, "completed")

        # A repeated click (or a replayed request) finds the approval decided.
        again = await http.post(
            f"/approvals/{approval['id']}/decision", json={"decision": "approved"}
        )
        assert again.status_code == 409, again.text
        assert done["result"]["report"] == "# Agent frameworks"
        assert done["pending_approval"] is None

        assert len(outbox) == 1
        assert outbox[0]["to"] == RECIPIENT
        assert outbox[0]["subject"] == "Agent frameworks"

        replay = await http.get(f"/tasks/{task_id}/events", params={"after": 0})
        assert replay.status_code == 200
        assert replay.headers["content-type"].startswith("text/event-stream")

    events = sse_events(replay.text)
    types = [event["type"] for event in events]
    ids = [event["id"] for event in events]
    assert types[0] == "task.created"
    assert types[-1] == "task.completed"
    assert types.count("task.completed") == 1
    for expected in ("task.started", "approval.requested", "approval.decided", "side_effect.done"):
        assert expected in types, f"{expected} missing from {types}"
    assert types.index("approval.requested") < types.index("approval.decided")
    assert ids == sorted(set(ids)), f"ids are not strictly increasing: {ids}"
    assert all(json.loads(event["data"])["id"] == event["id"] for event in events)


async def test_cancel_while_the_email_is_being_sent_is_409_and_the_task_completes(
    auth_client, enqueued, fakes
):
    import threading

    from sqlalchemy import select

    from app.db import sync_session
    from app.models import TaskEvent
    from app.workflow.runner import resume_decision, run_segment

    sending, release = threading.Event(), threading.Event()
    outbox: list[dict] = []

    def slow_mailer(**message):
        sending.set()
        assert release.wait(10), "the test never released the send"
        outbox.append(message)

    http = await auth_client(f"{uuid.uuid4()}@example.com")
    created = await http.post(
        "/tasks", json={"prompt": "Compare agent frameworks", "recipient_email": RECIPIENT}
    )
    task_id = created.json()["id"]
    assert await asyncio.to_thread(run_segment, uuid.UUID(task_id)) == "awaiting_approval"
    approval_id = (await http.get(f"/tasks/{task_id}")).json()["pending_approval"]["id"]
    decided = await http.post(f"/approvals/{approval_id}/decision", json={"decision": "approved"})
    assert decided.status_code == 200

    set_mailer_for_tests(slow_mailer)
    resume = resume_decision(uuid.UUID(task_id), approval_id)
    segment = asyncio.create_task(asyncio.to_thread(run_segment, uuid.UUID(task_id), resume=resume))
    assert await asyncio.to_thread(sending.wait, 10)

    cancel = asyncio.create_task(http.post(f"/tasks/{task_id}/cancel"))
    await asyncio.sleep(0.5)
    assert not cancel.done()  # it waits for the send to finish, on the task's row lock
    release.set()
    response = await cancel

    assert response.status_code == 409
    assert response.json() == {
        "detail": "The email has already been sent; this task can no longer be cancelled."
    }
    assert await segment == "completed"
    assert (await http.get(f"/tasks/{task_id}")).json()["status"] == "completed"
    assert len(outbox) == 1
    with sync_session() as session:
        types = list(
            session.scalars(
                select(TaskEvent.type)
                .where(TaskEvent.task_id == uuid.UUID(task_id))
                .order_by(TaskEvent.id)
            )
        )
    assert types[-1] == "task.completed"
    assert "task.cancelled" not in types


async def test_cancel_after_the_email_was_sent_is_409(auth_client, enqueued, db):
    """A segment that sent the email but died before finishing leaves a done side effect."""
    from sqlalchemy import update

    from app.models import SideEffect, SideEffectStatus, Task, TaskStatus

    http = await auth_client(f"{uuid.uuid4()}@example.com")
    created = await http.post(
        "/tasks", json={"prompt": "Compare agent frameworks", "recipient_email": RECIPIENT}
    )
    task_id = uuid.UUID(created.json()["id"])
    db.execute(update(Task).where(Task.id == task_id).values(status=TaskStatus.RUNNING))
    db.add(
        SideEffect(
            task_id=task_id,
            idempotency_key=f"{task_id}:send_email:{uuid.uuid4()}",
            kind="send_email",
            status=SideEffectStatus.DONE,
            result={"message_id": "<m@agentflow>"},
        )
    )
    db.commit()

    response = await http.post(f"/tasks/{task_id}/cancel")

    assert response.status_code == 409
    assert response.json()["detail"] == (
        "The email has already been sent; this task can no longer be cancelled."
    )
    assert (await http.get(f"/tasks/{task_id}")).json()["status"] == "running"
