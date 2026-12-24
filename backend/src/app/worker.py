"""The Celery app and its jobs. Each job runs one segment of a task's workflow.

Start a worker with: `celery -A app.worker worker --loglevel=INFO`.

A job's message is acknowledged only after the job returns, so a killed worker's
job is delivered again; run_segment then continues from the task's checkpoint.

Celery beat runs reconcile_stuck_tasks every minute, which re-enqueues jobs that
were lost (see its docstring). Run beat once per deployment: `celery -A app.worker beat`.
"""

import logging
import random
import uuid
from collections.abc import Callable
from datetime import timedelta

import groq
from celery import Celery
from celery import Task as Job
from celery.signals import setup_logging, worker_init, worker_process_init
from celery.utils.time import get_exponential_backoff_interval
from redis.exceptions import RedisError
from sqlalchemy import and_, func, or_, select, true

from app.config import get_settings
from app.db import get_async_engine, get_sync_engine, sync_session
from app.llm import LLM_NOT_CONFIGURED_MESSAGE, gemini_error_details, llm_configured
from app.logging import configure_logging
from app.mailer import MailRejected, send_email
from app.models import Approval, ApprovalStatus, Task, TaskStatus, User
from app.passwords import (
    CHANGED_BODY,
    CHANGED_SUBJECT,
    RESET_SUBJECT,
    create_reset_token,
    reset_body,
)
from app.redis_client import get_sync_redis
from app.workflow.runner import (
    RETRYABLE_ERRORS,
    TaskBusy,
    current_status,
    fail_task,
    reconcile_count_key,
    resume_decision,
    run_segment,
    setup_checkpointer,
)

# Failures (retryable errors) and busy waits have separate budgets, so waiting for
# another job's lock never brings a job closer to failing its task.
MAX_RETRIES = 3
RETRY_BACKOFF_FACTOR_SECONDS = 10
RETRY_BACKOFF_MAX_SECONDS = 300
# A provider's Retry-After is honoured up to this; longer waits use the backoff.
MAX_RETRY_AFTER_SECONDS = 60
# Enough to outlast the longest segment another job can be running (task_time_limit).
MAX_BUSY_RETRIES = 300
BUSY_COUNTDOWN_SECONDS = 2
BUSY_JITTER_SECONDS = 3
# A message delivered this often without being acknowledged keeps killing its worker.
MAX_DELIVERIES = 5
DELIVERY_COUNT_TTL_SECONDS = 24 * 60 * 60

# Redis redelivers a job not acknowledged within this time. Above task_time_limit, so
# a job still running is never delivered twice; well below the 1 h default, so a
# killed worker's job comes back in about 20 minutes.
VISIBILITY_TIMEOUT_SECONDS = 1200
# On a cold shutdown (SIGQUIT, which docker-compose.yml sends on stop), running jobs
# get this long to finish; then the worker cancels the unfinished ones and their
# messages go back to the queue at once, instead of waiting for the visibility
# timeout. A warm shutdown (SIGTERM) waits for running jobs without a limit. Keep it
# below the container's stop grace period (docker-compose.yml: 60 s).
SOFT_SHUTDOWN_TIMEOUT_SECONDS = 50

RECONCILE_INTERVAL_SECONDS = 60
# How long a task may sit before its job is presumed lost.
QUEUED_GRACE_SECONDS = 120
DECIDED_GRACE_SECONDS = 60
RUNNING_GRACE_SECONDS = 900 + 120  # task_time_limit plus a margin
# A task re-enqueued by one sweep is skipped by the sweeps that overlap it.
RECONCILE_CLAIM_TTL_SECONDS = 120
RECONCILE_BATCH_SIZE = 500
# A task whose job is lost this many times is failed instead of re-enqueued again:
# something about it keeps killing or losing its job.
MAX_RECONCILES = 3
RECONCILE_COUNT_TTL_SECONDS = 24 * 60 * 60
TOO_MANY_RECONCILES_MESSAGE = (
    "The task kept stalling and was stopped after 3 automatic restarts. Try again."
)

logger = logging.getLogger(__name__)

