"""ORM models for every application table.

The schema is owned by the Alembic migrations in backend/alembic; a change here
needs a matching migration. LangGraph creates its checkpoint tables itself.
"""

import uuid
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any

from pgvector.sqlalchemy import Vector
from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Identity,
    Index,
    MetaData,
    Numeric,
    Text,
    TypeDecorator,
    Uuid,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

# The column width is part of the schema. Changing it needs a migration.
EMBEDDING_DIMENSIONS = 768

# Created and migrated by LangGraph's Postgres checkpointer, not by Alembic.
CHECKPOINTER_TABLES = frozenset(
    {"checkpoints", "checkpoint_blobs", "checkpoint_writes", "checkpoint_migrations"}
)


def owned_by_alembic(name: str | None, type_: str, parent_names: dict) -> bool:
    """Alembic `include_name` hook: leave the checkpointer's tables to the checkpointer."""
    table = name if type_ == "table" else parent_names.get("table_name")
    return table not in CHECKPOINTER_TABLES


class TaskStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    AWAITING_APPROVAL = "awaiting_approval"
    COMPLETED = "completed"
    REJECTED = "rejected"
    FAILED = "failed"
    CANCELLED = "cancelled"


class ApprovalStatus(StrEnum):
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"
    CHANGES_REQUESTED = "changes_requested"


class SideEffectStatus(StrEnum):
    PENDING = "pending"
    DONE = "done"
    FAILED = "failed"


class TextEnum(TypeDecorator):
    """A StrEnum stored as text. The CHECK constraint, not Python, rejects bad values."""

    impl = Text
    cache_ok = True

    def __init__(self, enum_class: type[StrEnum]) -> None:
        super().__init__()
        self.enum_class = enum_class

    def process_result_value(self, value: str | None, dialect) -> StrEnum | None:
        return None if value is None else self.enum_class(value)


def status_check(enum_class: type[StrEnum]) -> CheckConstraint:
    allowed = ", ".join(f"'{member.value}'" for member in enum_class)
    return CheckConstraint(f"status IN ({allowed})", name="status")


class Base(DeclarativeBase):
    metadata = MetaData(
        naming_convention={
            "pk": "pk_%(table_name)s",
            "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
            "uq": "uq_%(table_name)s_%(column_0_name)s",
            "ck": "ck_%(table_name)s_%(constraint_name)s",
            "ix": "ix_%(table_name)s_%(column_0_name)s",
        }
    )
    type_annotation_map = {
        str: Text,
        uuid.UUID: Uuid,
        datetime: DateTime(timezone=True),
        # None is stored as SQL NULL, not as the JSON value 'null'.
        dict[str, Any]: JSONB(none_as_null=True),
        # Wide enough to keep the cost of a single token exact.
        Decimal: Numeric(18, 10),
    }
    # Read server-generated values back with RETURNING on INSERT and UPDATE, so
    # async sessions never have to lazy-load them.
    __mapper_args__ = {"eager_defaults": True}


def uuid_primary_key() -> Mapped[uuid.UUID]:
    return mapped_column(
        primary_key=True, default=uuid.uuid4, server_default=func.gen_random_uuid()
    )


def created_timestamp() -> Mapped[datetime]:
    return mapped_column(server_default=func.now())


def task_reference() -> Mapped[uuid.UUID]:
    return mapped_column(ForeignKey("tasks.id", ondelete="CASCADE"))


def user_reference() -> Mapped[uuid.UUID]:
    return mapped_column(ForeignKey("users.id", ondelete="CASCADE"))


def zero_counter() -> Mapped[int]:
    return mapped_column(default=0, server_default=text("0"))


class User(Base):
    __tablename__ = "users"

    id: Mapped[uuid.UUID] = uuid_primary_key()
    email: Mapped[str] = mapped_column(unique=True)
    password_hash: Mapped[str]
    # Sessions issued before this are refused. None: never changed since registering.
    password_changed_at: Mapped[datetime | None]
    created_at: Mapped[datetime] = created_timestamp()


class PasswordResetToken(Base):
    __tablename__ = "password_reset_tokens"

    id: Mapped[uuid.UUID] = uuid_primary_key()
    user_id: Mapped[uuid.UUID] = user_reference()
    token_hash: Mapped[str] = mapped_column(unique=True)  # never the token itself
    expires_at: Mapped[datetime]
    used_at: Mapped[datetime | None]
    created_at: Mapped[datetime] = created_timestamp()

    __table_args__ = (Index("ix_password_reset_tokens_user_id", "user_id"),)


