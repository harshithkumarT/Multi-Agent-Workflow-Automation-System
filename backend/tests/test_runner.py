import threading
import uuid

import pytest
from celery.exceptions import Retry
from sqlalchemy import select, text, update
from sqlalchemy.exc import OperationalError

from app import locks
from app.db import get_async_engine, get_sync_engine
from app.llm import FakeLLM, LLMOutputError, ToolCall, ToolTurn, set_llm_for_tests
from app.mailer import MailError, set_mailer_for_tests
from app.memory import HashEmbedder, PgVectorMemoryStore, set_memory_store_for_tests
from app.models import (
    Approval,
    ApprovalStatus,
    SideEffect,
    SideEffectStatus,
    Task,
    TaskEvent,
    TaskStatus,
    User,
)
from app.tools.sanitize import wrap_untrusted
from app.workflow import graph as graph_module
from app.workflow import nodes, runner
from app.workflow.nodes import Draft, Plan, Review
from app.workflow.runner import TaskBusy, resume_decision, run_segment


def plan() -> Plan:
    return Plan(steps=["search for frameworks", "write the report"])


def research_turns() -> list:
    call = ToolCall(id="call-1", name="web_search", arguments={"query": "agent frameworks"})
    return [ToolTurn(text=None, tool_calls=[call]), ToolTurn(text="LangGraph is a framework.")]


def draft(n: int = 1) -> Draft:
    return Draft(
        report=f"# Report {n}",
        email_subject=f"Agent frameworks {n}",
        email_body=f"Here is the comparison ({n}).",
    )


def happy_script(**overrides) -> dict[str, list]:
    script = {
        "planner": [plan()],
        "researcher": research_turns(),
        "reviewer": [Review(verdict="approve", feedback="good")],
        "executor": [draft(1)],
    }
    script.update(overrides)
    return script


@pytest.fixture
def task(db) -> Task:
    user = User(email=f"{uuid.uuid4()}@example.com", password_hash="x")
    db.add(user)
    db.flush()
    task = Task(
        user_id=user.id, prompt="Compare agent frameworks", recipient_email="boss@example.com"
    )
    db.add(task)
    db.commit()
    return task


@pytest.fixture(autouse=True)
def memory_store():
    set_memory_store_for_tests(PgVectorMemoryStore(HashEmbedder()))
    yield
    set_memory_store_for_tests(None)


@pytest.fixture(autouse=True)
def tools(monkeypatch):
    def fake_run_tool(name: str, arguments: dict) -> str:
        return wrap_untrusted(f"{name}: {arguments}", "LangGraph https://x.dev")

    monkeypatch.setattr(nodes, "run_tool", fake_run_tool)


@pytest.fixture
def llm():
    """`llm(script)` installs a FakeLLM for the test."""

    def install(script: dict[str, list]) -> FakeLLM:
        fake = FakeLLM(script)
        set_llm_for_tests(fake)
        return fake

    yield install
    set_llm_for_tests(None)


@pytest.fixture
def outbox():
    """Recorded emails. Set `outbox.fail` to a count of sends that raise MailError."""

    class Outbox(list):
        fail = 0

    sent = Outbox()

    def record(**message):
        if sent.fail:
            sent.fail -= 1
            raise MailError("SMTP server unavailable")
        sent.append(message)

    set_mailer_for_tests(record)
    yield sent
    set_mailer_for_tests(None)


def fresh_task(db, task) -> Task:
    db.expire_all()
    return db.get(Task, task.id)


def approvals(db, task) -> list[Approval]:
    db.expire_all()
    return list(
        db.scalars(
            select(Approval).where(Approval.task_id == task.id).order_by(Approval.created_at)
        )
    )


def event_types(db, task) -> list[str]:
    db.expire_all()
    return list(
        db.scalars(
            select(TaskEvent.type).where(TaskEvent.task_id == task.id).order_by(TaskEvent.id)
        )
    )


