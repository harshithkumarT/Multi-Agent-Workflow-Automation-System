"""Create, list, read and cancel tasks."""

import hashlib
import json
import logging
import uuid
from typing import Annotated

from fastapi import APIRouter, Header, HTTPException, Query
from fastapi.concurrency import run_in_threadpool
from sqlalchemy import exists, func, select, tuple_, update

from app import worker
from app.deps import CurrentUser, DbSession, OwnedTask
from app.events import emit_event_async
from app.llm import LLM_NOT_CONFIGURED_MESSAGE, llm_configured
from app.models import (
    Approval,
    ApprovalStatus,
    SideEffect,
    SideEffectStatus,
    Task,
    TaskStatus,
    User,
)
from app.pagination import (
    DEFAULT_PAGE_SIZE,
    MAX_CURSOR_LENGTH,
    MAX_PAGE_SIZE,
    decode_cursor,
    encode_cursor,
)
from app.ratelimit import limit
from app.redis_client import redis_or_503
from app.schemas import ApprovalOut, TaskCreate, TaskDetail, TaskOut, TaskPage
from app.workflow.nodes import MAX_CHANGE_REQUESTS

CREATE_MAX_PER_WINDOW = 10
CREATE_WINDOW_SECONDS = 60
# A claim lives briefly until its task is committed, so a request that dies in
# between frees the key soon; then it is kept for the replay window.
IDEMPOTENCY_CLAIM_TTL_SECONDS = 60
IDEMPOTENCY_TTL_SECONDS = 24 * 60 * 60
MAX_IDEMPOTENCY_KEY_LENGTH = 255
CANCELLABLE = (TaskStatus.QUEUED, TaskStatus.RUNNING, TaskStatus.AWAITING_APPROVAL)
EMAIL_ALREADY_SENT = "The email has already been sent; this task can no longer be cancelled."

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/tasks", tags=["tasks"])


def _idempotency_name(user_id: uuid.UUID, key: str) -> str:
    return f"idempotency:create-task:{user_id}:{key}"


def _request_hash(body: TaskCreate) -> str:
    canonical = json.dumps(
        {"prompt": body.prompt, "recipient_email": body.recipient_email},
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode()).hexdigest()


async def _claim(name: str, value: str) -> str | None:
    """Claim the key with `value`. Returns None if claimed, else the value it holds."""
    async with redis_or_503() as redis:
        if await redis.set(name, value, nx=True, ex=IDEMPOTENCY_CLAIM_TTL_SECONDS):
            return None
        held = await redis.get(name)
    return held.decode() if held is not None else ""


async def _keep(name: str) -> None:
    """Keep a claim for the replay window, now that its task is committed."""
    try:
        async with redis_or_503() as redis:
            await redis.expire(name, IDEMPOTENCY_TTL_SECONDS)
    except HTTPException:
        logger.warning("could not extend an idempotency key; replays end when it expires")


async def _release(name: str) -> None:
    try:
        async with redis_or_503() as redis:
            await redis.delete(name)
    except HTTPException:
        logger.warning("could not release idempotency key; it expires on its own")


async def _replay(held: str, request_hash: str, user: User, db: DbSession) -> Task:
    """The task an earlier request with the same key and body created."""
    held_id, _, held_hash = held.partition(":")
    if held_hash and held_hash != request_hash:
        raise HTTPException(
            status_code=422, detail="Idempotency-Key reused with a different request"
        )
    try:
        task_id = uuid.UUID(held_id)
    except ValueError:
        task_id = None
    task = None
    if task_id is not None:
        task = await db.scalar(select(Task).where(Task.id == task_id, Task.user_id == user.id))
        await db.commit()
    if task is None:
        # The first request is still running, or failed and is releasing its claim.
        raise HTTPException(
            status_code=409, detail="A request with this Idempotency-Key is in progress"
        )
    return task


async def _enqueue_run(task: Task, db: DbSession) -> None:
    try:
        await run_in_threadpool(worker.run_task.delay, str(task.id))
    except Exception:
        logger.exception("could not enqueue task %s", task.id)
        message = "The task could not be queued. Try again."
        failed = await db.scalar(
            update(Task)
            .where(Task.id == task.id, Task.status == TaskStatus.QUEUED)
            .values(status=TaskStatus.FAILED, error=message)
            .returning(Task.id)
        )
        # A concurrent cancel already ended the task; its event is the final one.
        if failed is not None:
            await emit_event_async(db, task.id, "task.failed", None, {"error": message})
        else:
            await db.commit()
        raise HTTPException(status_code=503, detail=message) from None


