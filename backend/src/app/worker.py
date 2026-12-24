"""The Celery app and its jobs. Each job runs one segment of a task's workflow.

Start a worker with: `celery -A app.worker worker --loglevel=INFO`.

A job's message is acknowledged only after the job returns, so a killed worker's
job is delivered again; run_segment then continues from the task's checkpoint.
"""

import logging
import random
import uuid
from collections.abc import Callable

from celery import Celery, Task
from celery.signals import setup_logging, worker_init, worker_process_init
from celery.utils.time import get_exponential_backoff_interval
from redis.exceptions import RedisError

from app.config import get_settings
from app.db import get_async_engine, get_sync_engine
from app.logging import configure_logging
from app.redis_client import get_sync_redis
from app.workflow.runner import (
    RETRYABLE_ERRORS,
    TaskBusy,
    current_status,
    fail_task,
    resume_decision,
    run_segment,
    setup_checkpointer,
)

# Failures (retryable errors) and busy waits have separate budgets, so waiting for
# another job's lock never brings a job closer to failing its task.
MAX_RETRIES = 3
RETRY_BACKOFF_FACTOR_SECONDS = 10
RETRY_BACKOFF_MAX_SECONDS = 300
# Enough to outlast the longest segment another job can be running (task_time_limit).
MAX_BUSY_RETRIES = 300
BUSY_COUNTDOWN_SECONDS = 2
BUSY_JITTER_SECONDS = 3
# A message delivered this often without being acknowledged keeps killing its worker.
MAX_DELIVERIES = 5
DELIVERY_COUNT_TTL_SECONDS = 24 * 60 * 60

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
)

# Retries are decided in _attempt, which counts both budgets itself.
JOB_OPTIONS = {"bind": True, "max_retries": None}


def _deliveries(job: Task) -> int:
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


def _fail_poisoned(job: Task, task_id: uuid.UUID, busy_retries: int) -> str:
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
    job: Task,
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
def run_task(self: Task, task_id: str, busy_retries: int = 0, poisoned: bool = False) -> str:
    task_uuid = uuid.UUID(task_id)

    def segment(final_attempt: bool) -> str:
        return run_segment(task_uuid, final_attempt=final_attempt)

    return _attempt(self, task_uuid, busy_retries, poisoned, segment)


@celery_app.task(name="agentflow.resume_task", **JOB_OPTIONS)
def resume_task(
    self: Task, task_id: str, approval_id: str, busy_retries: int = 0, poisoned: bool = False
) -> str:
    task_uuid = uuid.UUID(task_id)

    def segment(final_attempt: bool) -> str:
        decision = resume_decision(task_uuid, approval_id)
        if decision is None:
            logger.warning("no decided approval %s for task %s; not resuming", approval_id, task_id)
            return current_status(task_uuid)
        return run_segment(task_uuid, resume=decision, final_attempt=final_attempt)

    return _attempt(self, task_uuid, busy_retries, poisoned, segment)


@setup_logging.connect
def _configure_logging(**_: object) -> None:
    # Connecting this signal stops Celery from installing its own handlers.
    configure_logging()


@worker_init.connect
def _prepare_database(**_: object) -> None:
    setup_checkpointer()


@worker_process_init.connect
def _reset_connections_after_fork(**_: object) -> None:
    """A forked child must not share the parent's sockets: drop them without closing."""
    if get_sync_engine.cache_info().currsize:
        get_sync_engine().dispose(close=False)
    if get_async_engine.cache_info().currsize:
        get_async_engine().sync_engine.dispose(close=False)
    get_sync_redis.cache_clear()