def decide(db, approval: Approval, status: ApprovalStatus, feedback: str | None = None) -> dict:
    """What the decision API does: record the decision, then hand the resume job its id."""
    db.execute(
        update(Approval).where(Approval.id == approval.id).values(status=status, feedback=feedback)
    )
    db.commit()
    return {"approval_id": str(approval.id), "status": status.value, "feedback": feedback}


def agent_calls(llm: FakeLLM, agent: str) -> int:
    return sum(1 for call in llm.calls if call["agent"] == agent)


def test_first_run_pauses_at_the_approval_and_returns(db, task, llm, outbox):
    llm(happy_script())
    threads_before = threading.active_count()

    status = run_segment(task.id)

    assert status == "awaiting_approval"
    assert fresh_task(db, task).status == TaskStatus.AWAITING_APPROVAL
    [approval] = approvals(db, task)
    assert approval.status == ApprovalStatus.PENDING
    assert approval.payload == {
        "kind": "send_email",
        "email_subject": "Agent frameworks 1",
        "email_body": "Here is the comparison (1).",
        "report": "# Report 1",
        "concerns": [],
    }
    types = event_types(db, task)
    assert types[0] == "task.started"
    assert types[-1] == "approval.requested"
    assert threading.active_count() == threads_before
    assert outbox == []


def test_approved_resume_sends_once_and_completes(db, task, llm, outbox):
    llm(happy_script())
    run_segment(task.id)
    [approval] = approvals(db, task)

    status = run_segment(task.id, resume=decide(db, approval, ApprovalStatus.APPROVED))

    assert status == "completed"
    assert len(outbox) == 1
    assert outbox[0]["to"] == "boss@example.com"
    assert outbox[0]["subject"] == "Agent frameworks 1"
    done = fresh_task(db, task)
    assert done.status == TaskStatus.COMPLETED
    assert done.result["report"] == "# Report 1"
    assert done.result["email_subject"] == "Agent frameworks 1"
    assert done.result["send_result"]["message_id"]
    assert done.result["sources"] == ["https://x.dev"]
    assert "boss@example.com" not in str(done.result)
    assert event_types(db, task)[-1] == "task.completed"


def test_the_same_resume_run_twice_sends_one_email(db, task, llm, outbox):
    llm(happy_script())
    run_segment(task.id)
    [approval] = approvals(db, task)
    resume = decide(db, approval, ApprovalStatus.APPROVED)
    run_segment(task.id, resume=resume)

    status = run_segment(task.id, resume=resume)

    assert status == "completed"
    assert len(outbox) == 1
    assert fresh_task(db, task).status == TaskStatus.COMPLETED
    assert event_types(db, task).count("task.completed") == 1


def test_rejected_resume_sends_nothing(db, task, llm, outbox):
    llm(happy_script())
    run_segment(task.id)
    [approval] = approvals(db, task)

    status = run_segment(task.id, resume=decide(db, approval, ApprovalStatus.REJECTED))

    assert status == "rejected"
    assert outbox == []
    assert fresh_task(db, task).status == TaskStatus.REJECTED
    assert event_types(db, task)[-1] == "task.rejected"


def test_changes_requested_pauses_again_with_a_new_draft(db, task, llm, outbox):
    fake = llm(happy_script(executor=[draft(1), draft(2)]))
    run_segment(task.id)
    [first] = approvals(db, task)

    status = run_segment(
        task.id,
        resume=decide(db, first, ApprovalStatus.CHANGES_REQUESTED, "make it shorter"),
    )

    assert status == "awaiting_approval"
    assert fresh_task(db, task).status == TaskStatus.AWAITING_APPROVAL
    old, new = approvals(db, task)
    assert old.status == ApprovalStatus.CHANGES_REQUESTED
    assert new.status == ApprovalStatus.PENDING
    assert new.payload["email_subject"] == "Agent frameworks 2"
    assert new.payload != old.payload
    assert agent_calls(fake, "planner") == 1
    assert event_types(db, task).count("approval.requested") == 2
    assert outbox == []


