import asyncio
import uuid

import pytest
from sqlalchemy import select, update

from app.models import Approval, ApprovalStatus, Task, TaskEvent, TaskStatus

BODY = {"prompt": "Compare LangGraph and CrewAI", "recipient_email": "boss@example.com"}
DRAFT = {"kind": "send_email", "email_subject": "S", "email_body": "B", "report": "R"}


async def awaiting_task(user, db, enqueued) -> tuple[uuid.UUID, Approval]:
    """A task of `user` paused at the approval gate, as the worker leaves it."""
    task_id = uuid.UUID((await user.post("/tasks", json=BODY)).json()["id"])
    db.execute(update(Task).where(Task.id == task_id).values(status=TaskStatus.AWAITING_APPROVAL))
    approval = Approval(task_id=task_id, payload=DRAFT)
    db.add(approval)
    db.commit()
    enqueued.clear()
    return task_id, approval


async def new_user(auth_client):
    return await auth_client(f"{uuid.uuid4()}@example.com")


def decided_events(db, task_id) -> list[TaskEvent]:
    db.expire_all()
    return list(
        db.scalars(
            select(TaskEvent).where(
                TaskEvent.task_id == task_id, TaskEvent.type == "approval.decided"
            )
        )
    )


async def test_approve_records_the_decision_and_enqueues_one_resume(auth_client, db, enqueued):
    user = await new_user(auth_client)
    task_id, approval = await awaiting_task(user, db, enqueued)
    me = (await user.get("/auth/me")).json()

    response = await user.post(f"/approvals/{approval.id}/decision", json={"decision": "approved"})

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "approved"
    assert body["decided_by"] == me["id"]
    assert body["decided_at"] is not None
    db.expire_all()
    stored = db.get(Approval, approval.id)
    assert stored.status == ApprovalStatus.APPROVED
    assert str(stored.decided_by) == me["id"]
    assert stored.decided_at is not None
    assert enqueued == [("resume_task", (str(task_id), str(approval.id)))]
    [event] = decided_events(db, task_id)
    assert event.payload["decision"] == "approved"
    assert event.payload["approval_id"] == str(approval.id)


async def test_changes_requested_stores_the_feedback(auth_client, db, enqueued):
    user = await new_user(auth_client)
    _, approval = await awaiting_task(user, db, enqueued)

    response = await user.post(
        f"/approvals/{approval.id}/decision",
        json={"decision": "changes_requested", "feedback": "make it shorter"},
    )

    assert response.status_code == 200
    db.expire_all()
    assert db.get(Approval, approval.id).feedback == "make it shorter"
    assert len(enqueued) == 1


async def test_a_second_decision_is_409_and_enqueues_nothing(auth_client, db, enqueued):
    user = await new_user(auth_client)
    _, approval = await awaiting_task(user, db, enqueued)
    url = f"/approvals/{approval.id}/decision"
    await user.post(url, json={"decision": "approved"})

    response = await user.post(url, json={"decision": "rejected"})

    assert response.status_code == 409
    assert len(enqueued) == 1
    db.expire_all()
    assert db.get(Approval, approval.id).status == ApprovalStatus.APPROVED


async def test_ten_concurrent_approvals_have_one_winner(auth_client, db, enqueued):
    user = await new_user(auth_client)
    task_id, approval = await awaiting_task(user, db, enqueued)
    url = f"/approvals/{approval.id}/decision"

    responses = await asyncio.gather(
        *(user.post(url, json={"decision": "approved"}) for _ in range(10))
    )

    codes = sorted(r.status_code for r in responses)
    assert codes == [200] + [409] * 9
    assert len(enqueued) == 1
    assert len(decided_events(db, task_id)) == 1


@pytest.mark.parametrize("feedback", [None, "", "   "])
async def test_changes_requested_without_feedback_is_422(auth_client, db, enqueued, feedback):
    user = await new_user(auth_client)
    _, approval = await awaiting_task(user, db, enqueued)

    response = await user.post(
        f"/approvals/{approval.id}/decision",
        json={"decision": "changes_requested", "feedback": feedback},
    )

    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"] == ["body", "feedback"]
    assert enqueued == []


@pytest.mark.parametrize(
    "body",
    [{"decision": "maybe"}, {"decision": "approved", "feedback": "x" * 2001}, {}],
)
async def test_invalid_decision_bodies_are_422(auth_client, db, enqueued, body):
    user = await new_user(auth_client)
    _, approval = await awaiting_task(user, db, enqueued)

    response = await user.post(f"/approvals/{approval.id}/decision", json=body)

    assert response.status_code == 422
    assert enqueued == []


