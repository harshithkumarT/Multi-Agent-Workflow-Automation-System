"""The sender node: the workflow's only side effect, run at most once per approval.

Each side effect has a row in `side_effects` with a unique idempotency key. The row
is locked while the action runs, so a concurrent caller with the same key waits and
then finds it `done`. A failed action is recorded as `failed` and runs again on the
next call. The mailer treats anything after the server accepted the message (such
as a failed QUIT) as success, so it is never retried.

Two windows remain in which a retry can deliver a second copy:
- the process dies after the SMTP server accepted the message but before `done`
  is committed;
- the connection times out while waiting for the server's reply to the end of
  DATA, so the server may have accepted a message the mailer reports as failed.
Every copy carries the same Message-ID, so a receiver can drop the duplicate.
"""

import logging
import uuid
from collections.abc import Callable

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.db import sync_session
from app.events import emit_event
from app.mailer import send_email
from app.models import Approval, ApprovalStatus, SideEffect, SideEffectStatus, Task, TaskStatus
from app.workflow.state import WorkflowState
from app.workflow.trace import measured, run_metrics

logger = logging.getLogger(__name__)


class ApprovalMissing(Exception):
    """The decision does not match an approved send approval of this task."""


class TaskCancelled(Exception):
    """The task was cancelled, so its side effect must not run."""


def run_side_effect(
    session: Session,
    *,
    task_id: uuid.UUID,
    key: str,
    kind: str,
    action: Callable[[], dict],
) -> dict:
    """Run `action` once for `key` and return its result; later calls return the stored one.

    Commits `session`, including anything the caller left pending in it, before
    running the action and again after recording its outcome.

    Raises TaskCancelled, without running the action, if the task is cancelled. The
    task's row stays locked until the outcome is recorded, so a cancel either lands
    first (and nothing runs) or waits for the action to finish.
    """
    session.execute(
        insert(SideEffect)
        .values(task_id=task_id, idempotency_key=key, kind=kind)
        .on_conflict_do_nothing(index_elements=["idempotency_key"])
    )
    session.commit()

    row = session.scalars(
        select(SideEffect)
        .where(SideEffect.idempotency_key == key)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).one()
    if row.status == SideEffectStatus.DONE:
        session.commit()  # release the lock
        return row.result or {}

    # FOR NO KEY UPDATE: conflicts with cancel's FOR UPDATE (so a cancel waits for the
    # outcome) but not with inserts of rows that reference the task (events).
    task_status = session.scalar(
        select(Task.status).where(Task.id == task_id).with_for_update(key_share=True)
    )
    if task_status == TaskStatus.CANCELLED:
        session.commit()  # release the locks; the row stays pending and never runs
        raise TaskCancelled(f"task {task_id} was cancelled; {kind} not run")

    try:
        result = action()
    except BaseException as error:
        try:
            row.status = SideEffectStatus.FAILED
            row.result = {"error": f"{type(error).__name__}: {error}"}
            row.completed_at = None
            session.commit()
        except Exception:
            # Never mask the action's error; rolling back releases the lock.
            logger.exception("could not record failed side effect %s", key)
            session.rollback()
        raise

    row.status = SideEffectStatus.DONE
    row.result = result
    row.completed_at = func.now()
    session.commit()
    emit_event(session, task_id, "side_effect.done", "sender", {"kind": kind, "key": key})
    return result


def approved_approval(session: Session, task_id: uuid.UUID, approval_id: str) -> Approval:
    try:
        approval_uuid = uuid.UUID(approval_id)
    except (TypeError, ValueError):
        raise ApprovalMissing(f"approval id {approval_id!r} is not valid") from None
    approval = session.scalar(
        select(Approval).where(
            Approval.id == approval_uuid,
            Approval.task_id == task_id,
            # An approved answer to a question is not permission to send.
            Approval.kind == "send_email",
            Approval.status == ApprovalStatus.APPROVED,
        )
    )
    if approval is None:
        raise ApprovalMissing(f"no approved send approval {approval_id} for task {task_id}")
    return approval


@measured
def sender(state: WorkflowState) -> dict:
    decision = state.get("decision") or {}
    if decision.get("status") != "approved":
        # Not `assert`: this check must survive python -O.
        raise AssertionError(f"sender reached with decision {decision.get('status')!r}")
    task_id = uuid.UUID(state["task_id"])

    with sync_session() as session:
        approval = approved_approval(session, task_id, decision.get("approval_id"))
        # Send exactly what the human saw, to the address the user gave; never model output.
        subject = approval.payload["email_subject"]
        body = approval.payload["email_body"]
        recipient = session.scalars(select(Task.recipient_email).where(Task.id == task_id)).one()
        session.commit()
        emit_event(session, task_id, "agent.started", "sender", {})

        key = f"{task_id}:send_email:{approval.id}"
        # The key, with ":" (not allowed in a Message-ID's left part) replaced by ".".
        message_id = f"<{task_id}.send_email.{approval.id}@agentflow>"

        def send() -> dict:
            send_email(to=recipient, subject=subject, body=body, message_id=message_id)
            return {"to": recipient, "message_id": message_id}

        try:
            result = run_side_effect(
                session, task_id=task_id, key=key, kind="send_email", action=send
            )
        except TaskCancelled:
            skipped = {"skipped": "cancelled", **run_metrics()}
            emit_event(session, task_id, "agent.completed", "sender", skipped)
            # finalize sees no send_result; the runner leaves the task cancelled.
            return {"send_result": None}
        completed = {"message_id": message_id, **run_metrics()}
        emit_event(session, task_id, "agent.completed", "sender", completed)
    # The address stays in side_effects; graph state (and its checkpoints) gets none.
    return {"send_result": {"message_id": result["message_id"]}}