def test_a_stale_resume_for_an_earlier_approval_is_ignored(db, task, llm, outbox):
    fake = llm(happy_script(executor=[draft(1), draft(2)]))
    run_segment(task.id)
    [first] = approvals(db, task)
    stale = decide(db, first, ApprovalStatus.CHANGES_REQUESTED, "make it shorter")
    run_segment(task.id, resume=stale)

    # A redelivered copy of the first resume job must not answer the second draft.
    status = run_segment(task.id, resume=stale)

    assert status == "awaiting_approval"
    assert agent_calls(fake, "executor") == 2
    assert [a.status for a in approvals(db, task)] == [
        ApprovalStatus.CHANGES_REQUESTED,
        ApprovalStatus.PENDING,
    ]


def test_cancelled_task_is_not_run(db, task, llm, outbox):
    fake = llm(happy_script())
    db.execute(update(Task).where(Task.id == task.id).values(status=TaskStatus.CANCELLED))
    db.commit()

    status = run_segment(task.id)

    assert status == "cancelled"
    assert fake.calls == []
    assert event_types(db, task) == []


def test_malformed_model_output_fails_the_task_without_raising(db, task, llm, outbox):
    llm(happy_script(planner=[LLMOutputError("planner: output did not match Plan")]))

    status = run_segment(task.id)

    assert status == "failed"
    failed = fresh_task(db, task)
    assert failed.status == TaskStatus.FAILED
    assert failed.error == runner.USER_ERROR_MESSAGES["LLMOutputError"]
    assert "output did not match Plan" not in failed.error
    assert event_types(db, task)[-1] == "task.failed"


def test_mail_error_is_retryable_and_a_retry_sends_one_email(db, task, llm, outbox):
    llm(happy_script())
    run_segment(task.id)
    [approval] = approvals(db, task)
    resume = decide(db, approval, ApprovalStatus.APPROVED)
    outbox.fail = 1

    with pytest.raises(MailError):
        run_segment(task.id, resume=resume)

    # Retries remain: nothing terminal is recorded, so the retry can still finish.
    assert fresh_task(db, task).status == TaskStatus.RUNNING
    assert "task.failed" not in event_types(db, task)

    status = run_segment(task.id, resume=resume)

    assert status == "completed"
    assert len(outbox) == 1
    assert event_types(db, task).count("task.completed") == 1


def test_mail_error_on_the_final_attempt_fails_the_task(db, task, llm, outbox):
    llm(happy_script())
    run_segment(task.id)
    [approval] = approvals(db, task)
    resume = decide(db, approval, ApprovalStatus.APPROVED)
    outbox.fail = 1

    with pytest.raises(MailError):
        run_segment(task.id, resume=resume, final_attempt=True)

    failed = fresh_task(db, task)
    assert failed.status == TaskStatus.FAILED
    assert failed.error == runner.USER_ERROR_MESSAGES["MailError"]
    assert "SMTP server unavailable" not in failed.error
    assert event_types(db, task)[-1] == "task.failed"
    db.expire_all()
    [effect] = db.scalars(select(SideEffect).where(SideEffect.task_id == task.id))
    assert effect.status == SideEffectStatus.FAILED
    assert outbox == []


def test_concurrent_runs_of_one_task_invoke_the_graph_once(db, task, llm, outbox, monkeypatch):
    llm(happy_script())
    started = threading.Event()
    release = threading.Event()
    planner_runs = []
    real_planner = graph_module.planner

    def slow_planner(state):
        planner_runs.append(1)
        started.set()
        assert release.wait(30)
        return real_planner(state)

    monkeypatch.setattr(graph_module, "planner", slow_planner)
    results: list[str] = []
    first = threading.Thread(target=lambda: results.append(run_segment(task.id)))
    first.start()
    try:
        assert started.wait(30)
        second = run_segment(task.id)
    finally:
        release.set()
        first.join(60)

    assert second == "running"
    assert results == ["awaiting_approval"]
    assert len(planner_runs) == 1