async def test_a_decision_after_cancel_is_409_and_enqueues_nothing(auth_client, db, enqueued):
    user = await new_user(auth_client)
    task_id, approval = await awaiting_task(user, db, enqueued)
    assert (await user.post(f"/tasks/{task_id}/cancel")).status_code == 200

    response = await user.post(f"/approvals/{approval.id}/decision", json={"decision": "approved"})

    assert response.status_code == 409
    assert enqueued == []
    assert decided_events(db, task_id) == []


async def test_another_users_approval_is_404_and_hidden(auth_client, db, enqueued):
    alice = await new_user(auth_client)
    bob = await new_user(auth_client)
    _, approval = await awaiting_task(alice, db, enqueued)

    response = await bob.post(f"/approvals/{approval.id}/decision", json={"decision": "approved"})

    assert response.status_code == 404
    assert enqueued == []
    assert (await bob.get("/approvals", params={"status": "pending"})).json()["items"] == []
    db.expire_all()
    assert db.get(Approval, approval.id).status == ApprovalStatus.PENDING


async def test_a_missing_approval_is_404(auth_client):
    user = await new_user(auth_client)

    response = await user.post(f"/approvals/{uuid.uuid4()}/decision", json={"decision": "approved"})

    assert response.status_code == 404


async def test_list_returns_the_callers_approvals_with_prompt_and_payload(
    auth_client, db, enqueued
):
    user = await new_user(auth_client)
    task_id, pending = await awaiting_task(user, db, enqueued)
    decided_task, decided = await awaiting_task(user, db, enqueued)
    await user.post(f"/approvals/{decided.id}/decision", json={"decision": "rejected"})

    only_pending = (await user.get("/approvals", params={"status": "pending"})).json()["items"]
    everything = (await user.get("/approvals")).json()["items"]

    [item] = only_pending
    assert item["id"] == str(pending.id)
    assert item["task_id"] == str(task_id)
    assert item["task_prompt"] == BODY["prompt"]
    assert item["recipient_email"] == BODY["recipient_email"]
    assert item["payload"] == DRAFT
    assert {a["id"] for a in everything} == {str(pending.id), str(decided.id)}


async def test_list_rejects_an_unknown_status(auth_client):
    user = await new_user(auth_client)

    assert (await user.get("/approvals", params={"status": "nope"})).status_code == 422


async def test_a_broker_failure_reopens_the_approval(auth_client, db, enqueued, monkeypatch):
    from app import worker

    user = await new_user(auth_client)
    _, approval = await awaiting_task(user, db, enqueued)

    def broker_down(*args, **kwargs):
        raise ConnectionError("broker unavailable")

    monkeypatch.setattr(worker.resume_task, "delay", broker_down)
    url = f"/approvals/{approval.id}/decision"

    assert (await user.post(url, json={"decision": "approved"})).status_code == 503
    db.expire_all()
    reopened = db.get(Approval, approval.id)
    assert reopened.status == ApprovalStatus.PENDING
    assert reopened.decided_by is None

    db.expire_all()
    types = [
        e.type for e in db.scalars(select(TaskEvent).where(TaskEvent.task_id == approval.task_id))
    ]
    assert types[-2:] == ["approval.decided", "approval.reopened"]

    monkeypatch.setattr(worker.resume_task, "delay", lambda *a, **k: enqueued.append(a))
    assert (await user.post(url, json={"decision": "approved"})).status_code == 200


async def test_a_broker_failure_after_the_decision_was_picked_up_keeps_it(
    auth_client, db, enqueued, monkeypatch
):
    from app import worker

    user = await new_user(auth_client)
    task_id, approval = await awaiting_task(user, db, enqueued)

    def picked_up_then_broker_down(*args, **kwargs):
        # The reconciler already started a segment for this decision.
        db.execute(update(Task).where(Task.id == task_id).values(status=TaskStatus.RUNNING))
        db.commit()
        raise ConnectionError("broker unavailable")

    monkeypatch.setattr(worker.resume_task, "delay", picked_up_then_broker_down)

    response = await user.post(f"/approvals/{approval.id}/decision", json={"decision": "approved"})

    assert response.status_code == 200
    db.expire_all()
    assert db.get(Approval, approval.id).status == ApprovalStatus.APPROVED
    types = [e.type for e in db.scalars(select(TaskEvent).where(TaskEvent.task_id == task_id))]
    assert "approval.reopened" not in types


async def test_the_inbox_is_paged_newest_first(auth_client, db, enqueued):
    user = await new_user(auth_client)
    ids = [str((await awaiting_task(user, db, enqueued))[1].id) for _ in range(3)]

    first = (await user.get("/approvals", params={"limit": 2})).json()
    second = (
        await user.get("/approvals", params={"limit": 2, "cursor": first["next_cursor"]})
    ).json()

    assert [a["id"] for a in first["items"] + second["items"]] == ids[::-1]
    assert second["next_cursor"] is None
    assert (await user.get("/approvals", params={"cursor": "garbage"})).status_code == 422