celery_app = Celery("agentflow")
celery_app.conf.update(
    broker_url=get_settings().redis_url,
    result_backend=get_settings().redis_url,
    task_serializer="json",
    result_serializer="json",
    accept_content=["json"],
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    worker_prefetch_multiplier=1,
    task_time_limit=900,
    task_soft_time_limit=840,
    broker_connection_retry_on_startup=True,
    broker_transport_options={"visibility_timeout": VISIBILITY_TIMEOUT_SECONDS},
    worker_soft_shutdown_timeout=SOFT_SHUTDOWN_TIMEOUT_SECONDS,
    beat_schedule={
        "reconcile-stuck-tasks": {
            "task": "agentflow.reconcile_stuck_tasks",
            "schedule": RECONCILE_INTERVAL_SECONDS,
            # A sweep that waited longer than the interval is superseded by the next.
            "options": {"expires": RECONCILE_INTERVAL_SECONDS},
        }
    },
)

# Retries are decided in _attempt, which counts both budgets itself.
JOB_OPTIONS = {"bind": True, "max_retries": None}


def _deliveries(job: Job) -> int:
    """How often this attempt's message has been delivered, counting this time.

    A retry is a new message (its retry count differs); only a redelivery of the
    same one, after a worker died holding it, counts again.
    """
    key = f"deliveries:{job.name}:{job.request.id}:{job.request.retries}"
    try:
        redis = get_sync_redis()
        count = redis.incr(key)
        redis.expire(key, DELIVERY_COUNT_TTL_SECONDS)
    except RedisError:
        logger.warning("could not count deliveries of %s", key, exc_info=True)
        return 0
    return int(count)


def provider_retry_after(error: BaseException) -> float | None:
    """The provider's Retry-After in seconds, capped; None if it sent none (or junk).

    Groq sends a Retry-After header, of which only the delta-seconds form is read (an
    HTTP date falls back to the backoff). Gemini sends `retryDelay: "7s"` in the body.
    """
    if isinstance(error, groq.APIStatusError):
        value = error.response.headers.get("retry-after")
    else:
        delays = [d["retryDelay"] for d in gemini_error_details(error) if "retryDelay" in d]
        value = str(delays[0]).removesuffix("s") if delays else None
    try:
        seconds = float(value) if value is not None else None
    except ValueError:
        return None
    if seconds is None or seconds < 0 or seconds != seconds:  # NaN
        return None
    seconds = min(seconds, MAX_RETRY_AFTER_SECONDS)
    return int(seconds) if seconds.is_integer() else seconds


def _fail_poisoned(job: Job, task_id: uuid.UUID, busy_retries: int) -> str:
    """Fail the task of a message that keeps killing its worker; retry if that fails."""
    try:
        return fail_task(
            task_id, f"The job was delivered more than {MAX_DELIVERIES} times without finishing"
        )
    except RETRYABLE_ERRORS as error:
        # The retry is a new message, so it would start a fresh delivery count: mark it
        # so it only records the failure.
        raise job.retry(
            exc=error,
            countdown=BUSY_COUNTDOWN_SECONDS,
            kwargs={"busy_retries": busy_retries, "poisoned": True},
        ) from error


def _attempt(
    job: Job,
    task_id: uuid.UUID,
    busy_retries: int,
    poisoned: bool,
    segment: Callable[[bool], str],
) -> str:
    """Run `segment(final_attempt)`, retrying busy waits and retryable errors."""
    if poisoned or _deliveries(job) > MAX_DELIVERIES:
        logger.error("job %s for task %s keeps being redelivered", job.request.id, task_id)
        return _fail_poisoned(job, task_id, busy_retries)
    failures = job.request.retries - busy_retries
    try:
        return segment(failures >= MAX_RETRIES)
    except TaskBusy as error:
        if busy_retries >= MAX_BUSY_RETRIES:
            logger.error("task %s stayed locked by another job; giving up", task_id)
            raise
        countdown = BUSY_COUNTDOWN_SECONDS + random.uniform(0, BUSY_JITTER_SECONDS)
        raise job.retry(
            exc=error, countdown=countdown, kwargs={"busy_retries": busy_retries + 1}
        ) from error
    except RETRYABLE_ERRORS as error:
        if failures >= MAX_RETRIES:
            raise  # run_segment has marked the task failed
        countdown = provider_retry_after(error)
        if countdown is None:
            countdown = get_exponential_backoff_interval(
                factor=RETRY_BACKOFF_FACTOR_SECONDS,
                retries=failures,
                maximum=RETRY_BACKOFF_MAX_SECONDS,
                full_jitter=True,
            )
        raise job.retry(
            exc=error, countdown=countdown, kwargs={"busy_retries": busy_retries}
        ) from error