@router.post("", status_code=202, response_model=TaskOut)
async def create_task(
    body: TaskCreate,
    user: CurrentUser,
    db: DbSession,
    idempotency_key: Annotated[
        str | None,
        Header(alias="Idempotency-Key", min_length=1, max_length=MAX_IDEMPOTENCY_KEY_LENGTH),
    ] = None,
) -> Task:
    """Queue a task. A repeat with the same Idempotency-Key within 24 h returns the first."""
    if not llm_configured():
        # Queued, it could only fail; refused here, nothing is created or claimed.
        raise HTTPException(status_code=503, detail=LLM_NOT_CONFIGURED_MESSAGE)
    task_id = uuid.uuid4()
    claim = None
    if idempotency_key is not None:
        claim = _idempotency_name(user.id, idempotency_key)
        request_hash = _request_hash(body)
        held = await _claim(claim, f"{task_id}:{request_hash}")
        if held is not None:
            return await _replay(held, request_hash, user, db)

    try:
        await limit(f"create-task:{user.id}", CREATE_MAX_PER_WINDOW, CREATE_WINDOW_SECONDS)
        task = Task(
            id=task_id, user_id=user.id, prompt=body.prompt, recipient_email=body.recipient_email
        )
        db.add(task)
        await db.flush()
        await emit_event_async(db, task.id, "task.created")  # commits the task too
        if claim is not None:
            await _keep(claim)
        await _enqueue_run(task, db)
    except BaseException:
        if claim is not None:
            await _release(claim)
        raise
    return task


@router.get("", response_model=TaskPage)
async def list_tasks(
    user: CurrentUser,
    db: DbSession,
    limit: Annotated[int, Query(ge=1, le=MAX_PAGE_SIZE)] = DEFAULT_PAGE_SIZE,
    cursor: Annotated[str | None, Query(max_length=MAX_CURSOR_LENGTH)] = None,
) -> TaskPage:
    """The caller's tasks, newest first. Pass `next_cursor` back to get the next page."""
    query = select(Task).where(Task.user_id == user.id)
    if cursor is not None:
        created_at, task_id = decode_cursor(cursor)
        query = query.where(tuple_(Task.created_at, Task.id) < tuple_(created_at, task_id))
    tasks = list(
        await db.scalars(query.order_by(Task.created_at.desc(), Task.id.desc()).limit(limit + 1))
    )
    await db.commit()
    page, more = tasks[:limit], len(tasks) > limit
    return TaskPage(
        items=[TaskOut.model_validate(task) for task in page],
        next_cursor=encode_cursor(page[-1].created_at, page[-1].id) if more else None,
    )


@router.get("/{task_id}", response_model=TaskDetail)
async def get_task(task: OwnedTask, db: DbSession) -> TaskDetail:
    approval = await db.scalar(
        select(Approval).where(
            Approval.task_id == task.id, Approval.status == ApprovalStatus.PENDING
        )
    )
    # Each changes_requested approval is one change request the graph has taken (or is
    # about to take) in its change_request_count; a reopened decision is pending again.
    change_requests = await db.scalar(
        select(func.count())
        .select_from(Approval)
        .where(Approval.task_id == task.id, Approval.status == ApprovalStatus.CHANGES_REQUESTED)
    )
    await db.commit()
    fields = {name: getattr(task, name) for name in TaskOut.model_fields}
    return TaskDetail(
        **fields,
        result=task.result,
        error=task.error,
        revision_count=task.revision_count,
        total_input_tokens=task.total_input_tokens,
        total_output_tokens=task.total_output_tokens,
        cost_usd=task.cost_usd,
        change_request_count=change_requests or 0,
        max_change_requests=MAX_CHANGE_REQUESTS,
        pending_approval=ApprovalOut.model_validate(approval) if approval else None,
    )


@router.post("/{task_id}/cancel", response_model=TaskOut)
async def cancel_task(task_id: uuid.UUID, user: CurrentUser, db: DbSession) -> Task:
    """Cancel an unfinished task; a pending approval is rejected with it.

    The task's row is locked first, so this waits for a sender that holds it. Once the
    email has been sent (a `done` side effect), cancelling would only hide a delivered
    email, so it is refused with 409 and nothing changes.
    """
    # Ownership is part of the locked SELECT (not get_owned_task), so the check and the
    # status change happen under one row lock, ordered against decisions, the worker's
    # status writes and the sender. FOR NO KEY UPDATE, not FOR UPDATE: an event insert
    # (another session, holding the task's event lock) takes KEY SHARE on this row
    # through its foreign key, and FOR UPDATE would block it while this transaction
    # waits for that event lock in emit_event_async: a deadlock.
    task = await db.scalar(
        select(Task)
        .where(Task.id == task_id, Task.user_id == user.id)
        .with_for_update(key_share=True)
        .execution_options(populate_existing=True)
    )
    if task is None:
        await db.rollback()
        raise HTTPException(status_code=404, detail="Task not found")
    if task.status not in CANCELLABLE:
        await db.rollback()
        raise HTTPException(status_code=409, detail="The task has already finished")
    email_sent = await db.scalar(
        select(
            exists().where(
                SideEffect.task_id == task_id, SideEffect.status == SideEffectStatus.DONE
            )
        )
    )
    if email_sent:
        await db.rollback()
        raise HTTPException(status_code=409, detail=EMAIL_ALREADY_SENT)
    task.status = TaskStatus.CANCELLED
    await db.flush()
    await db.execute(
        update(Approval)
        .where(Approval.task_id == task_id, Approval.status == ApprovalStatus.PENDING)
        .values(status=ApprovalStatus.REJECTED, decided_by=user.id, decided_at=func.now())
    )
    await emit_event_async(db, task_id, "task.cancelled")  # commits all of the above
    return task