def test_redelivery_after_a_crash_continues_from_the_checkpoint(db, task, llm, outbox, monkeypatch):
    fake = llm(happy_script())
    real_executor = graph_module.executor
    crashes = []

    def crashing_executor(state):
        if not crashes:
            crashes.append(1)
            raise KeyboardInterrupt  # the worker is killed mid-step
        return real_executor(state)

    monkeypatch.setattr(graph_module, "executor", crashing_executor)
    with pytest.raises(KeyboardInterrupt):
        run_segment(task.id)
    assert fresh_task(db, task).status == TaskStatus.RUNNING

    status = run_segment(task.id)

    assert status == "awaiting_approval"
    assert agent_calls(fake, "planner") == 1
    assert agent_calls(fake, "researcher") == 2  # one pass: a tool turn and the findings
    assert agent_calls(fake, "reviewer") == 1
    assert len(approvals(db, task)) == 1
    assert event_types(db, task).count("task.started") == 1


def test_resume_decision_reads_the_decided_approval(db, task, llm, outbox):
    llm(happy_script())
    run_segment(task.id)
    [approval] = approvals(db, task)
    assert resume_decision(task.id, str(approval.id)) is None  # still pending

    decide(db, approval, ApprovalStatus.CHANGES_REQUESTED, "shorter")

    assert resume_decision(task.id, str(approval.id)) == {
        "approval_id": str(approval.id),
        "status": "changes_requested",
        "feedback": "shorter",
    }
    assert resume_decision(uuid.uuid4(), str(approval.id)) is None
    assert resume_decision(task.id, "not-a-uuid") is None


# The Celery jobs


def deliver(job, *args: str, between_retries=None):
    """Run a job the way a worker would, delivering each retry until it stops retrying.

    `between_retries(retry)` is called with each Retry before it is delivered.
    """
    from celery.exceptions import Retry

    retries = 0
    kwargs: dict = {}
    while True:
        try:
            return job.apply(args=list(args), kwargs=kwargs, retries=retries, throw=True).get()
        except Retry as retry:
            if between_retries is not None:
                between_retries(retry)
            retries += 1
            kwargs = dict(retry.sig.kwargs)


def test_celery_app_is_configured_for_redelivery():
    from app import worker
    from app.worker import celery_app, resume_task, run_task

    conf = celery_app.conf
    assert conf.task_acks_late is True
    assert conf.task_reject_on_worker_lost is True
    assert conf.worker_prefetch_multiplier == 1
    assert conf.task_time_limit == 900
    assert conf.task_soft_time_limit == 840
    assert conf.task_serializer == conf.result_serializer == "json"
    assert conf.accept_content == ["json"]
    for job in (run_task, resume_task):
        assert job.max_retries is None  # the jobs count their own retry budgets
    assert worker.MAX_RETRIES == 3
    assert MailError in worker.RETRYABLE_ERRORS
    assert LLMOutputError not in worker.RETRYABLE_ERRORS


def test_unacknowledged_jobs_come_back_soon_after_the_time_limit():
    from app.worker import celery_app

    conf = celery_app.conf
    # Redis redelivers an unacknowledged job after the visibility timeout. It must
    # outlast the hard time limit (or a running job is delivered twice) but not by
    # much (or a killed worker's job waits an hour, the default).
    timeout = conf.broker_transport_options["visibility_timeout"]
    assert conf.task_time_limit < timeout == 1200
    # On a cold shutdown (SIGQUIT), running jobs get this long, then are requeued at once.
    assert 0 < conf.worker_soft_shutdown_timeout == 50