@celery_app.task(name="agentflow.run_task", **JOB_OPTIONS)
def run_task(self: Job, task_id: str, busy_retries: int = 0, poisoned: bool = False) -> str:
    task_uuid = uuid.UUID(task_id)

    def segment(final_attempt: bool) -> str:
        return run_segment(task_uuid, final_attempt=final_attempt)

    return _attempt(self, task_uuid, busy_retries, poisoned, segment)


@celery_app.task(name="agentflow.resume_task", **JOB_OPTIONS)
def resume_task(
    self: Job, task_id: str, approval_id: str, busy_retries: int = 0, poisoned: bool = False
) -> str:
    task_uuid = uuid.UUID(task_id)

    def segment(final_attempt: bool) -> str:
        decision = resume_decision(task_uuid, approval_id)
        if decision is None:
            logger.warning("no decided approval %s for task %s; not resuming", approval_id, task_id)
            return current_status(task_uuid)
        return run_segment(task_uuid, resume=decision, final_attempt=final_attempt)

    return _attempt(self, task_uuid, busy_retries, poisoned, segment)


def _send_account_mail(job: Job, *, to: str, subject: str, body: str) -> None:
    """Send one account email, retrying `job` on a temporary failure.

    Nothing here may log the body: it can hold a reset link.
    """
    message_id = f"<{job.request.id}.{job.request.retries}@agentflow>"
    try:
        send_email(to=to, subject=subject, body=body, message_id=message_id)
    except MailRejected:
        logger.warning("the mail server refused an account email (%s)", job.name, exc_info=True)


def _retry_account_mail(job: Job, error: BaseException) -> Exception:
    """The Retry to raise; raises `error` itself once the retries are used up."""
    countdown = get_exponential_backoff_interval(
        factor=RETRY_BACKOFF_FACTOR_SECONDS,
        retries=job.request.retries,
        maximum=RETRY_BACKOFF_MAX_SECONDS,
        full_jitter=True,
    )
    return job.retry(exc=error, countdown=countdown)


ACCOUNT_MAIL_OPTIONS = {"bind": True, "max_retries": MAX_RETRIES, "ignore_result": True}


@celery_app.task(name="agentflow.send_password_reset", **ACCOUNT_MAIL_OPTIONS)
def send_password_reset(self: Job, email: str) -> None:
    """Email a reset link if the address has an account.

    The account is looked up and the token created here, so the request does the same
    work for every address and the token never enters the queue. A retry makes a new
    token, which replaces the one that was not delivered.
    """
    try:
        with sync_session() as session:
            token = create_reset_token(session, email)
            session.commit()
        if token is not None:
            _send_account_mail(self, to=email, subject=RESET_SUBJECT, body=reset_body(token))
    except RETRYABLE_ERRORS as error:
        raise _retry_account_mail(self, error) from error


@celery_app.task(name="agentflow.send_password_changed", **ACCOUNT_MAIL_OPTIONS)
def send_password_changed(self: Job, user_id: str) -> None:
    """Tell the account's owner that its password changed."""
    try:
        with sync_session() as session:
            email = session.scalar(select(User.email).where(User.id == uuid.UUID(user_id)))
            session.commit()
        if email is not None:
            _send_account_mail(self, to=email, subject=CHANGED_SUBJECT, body=CHANGED_BODY)
    except RETRYABLE_ERRORS as error:
        raise _retry_account_mail(self, error) from error


def _stuck_tasks() -> list:
    """Unfinished tasks whose job looks lost, each with its newest approval if any."""
    newest = (
        select(Approval.id, Approval.status, Approval.decided_at)
        .where(Approval.task_id == Task.id)
        .order_by(Approval.created_at.desc(), Approval.id.desc())
        .limit(1)
        .lateral("newest")
    )
    now = func.now()
    query = (
        select(
            Task.id,
            Task.status,
            newest.c.id.label("approval_id"),
            newest.c.status.label("approval_status"),
        )
        .outerjoin(newest, true())
        .where(
            or_(
                and_(
                    Task.status == TaskStatus.QUEUED,
                    Task.updated_at < now - timedelta(seconds=QUEUED_GRACE_SECONDS),
                ),
                and_(
                    Task.status == TaskStatus.AWAITING_APPROVAL,
                    newest.c.status != ApprovalStatus.PENDING,
                    newest.c.decided_at < now - timedelta(seconds=DECIDED_GRACE_SECONDS),
                ),
                and_(
                    Task.status == TaskStatus.RUNNING,
                    Task.updated_at < now - timedelta(seconds=RUNNING_GRACE_SECONDS),
                ),
            )
        )
        # The longest stuck first, so a full batch never starves the oldest tasks.
        .order_by(Task.updated_at, Task.id)
        .limit(RECONCILE_BATCH_SIZE)
    )
    with sync_session() as session:
        rows = session.execute(query).all()
        session.commit()
    return rows


