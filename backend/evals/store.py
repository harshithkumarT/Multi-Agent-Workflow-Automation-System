"""The database rows evaluation needs: LLM usage and events hang off a task.

Eval tasks are created `cancelled`. That status is terminal, so neither a worker
nor the reconciler will ever run one for real.
"""

import uuid

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from app.db import sync_session
from app.models import Task, TaskStatus, User

# A reserved domain: registration rejects it, so no one can sign in as this user.
EVAL_USER_EMAIL = "eval@agentflow.local"
EVAL_RECIPIENT = "nobody@example.invalid"


def eval_user_id() -> uuid.UUID:
    """The dedicated eval user, created on first use."""
    with sync_session() as session:
        session.execute(
            insert(User)
            .values(email=EVAL_USER_EMAIL, password_hash="!")  # matches no password
            .on_conflict_do_nothing(index_elements=[User.email])
        )
        user_id = session.scalars(select(User.id).where(User.email == EVAL_USER_EMAIL)).one()
        session.commit()
    return user_id


def create_eval_task(prompt: str, user_id: uuid.UUID | None = None) -> uuid.UUID:
    task = Task(
        user_id=user_id or eval_user_id(),
        prompt=prompt,
        recipient_email=EVAL_RECIPIENT,
        status=TaskStatus.CANCELLED,
    )
    with sync_session() as session:
        session.add(task)
        session.commit()
    return task.id
