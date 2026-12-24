"""The Celery app and its jobs. Each job runs one segment of a task's workflow.

Start a worker with: `celery -A app.worker worker --loglevel=INFO`.

A job's message is acknowledged only after the job returns, so a killed worker's
job is delivered again; run_segment then continues from the task's checkpoint.
"""

import logging
import uuid

from celery import Celery, Task
from celery.signals import setup_logging, worker_init, worker_process_init

from app.config import get_settings
from app.db import get_sync_engine
from app.logging import configure_logging
from app.redis_client import get_sync_redis
from app.workflow.runner import (
    RETRYABLE_ERRORS,
    current_status,
    resume_decision,
    run_segment,
    setup_checkpointer,
)

MAX_RETRIES = 3
RETRY_BACKOFF_MAX_SECONDS = 300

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

RETRY_OPTIONS = {
    "bind": True,
    "autoretry_for": RETRYABLE_ERRORS,
    "max_retries": MAX_RETRIES,
    "retry_backoff": True,
    "retry_backoff_max": RETRY_BACKOFF_MAX_SECONDS,
    "retry_jitter": True,
}


def is_final_attempt(job: Task) -> bool:
    return job.request.retries >= job.max_retries


@celery_app.task(name="agentflow.run_task", **RETRY_OPTIONS)
def run_task(self: Task, task_id: str) -> str:
    return run_segment(uuid.UUID(task_id), final_attempt=is_final_attempt(self))


@celery_app.task(name="agentflow.resume_task", **RETRY_OPTIONS)
def resume_task(self: Task, task_id: str, approval_id: str) -> str:
    task_uuid = uuid.UUID(task_id)
    decision = resume_decision(task_uuid, approval_id)
    if decision is None:
        logger.warning("no decided approval %s for task %s; not resuming", approval_id, task_id)
        return current_status(task_uuid)
    return run_segment(task_uuid, resume=decision, final_attempt=is_final_attempt(self))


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
    get_sync_redis.cache_clear()