def test_resume_job_retries_a_mail_error_and_sends_once(db, task, llm, outbox):
    from app.worker import resume_task, run_task

    llm(happy_script())
    assert deliver(run_task, str(task.id)) == "awaiting_approval"
    [approval] = approvals(db, task)
    decide(db, approval, ApprovalStatus.APPROVED)
    outbox.fail = 1

    assert deliver(resume_task, str(task.id), str(approval.id)) == "completed"
    assert len(outbox) == 1
    assert "task.failed" not in event_types(db, task)


def test_resume_job_fails_the_task_once_retries_are_exhausted(db, task, llm, outbox):
    from app.worker import resume_task

    llm(happy_script())
    run_segment(task.id)
    [approval] = approvals(db, task)
    decide(db, approval, ApprovalStatus.APPROVED)
    outbox.fail = 100

    with pytest.raises(MailError):
        deliver(resume_task, str(task.id), str(approval.id))

    assert outbox.fail == 100 - 4  # the first attempt and three retries
    assert fresh_task(db, task).status == TaskStatus.FAILED
    assert event_types(db, task).count("task.failed") == 1


def test_resume_job_for_a_pending_approval_does_nothing(db, task, llm, outbox):
    from app.worker import resume_task

    fake = llm(happy_script())
    run_segment(task.id)
    [approval] = approvals(db, task)
    calls = len(fake.calls)

    assert deliver(resume_task, str(task.id), str(approval.id)) == "awaiting_approval"
    assert len(fake.calls) == calls


# Task 10 fix round 1


@pytest.fixture
def redis_cleanup(settings):
    import redis

    from conftest import require_test_redis

    require_test_redis(settings.redis_url)
    yield
    with redis.Redis.from_url(settings.redis_url) as client:
        client.flushdb()


@pytest.fixture
def held_lock():
    """`held_lock(task_id)` takes the task's advisory lock as another worker would."""
    connections = []

    def hold(task_id):
        connection = get_sync_engine().connect().execution_options(isolation_level="AUTOCOMMIT")
        connection.execute(
            text("SELECT pg_advisory_lock(:namespace, hashtext(:key))"),
            {"namespace": locks.TASK_SEGMENT, "key": str(task_id)},
        )
        connections.append(connection)
        return connection

    yield hold
    for connection in connections:
        if not connection.closed:
            release(connection)


def release(connection) -> None:
    connection.invalidate()
    connection.close()


def test_a_resume_that_finds_the_task_locked_retries_instead_of_dropping(
    db, task, llm, outbox, held_lock, redis_cleanup
):
    from app.worker import resume_task

    llm(happy_script())
    run_segment(task.id)
    [approval] = approvals(db, task)
    resume = decide(db, approval, ApprovalStatus.APPROVED)
    lock = held_lock(task.id)

    with pytest.raises(TaskBusy):
        run_segment(task.id, resume=resume)
    with pytest.raises(Retry) as retry:
        resume_task.apply(args=[str(task.id), str(approval.id)], throw=True)
    assert isinstance(retry.value.exc, TaskBusy)

    release(lock)
    assert deliver(resume_task, str(task.id), str(approval.id)) == "completed"
    assert len(outbox) == 1


def test_a_run_that_finds_a_queued_task_locked_retries(db, task, llm, outbox, held_lock):
    llm(happy_script())
    held_lock(task.id)

    with pytest.raises(TaskBusy):
        run_segment(task.id)


def test_busy_retries_do_not_use_up_the_failure_budget(
    db, task, llm, outbox, held_lock, redis_cleanup
):
    from app.worker import resume_task

    llm(happy_script())
    run_segment(task.id)
    [approval] = approvals(db, task)
    decide(db, approval, ApprovalStatus.APPROVED)
    lock = held_lock(task.id)
    busy = []

    def after_retry(retry):
        if isinstance(retry.exc, TaskBusy):
            busy.append(1)
            if len(busy) == 5:
                release(lock)
                outbox.fail = 3  # three failures still leave the final attempt

    assert deliver(resume_task, str(task.id), str(approval.id), between_retries=after_retry) == (
        "completed"
    )
    assert len(busy) == 5
    assert len(outbox) == 1
    assert "task.failed" not in event_types(db, task)


