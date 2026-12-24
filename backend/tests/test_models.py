import uuid
from datetime import datetime
from decimal import Decimal

import pytest
from alembic.autogenerate import compare_metadata
from alembic.runtime.migration import MigrationContext
from sqlalchemy import delete, func, select, text
from sqlalchemy.exc import IntegrityError

from app.db import async_session, dispose_engines, get_sync_engine
from app.models import (
    Approval,
    ApprovalStatus,
    Base,
    LlmCall,
    Memory,
    SideEffect,
    SideEffectStatus,
    Task,
    TaskEvent,
    TaskStatus,
    User,
    owned_by_alembic,
)


def new_user() -> User:
    return User(email=f"{uuid.uuid4()}@example.com", password_hash="not-a-real-hash")


def new_task(db, **values) -> Task:
    user = new_user()
    db.add(user)
    db.flush()
    task = Task(
        user_id=user.id, prompt="research things", recipient_email="boss@example.com", **values
    )
    db.add(task)
    db.commit()
    return task


def new_approval(task: Task, **values) -> Approval:
    return Approval(task_id=task.id, payload={"email_subject": "Report"}, **values)


def side_effect(task: Task, key: str) -> SideEffect:
    return SideEffect(task_id=task.id, idempotency_key=key, kind="send_email")


def test_status_values_are_exact():
    assert [s.value for s in TaskStatus] == [
        "queued",
        "running",
        "awaiting_approval",
        "completed",
        "rejected",
        "failed",
        "cancelled",
    ]
    assert [s.value for s in ApprovalStatus] == [
        "pending",
        "approved",
        "rejected",
        "changes_requested",
    ]
    assert [s.value for s in SideEffectStatus] == ["pending", "done", "failed"]


def test_new_rows_get_defaults(db):
    task = new_task(db)
    approval = new_approval(task)
    effect = side_effect(task, "key-1")
    db.add_all([approval, effect])
    db.commit()
    db.expire_all()

    assert isinstance(task.id, uuid.UUID)
    assert task.status is TaskStatus.QUEUED
    assert task.revision_count == 0
    assert task.total_input_tokens == 0
    assert task.total_output_tokens == 0
    assert task.cost_usd == Decimal(0)
    assert task.result is None
    assert task.created_at.tzinfo is not None
    assert task.updated_at.tzinfo is not None
    assert approval.kind == "send_email"
    assert approval.status is ApprovalStatus.PENDING
    assert effect.status is SideEffectStatus.PENDING
    assert effect.completed_at is None


def test_updated_at_moves_when_a_task_changes(db):
    task = new_task(db)
    created = task.updated_at

    task.status = TaskStatus.RUNNING
    db.commit()

    assert isinstance(task.updated_at, datetime)
    assert task.updated_at > created


async def test_async_update_does_not_lazy_load_server_values(db):
    task_id = new_task(db).id
    try:
        async with async_session() as session:
            task = await session.get(Task, task_id)
            task.status = TaskStatus.RUNNING
            await session.commit()

            assert task.updated_at > task.created_at
    finally:
        await dispose_engines()


def test_clearing_a_json_result_stores_sql_null(db):
    task = new_task(db, result={"report": "done"})
    effect = side_effect(task, "null-key")
    effect.result = {"sent": True}
    db.add(effect)
    db.commit()

    task.result = None
    effect.result = None
    db.commit()

    assert db.scalar(select(Task.id).where(Task.result.is_(None))) == task.id
    assert db.scalar(select(SideEffect.id).where(SideEffect.result.is_(None))) == effect.id


def test_duplicate_idempotency_key_is_rejected(db):
    task = new_task(db)
    db.add(side_effect(task, "same-key"))
    db.commit()

    db.add(side_effect(task, "same-key"))
    with pytest.raises(IntegrityError, match="uq_side_effects_idempotency_key"):
        db.commit()


def test_only_one_pending_approval_per_task(db):
    task = new_task(db)
    db.add(new_approval(task))
    db.commit()

    db.add(new_approval(task))
    with pytest.raises(IntegrityError, match="uq_approvals_task_id_pending"):
        db.commit()


def test_decided_approvals_do_not_block_a_new_pending_one(db):
    task = new_task(db)
    db.add(new_approval(task, status=ApprovalStatus.CHANGES_REQUESTED))
    db.add(new_approval(task, status=ApprovalStatus.CHANGES_REQUESTED))
    db.add(new_approval(task))
    db.commit()

    assert db.scalar(select(func.count()).select_from(Approval)) == 3


def test_task_event_ids_increase_in_insert_order(db):
    task = new_task(db)
    ids = []
    for type_ in ("task.created", "task.started", "agent.started"):
        event = TaskEvent(task_id=task.id, type=type_, payload={})
        db.add(event)
        db.commit()
        ids.append(event.id)

    assert ids == sorted(ids)
    assert len(set(ids)) == 3


@pytest.mark.parametrize(
    "build",
    [
        lambda task: Task(
            user_id=task.user_id, prompt="p", recipient_email="a@example.com", status="bogus"
        ),
        lambda task: new_approval(task, status="bogus"),
        lambda task: SideEffect(
            task_id=task.id, idempotency_key="k", kind="send_email", status="bogus"
        ),
    ],
    ids=["task", "approval", "side_effect"],
)
def test_unknown_status_is_rejected_by_the_database(db, build):
    db.add(build(new_task(db)))

    with pytest.raises(IntegrityError, match="_status"):
        db.commit()


def test_deleting_a_task_removes_everything_that_belongs_to_it(db):
    task = new_task(db)
    db.add_all(
        [
            TaskEvent(task_id=task.id, type="task.created", payload={}),
            new_approval(task),
            side_effect(task, "cascade-key"),
            LlmCall(
                task_id=task.id,
                agent="planner",
                model="m",
                input_tokens=1,
                output_tokens=1,
                cost_usd=Decimal("0.0000000059"),
                latency_ms=5,
            ),
            Memory(user_id=task.user_id, task_id=task.id, content="c", embedding=[0.1] * 768),
        ]
    )
    db.commit()
    assert db.scalar(select(LlmCall.cost_usd)) == Decimal("0.0000000059")

    db.execute(delete(Task).where(Task.id == task.id))
    db.commit()

    for model in (TaskEvent, Approval, SideEffect, LlmCall, Memory):
        assert db.scalar(select(func.count()).select_from(model)) == 0, model.__name__


def test_vector_index_uses_hnsw_cosine(db):
    definition = db.scalar(
        text("SELECT indexdef FROM pg_indexes WHERE indexname = 'ix_memories_embedding'")
    )

    assert "USING hnsw (embedding vector_cosine_ops)" in definition


def test_migration_matches_the_models():
    with get_sync_engine().connect() as connection:
        context = MigrationContext.configure(connection, opts={"include_name": owned_by_alembic})

        assert compare_metadata(context, Base.metadata) == []