class Task(Base):
    __tablename__ = "tasks"

    id: Mapped[uuid.UUID] = uuid_primary_key()
    user_id: Mapped[uuid.UUID] = user_reference()
    prompt: Mapped[str]
    recipient_email: Mapped[str]
    status: Mapped[TaskStatus] = mapped_column(
        TextEnum(TaskStatus), default=TaskStatus.QUEUED, server_default=TaskStatus.QUEUED.value
    )
    result: Mapped[dict[str, Any] | None]
    error: Mapped[str | None]
    revision_count: Mapped[int] = zero_counter()
    total_input_tokens: Mapped[int] = zero_counter()
    total_output_tokens: Mapped[int] = zero_counter()
    cost_usd: Mapped[Decimal] = mapped_column(default=Decimal(0), server_default=text("0"))
    created_at: Mapped[datetime] = created_timestamp()
    updated_at: Mapped[datetime] = mapped_column(server_default=func.now(), onupdate=func.now())

    __table_args__ = (
        status_check(TaskStatus),
        Index("ix_tasks_user_id_created_at", "user_id", text("created_at DESC")),
    )


class TaskEvent(Base):
    """Append-only log. The id is the cursor that event streams replay from."""

    __tablename__ = "task_events"

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    task_id: Mapped[uuid.UUID] = task_reference()
    type: Mapped[str]
    agent: Mapped[str | None]
    payload: Mapped[dict[str, Any]] = mapped_column(default=dict, server_default=text("'{}'"))
    created_at: Mapped[datetime] = created_timestamp()

    __table_args__ = (Index("ix_task_events_task_id_id", "task_id", "id"),)


class Approval(Base):
    __tablename__ = "approvals"

    id: Mapped[uuid.UUID] = uuid_primary_key()
    task_id: Mapped[uuid.UUID] = task_reference()
    kind: Mapped[str] = mapped_column(default="send_email", server_default="send_email")
    payload: Mapped[dict[str, Any]]
    status: Mapped[ApprovalStatus] = mapped_column(
        TextEnum(ApprovalStatus),
        default=ApprovalStatus.PENDING,
        server_default=ApprovalStatus.PENDING.value,
    )
    feedback: Mapped[str | None]
    # The graph interrupt this approval answers; a decision resumes only that interrupt.
    interrupt_id: Mapped[str | None]
    decided_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL")
    )
    decided_at: Mapped[datetime | None]
    created_at: Mapped[datetime] = created_timestamp()

    __table_args__ = (
        status_check(ApprovalStatus),
        Index("ix_approvals_task_id", "task_id"),
        Index(
            "uq_approvals_task_id_pending",
            "task_id",
            unique=True,
            postgresql_where=text("status = 'pending'"),
        ),
    )


class SideEffect(Base):
    """One row per risky action; the unique key is what stops it running twice."""

    __tablename__ = "side_effects"

    id: Mapped[uuid.UUID] = uuid_primary_key()
    task_id: Mapped[uuid.UUID] = task_reference()
    idempotency_key: Mapped[str] = mapped_column(unique=True)
    kind: Mapped[str]
    status: Mapped[SideEffectStatus] = mapped_column(
        TextEnum(SideEffectStatus),
        default=SideEffectStatus.PENDING,
        server_default=SideEffectStatus.PENDING.value,
    )
    result: Mapped[dict[str, Any] | None]
    created_at: Mapped[datetime] = created_timestamp()
    completed_at: Mapped[datetime | None]

    __table_args__ = (
        status_check(SideEffectStatus),
        Index("ix_side_effects_task_id", "task_id"),
    )


class LlmCall(Base):
    __tablename__ = "llm_calls"

    id: Mapped[uuid.UUID] = uuid_primary_key()
    task_id: Mapped[uuid.UUID] = task_reference()
    agent: Mapped[str]
    model: Mapped[str]
    input_tokens: Mapped[int]
    output_tokens: Mapped[int]
    cost_usd: Mapped[Decimal]
    latency_ms: Mapped[int]
    created_at: Mapped[datetime] = created_timestamp()

    __table_args__ = (Index("ix_llm_calls_task_id", "task_id"),)


class Memory(Base):
    __tablename__ = "memories"

    id: Mapped[uuid.UUID] = uuid_primary_key()
    user_id: Mapped[uuid.UUID] = user_reference()
    task_id: Mapped[uuid.UUID] = task_reference()
    content: Mapped[str]
    embedding: Mapped[list[float]] = mapped_column(Vector(EMBEDDING_DIMENSIONS))
    created_at: Mapped[datetime] = created_timestamp()

    __table_args__ = (
        Index("ix_memories_task_id", "task_id"),
        Index("ix_memories_user_id", "user_id"),
        Index(
            "ix_memories_embedding",
            "embedding",
            postgresql_using="hnsw",
            postgresql_ops={"embedding": "vector_cosine_ops"},
        ),
    )
