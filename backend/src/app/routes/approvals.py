"""The approval inbox and the decision that resumes a paused task."""

import logging
import uuid
from typing import Annotated

from fastapi import APIRouter, HTTPException, Query
from fastapi.concurrency import run_in_threadpool
from sqlalchemy import func, select, update

from app import worker
from app.deps import CurrentUser, DbSession
from app.events import emit_event_async
from app.models import Approval, ApprovalStatus, Task, TaskStatus
from app.schemas import ApprovalItem, ApprovalOut, DecisionRequest

DEFAULT_PAGE_SIZE = 50
MAX_PAGE_SIZE = 100

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/approvals", tags=["approvals"])


@router.get("", response_model=list[ApprovalItem])
async def list_approvals(
    user: CurrentUser,
    db: DbSession,
    status: ApprovalStatus | None = None,
    limit: Annotated[int, Query(ge=1, le=MAX_PAGE_SIZE)] = DEFAULT_PAGE_SIZE,
) -> list[ApprovalItem]:
    """The caller's approvals, newest first, with the prompt and recipient of their task."""
    query = (
        select(Approval, Task.prompt, Task.recipient_email)
        .join(Task, Task.id == Approval.task_id)
        .where(Task.user_id == user.id)
    )
    if status is not None:
        query = query.where(Approval.status == status)
    rows = (
        await db.execute(
            query.order_by(Approval.created_at.desc(), Approval.id.desc()).limit(limit)
        )
    ).all()
    await db.commit()
    return [
        ApprovalItem(
            **ApprovalOut.model_validate(approval).model_dump(),
            task_prompt=prompt,
            recipient_email=recipient_email,
        )
        for approval, prompt, recipient_email in rows
    ]


@router.post("/{approval_id}/decision", response_model=ApprovalOut)
async def decide(
    approval_id: uuid.UUID, body: DecisionRequest, user: CurrentUser, db: DbSession
) -> Approval:
    """Record the first decision on a pending approval, then enqueue the task's resume.

    One statement decides: it locks the caller's task, which must still be awaiting
    approval, and updates the approval only while it is pending. Concurrent
    decisions and a concurrent cancel queue on the task's row lock, so exactly one
    of them wins and the others find nothing left to change.
    """
    owned_task = (
        select(Task.id)
        .join(Approval, Approval.task_id == Task.id)
        .where(
            Approval.id == approval_id,
            Task.user_id == user.id,
            Task.status == TaskStatus.AWAITING_APPROVAL,
        )
        .with_for_update(of=Task)
        .cte("owned_task")
    )
    approval = await db.scalar(
        update(Approval)
        .where(
            Approval.id == approval_id,
            Approval.status == ApprovalStatus.PENDING,
            Approval.task_id == owned_task.c.id,
        )
        .values(
            status=ApprovalStatus(body.decision),
            feedback=body.feedback,
            decided_by=user.id,
            decided_at=func.now(),
        )
        .returning(Approval)
        .execution_options(synchronize_session=False)
    )
    if approval is None:
        visible = await db.scalar(
            select(Approval.id)
            .join(Task, Task.id == Approval.task_id)
            .where(Approval.id == approval_id, Task.user_id == user.id)
        )
        await db.rollback()
        if visible is None:
            raise HTTPException(status_code=404, detail="Approval not found")
        raise HTTPException(status_code=409, detail="This approval has already been decided")

    await emit_event_async(  # commits the decision too
        db,
        approval.task_id,
        "approval.decided",
        None,
        {"approval_id": str(approval.id), "decision": body.decision},
    )
    await _enqueue_resume(approval, db)
    return approval


async def _enqueue_resume(approval: Approval, db: DbSession) -> None:
    """Enqueue the resume; if that fails, reopen the approval so the decision can be retried."""
    try:
        await run_in_threadpool(worker.resume_task.delay, str(approval.task_id), str(approval.id))
    except Exception:
        logger.exception("could not enqueue the resume of task %s", approval.task_id)
        await db.execute(
            update(Approval)
            .where(Approval.id == approval.id, Approval.status == approval.status)
            .values(status=ApprovalStatus.PENDING, feedback=None, decided_by=None, decided_at=None)
            .execution_options(synchronize_session=False)
        )
        await db.commit()
        raise HTTPException(
            status_code=503, detail="The decision could not be processed. Try again."
        ) from None
