import uuid
from datetime import UTC, datetime, timedelta

import pytest
import redis
from sqlalchemy import update

from app.models import Approval, ApprovalStatus, Task, TaskStatus, User
from app.workflow import runner


@pytest.fixture(autouse=True)
def clean_redis(settings):
    from conftest import require_test_redis

    require_test_redis(settings.redis_url)
    yield
    with redis.Redis.from_url(settings.redis_url) as client:
        client.flushdb()


def ago(seconds: int) -> datetime:
    return datetime.now(UTC) - timedelta(seconds=seconds)


@pytest.fixture
def make_task(db):
    def make(status: TaskStatus, *, updated_seconds_ago: int = 0) -> Task:
        user = User(email=f"{uuid.uuid4()}@example.com", password_hash="x")
        db.add(user)
        db.flush()
        task = Task(user_id=user.id, prompt="p", recipient_email="r@example.com", status=status)
        db.add(task)
        db.commit()
        db.execute(
            update(Task).where(Task.id == task.id).values(updated_at=ago(updated_seconds_ago))
        )
        db.commit()
        return task

    return make


def add_approval(db, task, status: ApprovalStatus, *, decided_seconds_ago: int = 0) -> Approval:
    approval = Approval(
        task_id=task.id,
        payload={"kind": "send_email"},
        status=status,
        decided_at=None if status == ApprovalStatus.PENDING else ago(decided_seconds_ago),
    )
    db.add(approval)
    db.commit()
    return approval


def sweep() -> None:
    from app.worker import reconcile_stuck_tasks

    reconcile_stuck_tasks()


def test_a_queued_task_left_behind_is_enqueued_again(make_task, enqueued):
    stuck = make_task(TaskStatus.QUEUED, updated_seconds_ago=180)
    make_task(TaskStatus.QUEUED, updated_seconds_ago=10)  # still on its way

    sweep()

    assert enqueued == [("run_task", (str(stuck.id),))]


def test_a_decided_approval_whose_resume_was_lost_is_resumed(db, make_task, enqueued):
    stuck = make_task(TaskStatus.AWAITING_APPROVAL, updated_seconds_ago=600)
    decided = add_approval(db, stuck, ApprovalStatus.APPROVED, decided_seconds_ago=120)
    waiting = make_task(TaskStatus.AWAITING_APPROVAL, updated_seconds_ago=600)
    add_approval(db, waiting, ApprovalStatus.PENDING)
    just_decided = make_task(TaskStatus.AWAITING_APPROVAL, updated_seconds_ago=600)
    add_approval(db, just_decided, ApprovalStatus.APPROVED, decided_seconds_ago=10)

    sweep()

    assert enqueued == [("resume_task", (str(stuck.id), str(decided.id)))]


def test_a_running_task_past_the_time_limit_gets_the_right_job(db, make_task, enqueued):
    fresh_run = make_task(TaskStatus.RUNNING, updated_seconds_ago=1100)
    resumed = make_task(TaskStatus.RUNNING, updated_seconds_ago=1100)
    decided = add_approval(db, resumed, ApprovalStatus.CHANGES_REQUESTED, decided_seconds_ago=1100)
    make_task(TaskStatus.RUNNING, updated_seconds_ago=300)  # may still be running

    sweep()

    assert sorted(enqueued) == sorted(
        [
            ("run_task", (str(fresh_run.id),)),
            ("resume_task", (str(resumed.id), str(decided.id))),
        ]
    )


def test_finished_and_fresh_tasks_are_left_alone(db, make_task, enqueued):
    for status in (TaskStatus.COMPLETED, TaskStatus.FAILED, TaskStatus.CANCELLED):
        make_task(status, updated_seconds_ago=5000)
    make_task(TaskStatus.QUEUED)
    make_task(TaskStatus.RUNNING)

    sweep()

    assert enqueued == []


def test_a_second_sweep_soon_after_does_not_enqueue_again(make_task, enqueued):
    stuck = make_task(TaskStatus.QUEUED, updated_seconds_ago=180)

    sweep()
    sweep()

    assert enqueued == [("run_task", (str(stuck.id),))]


def test_status_changes_bump_updated_at(db, make_task):
    task = make_task(TaskStatus.QUEUED, updated_seconds_ago=3600)

    runner.fail_task(task.id, "boom")

    db.expire_all()
    assert db.get(Task, task.id).updated_at > ago(60)


def test_the_sweep_runs_every_minute():
    from app.worker import celery_app

    [entry] = celery_app.conf.beat_schedule.values()
    assert entry["task"] == "agentflow.reconcile_stuck_tasks"
    assert entry["schedule"] == 60