def test_a_stale_resume_redelivered_after_a_crash_does_not_answer_the_new_draft(
    db, task, llm, outbox, monkeypatch
):
    fake = llm(happy_script(executor=[draft(1), draft(2), draft(3)]))
    run_segment(task.id)
    [first] = approvals(db, task)
    assert first.interrupt_id
    stale = decide(db, first, ApprovalStatus.CHANGES_REQUESTED, "make it shorter")
    real_pause = runner._pause
    crashes = []

    def crash_before_recording(*args, **kwargs):
        if not crashes:
            crashes.append(1)
            raise KeyboardInterrupt  # killed after the second draft, before its approval
        return real_pause(*args, **kwargs)

    monkeypatch.setattr(runner, "_pause", crash_before_recording)
    with pytest.raises(KeyboardInterrupt):
        run_segment(task.id, resume=stale)

    status = run_segment(task.id, resume=stale)

    assert status == "awaiting_approval"
    assert agent_calls(fake, "executor") == 2
    assert checkpoint_values(task)["change_request_count"] == 1
    old, new = approvals(db, task)
    assert new.status == ApprovalStatus.PENDING
    assert new.payload["email_subject"] == "Agent frameworks 2"
    assert new.interrupt_id and new.interrupt_id != old.interrupt_id


def test_a_message_redelivered_too_often_fails_the_task_once(db, task, monkeypatch, redis_cleanup):
    from app import worker

    deliveries = []

    def crashing_segment(task_id, **kwargs):
        deliveries.append(1)
        return "running"  # as if the worker died before acknowledging

    monkeypatch.setattr(worker, "run_segment", crashing_segment)

    for _ in range(7):
        worker.run_task.apply(args=[str(task.id)], task_id="message-1", throw=True)

    assert len(deliveries) == worker.MAX_DELIVERIES
    failed = fresh_task(db, task)
    assert failed.status == TaskStatus.FAILED
    assert "delivered" in failed.error
    assert event_types(db, task).count("task.failed") == 1


def test_a_failure_to_record_failed_is_logged_and_does_not_mask_the_error(
    db, task, llm, outbox, monkeypatch, caplog
):
    llm(happy_script())
    run_segment(task.id)
    [approval] = approvals(db, task)
    resume = decide(db, approval, ApprovalStatus.APPROVED)
    outbox.fail = 1

    def database_down(*args, **kwargs):
        raise OperationalError("UPDATE tasks", {}, Exception("connection lost"))

    monkeypatch.setattr(runner, "_fail", database_down)

    with pytest.raises(MailError):
        run_segment(task.id, resume=resume, final_attempt=True)

    assert "could not mark task" in caplog.text


def test_a_retryable_error_before_the_graph_on_the_final_attempt_fails_the_task(
    db, task, llm, monkeypatch
):
    llm(happy_script())

    def database_down(task_id):
        raise OperationalError("SELECT pg_try_advisory_lock", {}, Exception("connection lost"))

    monkeypatch.setattr(runner, "task_lock", database_down)

    with pytest.raises(OperationalError):
        run_segment(task.id, final_attempt=True)

    assert fresh_task(db, task).status == TaskStatus.FAILED
    assert event_types(db, task) == ["task.failed"]


def test_worker_process_init_replaces_inherited_connection_pools():
    from app.worker import _reset_connections_after_fork

    sync_pool = get_sync_engine().pool
    async_pool = get_async_engine().sync_engine.pool

    _reset_connections_after_fork()

    assert get_sync_engine().pool is not sync_pool
    assert get_async_engine().sync_engine.pool is not async_pool


# Fix round 2


def checkpoint_values(task) -> dict:
    from langgraph.checkpoint.postgres import PostgresSaver

    from app.db import psycopg_dsn
    from app.workflow.graph import build_graph

    with PostgresSaver.from_conn_string(psycopg_dsn()) as saver:
        config = {"configurable": {"thread_id": str(task.id)}}
        return build_graph(saver).get_state(config).values


