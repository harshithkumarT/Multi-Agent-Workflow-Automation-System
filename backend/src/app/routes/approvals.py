"""The approval inbox and the decision that resumes a paused task."""

import logging
import uuid
from typing import Annotated

from fastapi import APIRouter, HTTPException, Query
from fastapi.concurrency import run_in_threadpool
from sqlalchemy import exists, func, select, tuple_, update
from sqlalchemy.orm import aliased

from app import worker
from app.deps import CurrentUser, DbSession
from app.events import emit_event_async
from app.models import Approval, ApprovalStatus, Task, TaskStatus
from app.pagination import (
    DEFAULT_PAGE_SIZE,
    MAX_CURSOR_LENGTH,
    MAX_PAGE_SIZE,
    decode_cursor,
    encode_cursor,
)
from app.schemas import ApprovalItem, ApprovalOut, ApprovalPage, DecisionRequest

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/approvals", tags=["approvals"])

EVENT_ANSWER_CHARS = 500
# The shape of a FastAPI validation error, like the other 422s of this endpoint.
CHANGES_ON_CLARIFICATION = {
    "type": "value_error",
    "loc": ["body", "decision"],
    "msg": "Changes cannot be requested on a question: answer it, continue or stop the task",
}


@router.get("", response_model=ApprovalPage)
async def list_approvals(
    user: CurrentUser,
    db: DbSession,
    status: ApprovalStatus | None = None,
    limit: Annotated[int, Query(ge=1, le=MAX_PAGE_SIZE)] = DEFAULT_PAGE_SIZE,
    cursor: Annotated[str | None, Query(max_length=MAX_CURSOR_LENGTH)] = None,
) -> ApprovalPage:
    """The caller's approvals, newest first, with the prompt and recipient of their task.

    Pass `next_cursor` back to get the next page.
    """
    query = (
        select(Approval, Task.prompt, Task.recipient_email)
        .join(Task, Task.id == Approval.task_id)
        .where(Task.user_id == user.id)
    )
    if status is not None:
        query = query.where(Approval.status == status)
    if cursor is not None:
        created_at, approval_id = decode_cursor(cursor)
        query = query.where(
            tuple_(Approval.created_at, Approval.id) < tuple_(created_at, approval_id)
        )
    rows = (
        await db.execute(
            query.order_by(Approval.created_at.desc(), Approval.id.desc()).limit(limit + 1)
        )
    ).all()
    await db.commit()
    page, more = rows[:limit], len(rows) > limit
    last = page[-1][0] if page else None
    return ApprovalPage(
        items=[
            ApprovalItem(
                **ApprovalOut.model_validate(approval).model_dump(),
                task_prompt=prompt,
                recipient_email=recipient_email,
            )
            for approval, prompt, recipient_email in page
        ],
        next_cursor=encode_cursor(last.created_at, last.id) if more and last else None,
    )


@router.post("/{approval_id}/decision", response_model=ApprovalOut)
async def decide(
    approval_id: uuid.UUID, body: DecisionRequest, user: CurrentUser, db: DbSession
) -> Approval:
    """Record the first decision on a pending approval, then enqueue the task's resume.

    One statement decides: it locks the caller's task, which must still be awaiting
    approval, and updates the approval only while it is pending. Concurrent
    decisions and a concurrent cancel queue on the task's row lock, so exactly one
    of them wins and the others find nothing left to change. The row lock is FOR NO
    KEY UPDATE, so a worker's event insert (KEY SHARE through its foreign key) is not
    blocked while this transaction waits for the event lock: no deadlock.

    Changes can only be requested on a draft: on a pending clarification that is 422.
    For a clarification, the feedback of an approval is the user's answer.
    """
    decidable = [Approval.id == approval_id, Approval.status == ApprovalStatus.PENDING]
    if body.decision == "changes_requested":
        decidable.append(Approval.kind != "clarification")
    owned_task = (
        select(Task.id)
        .join(Approval, Approval.task_id == Task.id)
        .where(
            Approval.id == approval_id,
            Task.user_id == user.id,
            Task.status == TaskStatus.AWAITING_APPROVAL,
        )
        .with_for_update(of=Task, key_share=True)
        .cte("owned_task")
    )
    approval = await db.scalar(
        update(Approval)
        .where(*decidable, Approval.task_id == owned_task.c.id)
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
        found = (
            await db.execute(
                select(Approval.kind, Approval.status, Task.status.label("task_status"))
                .join(Task, Task.id == Approval.task_id)
                .where(Approval.id == approval_id, Task.user_id == user.id)
            )
        ).first()
        await db.rollback()
        if found is None:
            raise HTTPException(status_code=404, detail="Approval not found")
        if (
            body.decision == "changes_requested"
            and found.kind == "clarification"
            and found.status == ApprovalStatus.PENDING
            and found.task_status == TaskStatus.AWAITING_APPROVAL
        ):
            raise HTTPException(status_code=422, detail=[CHANGES_ON_CLARIFICATION])
        raise HTTPException(status_code=409, detail="This approval has already been decided")

    payload = {
        "approval_id": str(approval.id),
        "decision": body.decision,
        "kind": approval.kind,
    }
    if approval.kind == "clarification" and body.decision == "approved" and body.feedback:
        payload["answer"] = body.feedback[:EVENT_ANSWER_CHARS]
    # Commits the decision too.
    await emit_event_async(db, approval.task_id, "approval.decided", None, payload)
    await _enqueue_resume(approval, db)
    return approval


async def _enqueue_resume(approval: Approval, db: DbSession) -> None:
    """Enqueue the resume; if that fails, reopen the approval so the decision can be retried.

    Reopening emits `approval.reopened`, which cancels the `approval.decided` already in
    the log; a retried decision then emits its own `approval.decided`. The approval is
    reopened only while nothing can have acted on it: its task still awaits approval
    (no segment has started) and has no newer pending approval. Otherwise the decision
    stands and the reconciler enqueues the resume.
    """
    try:
        await run_in_threadpool(worker.resume_task.delay, str(approval.task_id), str(approval.id))
    except Exception:
        logger.exception("could not enqueue the resume of task %s", approval.task_id)
    else:
        return

    waiting_task = (
        select(Task.id)
        .where(Task.id == approval.task_id, Task.status == TaskStatus.AWAITING_APPROVAL)
        .with_for_update(key_share=True)
        .cte("waiting_task")
    )
    newer = aliased(Approval)
    reopened = await db.scalar(
        update(Approval)
        .where(
            Approval.id == approval.id,
            Approval.status == approval.status,
            Approval.task_id == waiting_task.c.id,
            ~exists().where(
                newer.task_id == Approval.task_id, newer.status == ApprovalStatus.PENDING
            ),
        )
        .values(status=ApprovalStatus.PENDING, feedback=None, decided_by=None, decided_at=None)
        .returning(Approval.id)
        .execution_options(synchronize_session=False)
    )
    if reopened is None:
        await db.commit()
        logger.warning("left the decision on task %s for the reconciler", approval.task_id)
        return
    await emit_event_async(  # commits the reopening too
        db, approval.task_id, "approval.reopened", None, {"approval_id": str(approval.id)}
    )
    raise HTTPException(status_code=503, detail="The decision could not be processed. Try again.")