def _reconcile_count(task_id: uuid.UUID) -> int:
    """Count one more reconcile of the task; the count lasts a day.

    run_segment resets it whenever a segment starts, so it counts re-enqueues since the
    task last made progress.
    """
    key = reconcile_count_key(task_id)
    redis = get_sync_redis()
    with redis.pipeline(transaction=True) as pipeline:
        pipeline.incr(key)
        pipeline.expire(key, RECONCILE_COUNT_TTL_SECONDS, nx=True)
        count, _ = pipeline.execute()
    return int(count)


def reconcile_stuck_tasks() -> int:
    """Re-enqueue the job of every task whose job looks lost; return how many.

    Covers a crash between committing a task and enqueueing it (stuck `queued`), a
    decision whose resume was never enqueued (`awaiting_approval` with a decided
    newest approval), and a segment whose job vanished (`running` past the time
    limit). It takes no task lock: the jobs themselves are idempotent (task lock,
    stale-decision check, interrupt ids), and the delivery cap still bounds them. A
    task found stuck again after MAX_RECONCILES re-enqueues (within a day) with no
    segment started in between is failed.
    """
    enqueued = 0
    for row in _stuck_tasks():
        try:
            claimed = get_sync_redis().set(
                f"reconcile:{row.id}", 1, nx=True, ex=RECONCILE_CLAIM_TTL_SECONDS
            )
            reconciles = _reconcile_count(row.id) if claimed else 0
        except RedisError:
            logger.warning("reconciler cannot reach Redis; ending this sweep", exc_info=True)
            break
        if not claimed:
            continue
        if reconciles > MAX_RECONCILES:
            logger.error("task %s was reconciled %s times; failing it", row.id, MAX_RECONCILES)
            try:
                fail_task(row.id, TOO_MANY_RECONCILES_MESSAGE)
            except Exception:
                logger.exception("reconciler could not fail task %s", row.id)
            continue
        decided = row.approval_id is not None and row.approval_status != ApprovalStatus.PENDING
        try:
            if decided:
                resume_task.delay(str(row.id), str(row.approval_id))
            else:
                run_task.delay(str(row.id))
        except Exception:
            logger.exception("reconciler could not enqueue task %s", row.id)
            continue
        enqueued += 1
        logger.warning(
            "re-enqueued %s for task %s (status %s)",
            "resume_task" if decided else "run_task",
            row.id,
            row.status,
        )
    return enqueued


@celery_app.task(name="agentflow.reconcile_stuck_tasks", ignore_result=True)
def reconcile_task() -> int:
    return reconcile_stuck_tasks()


@setup_logging.connect
def _configure_logging(**_: object) -> None:
    # Connecting this signal stops Celery from installing its own handlers.
    configure_logging()


@worker_init.connect
def _prepare_database(**_: object) -> None:
    setup_checkpointer()


@worker_init.connect
def _warn_about_llm_settings(**_: object) -> None:
    settings = get_settings()
    if not llm_configured():
        logger.warning("%s Until then every task fails.", LLM_NOT_CONFIGURED_MESSAGE)
    elif settings.llm_provider == "auto" and settings.groq_api_key and settings.gemini_api_key:
        logger.warning(
            "Both LLM keys are set, so LLM_PROVIDER=auto uses Groq, whose free tier is too "
            "small for research tasks; see 'Choosing the LLM provider' in README.md"
        )


@worker_process_init.connect
def _reset_connections_after_fork(**_: object) -> None:
    """A forked child must not share the parent's sockets: drop them without closing."""
    if get_sync_engine.cache_info().currsize:
        get_sync_engine().dispose(close=False)
    if get_async_engine.cache_info().currsize:
        get_async_engine().sync_engine.dispose(close=False)
    get_sync_redis.cache_clear()