def database_error() -> OperationalError:
    return OperationalError("UPDATE tasks", {}, Exception("connection lost"))


def test_a_deterministic_failure_that_cannot_be_recorded_is_retried(
    db, task, llm, outbox, monkeypatch, redis_cleanup
):
    from app.worker import run_task

    bad = LLMOutputError("planner: output did not match Plan")
    llm(happy_script(planner=[bad, bad]))
    real_fail = runner._fail
    calls = []

    def fail_once(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise database_error()
        return real_fail(*args, **kwargs)

    monkeypatch.setattr(runner, "_fail", fail_once)

    assert deliver(run_task, str(task.id)) == "failed"

    assert len(calls) == 2
    assert fresh_task(db, task).status == TaskStatus.FAILED
    assert event_types(db, task).count("task.failed") == 1


def test_a_poisoned_message_whose_failure_cannot_be_recorded_retries_to_fail(
    db, task, monkeypatch, redis_cleanup
):
    from app import worker

    monkeypatch.setattr(worker, "run_segment", lambda task_id, **kwargs: "running")
    real_fail_task = worker.fail_task
    calls = []

    def fail_task_once(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise database_error()
        return real_fail_task(*args, **kwargs)

    monkeypatch.setattr(worker, "fail_task", fail_task_once)
    for _ in range(worker.MAX_DELIVERIES):
        worker.run_task.apply(args=[str(task.id)], task_id="message-2", throw=True)

    with pytest.raises(Retry) as retry:
        worker.run_task.apply(args=[str(task.id)], task_id="message-2", throw=True)
    kwargs = retry.value.sig.kwargs
    assert kwargs["poisoned"] is True
    result = worker.run_task.apply(
        args=[str(task.id)], kwargs=kwargs, task_id="message-2", retries=1, throw=True
    )

    assert result.get() == "failed"
    assert fresh_task(db, task).status == TaskStatus.FAILED
    assert event_types(db, task).count("task.failed") == 1


def test_a_job_that_misses_the_lock_never_fails_the_task(db, task, llm, held_lock, monkeypatch):
    llm(happy_script())
    held_lock(task.id)

    def database_down(task_id, resume):
        raise database_error()

    monkeypatch.setattr(runner, "_lock_miss_verdict", database_down)

    with pytest.raises(TaskBusy):
        run_segment(task.id, final_attempt=True)

    assert fresh_task(db, task).status == TaskStatus.QUEUED
    assert event_types(db, task) == []


def test_an_approval_without_an_interrupt_id_is_still_accepted(db, task, llm, outbox):
    llm(happy_script())
    run_segment(task.id)
    [approval] = approvals(db, task)
    db.execute(update(Approval).where(Approval.id == approval.id).values(interrupt_id=None))
    db.commit()

    status = run_segment(task.id, resume=decide(db, approval, ApprovalStatus.APPROVED))

    assert status == "completed"
    assert len(outbox) == 1


def test_cancel_before_the_sender_stops_the_email(db, task, llm, outbox, monkeypatch):
    llm(happy_script())
    run_segment(task.id)
    [approval] = approvals(db, task)
    resume = decide(db, approval, ApprovalStatus.APPROVED)
    real_sender = graph_module.sender

    def cancel_then_send(state):
        # The user cancels while the resume is between the gate and the send.
        from app.db import sync_session

        with sync_session() as session:
            session.execute(
                update(Task).where(Task.id == task.id).values(status=TaskStatus.CANCELLED)
            )
            session.commit()
        return real_sender(state)

    monkeypatch.setattr(graph_module, "sender", cancel_then_send)

    status = run_segment(task.id, resume=resume)

    assert status == "cancelled"
    assert outbox == []
    assert fresh_task(db, task).status == TaskStatus.CANCELLED
    types = event_types(db, task)
    assert not {"task.completed", "task.rejected", "task.failed", "side_effect.done"} & set(types)


# Tasks 12-13 fix round 1: the stored error is a message for the user, not the exception


def failed_event_error(db, task) -> str:
    db.expire_all()
    return db.scalar(
        select(TaskEvent.payload["error"].astext).where(
            TaskEvent.task_id == task.id, TaskEvent.type == "task.failed"
        )
    )


def test_an_unexpected_exception_is_stored_as_a_generic_message(db, task, llm, caplog):
    secret = "connection string postgres://admin:hunter2@db/internal"
    llm(happy_script(planner=[RuntimeError(secret)]))

    with pytest.raises(RuntimeError):
        run_segment(task.id)

    failed = fresh_task(db, task)
    assert failed.status == TaskStatus.FAILED
    assert failed.error == runner.INTERNAL_ERROR_MESSAGE
    assert secret not in failed.error
    assert secret not in failed_event_error(db, task)
    # The full error stays in the server log.
    assert f"RuntimeError: {secret}" in caplog.text


def test_research_that_fails_every_tool_call_gets_a_readable_message(db, task, llm, monkeypatch):
    monkeypatch.setattr(
        nodes, "run_tool", lambda name, arguments: f"{nodes.TOOL_ERROR_PREFIX} provider down"
    )
    llm(happy_script())

    assert run_segment(task.id) == "failed"

    failed = fresh_task(db, task)
    assert failed.error == "The research step failed: every search attempt failed."
    assert "provider down" not in failed.error
    assert failed_event_error(db, task) == failed.error


def groq_error(cls, status: int, retry_after: str | None = None):
    import groq
    import httpx

    headers = {"retry-after": retry_after} if retry_after is not None else {}
    response = httpx.Response(
        status,
        headers=headers,
        request=httpx.Request("POST", "https://api.groq.com/openai/v1/chat/completions"),
    )
    assert issubclass(cls, groq.APIStatusError)
    return cls("provider says no", response=response, body=None)


def test_a_rate_limited_model_call_is_retried_after_the_providers_delay(db, task, llm, outbox):
    import groq

    from app.worker import run_task

    llm(happy_script(planner=[groq_error(groq.RateLimitError, 429, "7"), plan()]))
    delays: list = []

    status = deliver(run_task, str(task.id), between_retries=lambda r: delays.append(r.when))

    assert status == "awaiting_approval"
    assert delays == [7]
    assert "task.failed" not in event_types(db, task)


def test_a_provider_server_error_is_retried(db, task, llm, outbox):
    import groq

    from app.worker import run_task

    llm(happy_script(planner=[groq_error(groq.InternalServerError, 503), plan()]))

    assert deliver(run_task, str(task.id)) == "awaiting_approval"


def test_a_provider_that_stays_busy_fails_the_task_with_a_friendly_message(db, task, llm, outbox):
    import groq

    from app.worker import run_task

    llm(happy_script(planner=[groq_error(groq.RateLimitError, 429) for _ in range(4)]))

    with pytest.raises(groq.RateLimitError):
        deliver(run_task, str(task.id))

    failed = fresh_task(db, task)
    assert failed.status == TaskStatus.FAILED
    assert failed.error == (
        "The AI provider is busy. The task was retried but could not finish; "
        "please try again shortly."
    )
    assert "provider says no" not in failed.error
    assert event_types(db, task).count("task.failed") == 1


@pytest.mark.parametrize(
    "retry_after, expected",
    [("7", 7), ("2.5", 2.5), ("1000", 60), ("0", 0), (None, None), ("soon", None)],
)
def test_retry_after_is_honoured_and_capped(retry_after, expected):
    import groq

    from app.worker import provider_retry_after

    error = groq_error(groq.RateLimitError, 429, retry_after)

    assert provider_retry_after(error) == expected
    assert provider_retry_after(MailError("down")) is None
