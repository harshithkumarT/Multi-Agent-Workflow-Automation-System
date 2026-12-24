"""Initial schema.

Revision ID: 0001
Revises:
Create Date: 2026-12-25
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from pgvector.sqlalchemy import Vector
from sqlalchemy.dialects import postgresql

revision: str = "0001"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def id_column() -> sa.Column:
    return sa.Column("id", sa.Uuid, server_default=sa.func.gen_random_uuid(), nullable=False)


def created_at_column(name: str = "created_at") -> sa.Column:
    return sa.Column(name, sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False)


def reference(table: str, column: str, target: str, ondelete: str) -> sa.ForeignKeyConstraint:
    return sa.ForeignKeyConstraint(
        [column], [f"{target}.id"], name=f"fk_{table}_{column}_{target}", ondelete=ondelete
    )


def counter(name: str) -> sa.Column:
    return sa.Column(name, sa.Integer, server_default=sa.text("0"), nullable=False)


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS vector")

    op.create_table(
        "users",
        id_column(),
        sa.Column("email", sa.Text, nullable=False),
        sa.Column("password_hash", sa.Text, nullable=False),
        created_at_column(),
        sa.PrimaryKeyConstraint("id", name="pk_users"),
        sa.UniqueConstraint("email", name="uq_users_email"),
    )

    op.create_table(
        "tasks",
        id_column(),
        sa.Column("user_id", sa.Uuid, nullable=False),
        sa.Column("prompt", sa.Text, nullable=False),
        sa.Column("recipient_email", sa.Text, nullable=False),
        sa.Column("status", sa.Text, server_default="queued", nullable=False),
        sa.Column("result", postgresql.JSONB),
        sa.Column("error", sa.Text),
        counter("revision_count"),
        counter("total_input_tokens"),
        counter("total_output_tokens"),
        sa.Column("cost_usd", sa.Numeric(18, 10), server_default=sa.text("0"), nullable=False),
        created_at_column(),
        created_at_column("updated_at"),
        sa.PrimaryKeyConstraint("id", name="pk_tasks"),
        reference("tasks", "user_id", "users", "CASCADE"),
        sa.CheckConstraint(
            "status IN ('queued', 'running', 'awaiting_approval', 'completed', "
            "'rejected', 'failed', 'cancelled')",
            name=op.f("ck_tasks_status"),
        ),
    )
    op.create_index("ix_tasks_user_id_created_at", "tasks", ["user_id", sa.text("created_at DESC")])

    op.create_table(
        "task_events",
        sa.Column("id", sa.BigInteger, sa.Identity(), nullable=False),
        sa.Column("task_id", sa.Uuid, nullable=False),
        sa.Column("type", sa.Text, nullable=False),
        sa.Column("agent", sa.Text),
        sa.Column("payload", postgresql.JSONB, server_default=sa.text("'{}'"), nullable=False),
        created_at_column(),
        sa.PrimaryKeyConstraint("id", name="pk_task_events"),
        reference("task_events", "task_id", "tasks", "CASCADE"),
    )
    op.create_index("ix_task_events_task_id_id", "task_events", ["task_id", "id"])

    op.create_table(
        "approvals",
        id_column(),
        sa.Column("task_id", sa.Uuid, nullable=False),
        sa.Column("kind", sa.Text, server_default="send_email", nullable=False),
        sa.Column("payload", postgresql.JSONB, nullable=False),
        sa.Column("status", sa.Text, server_default="pending", nullable=False),
        sa.Column("feedback", sa.Text),
        sa.Column("decided_by", sa.Uuid),
        sa.Column("decided_at", sa.DateTime(timezone=True)),
        created_at_column(),
        sa.PrimaryKeyConstraint("id", name="pk_approvals"),
        reference("approvals", "task_id", "tasks", "CASCADE"),
        reference("approvals", "decided_by", "users", "SET NULL"),
        sa.CheckConstraint(
            "status IN ('pending', 'approved', 'rejected', 'changes_requested')",
            name=op.f("ck_approvals_status"),
        ),
    )
    op.create_index("ix_approvals_task_id", "approvals", ["task_id"])
    op.create_index(
        "uq_approvals_task_id_pending",
        "approvals",
        ["task_id"],
        unique=True,
        postgresql_where=sa.text("status = 'pending'"),
    )

    op.create_table(
        "side_effects",
        id_column(),
        sa.Column("task_id", sa.Uuid, nullable=False),
        sa.Column("idempotency_key", sa.Text, nullable=False),
        sa.Column("kind", sa.Text, nullable=False),
        sa.Column("status", sa.Text, server_default="pending", nullable=False),
        sa.Column("result", postgresql.JSONB),
        created_at_column(),
        sa.Column("completed_at", sa.DateTime(timezone=True)),
        sa.PrimaryKeyConstraint("id", name="pk_side_effects"),
        reference("side_effects", "task_id", "tasks", "CASCADE"),
        sa.UniqueConstraint("idempotency_key", name="uq_side_effects_idempotency_key"),
        sa.CheckConstraint(
            "status IN ('pending', 'done', 'failed')", name=op.f("ck_side_effects_status")
        ),
    )

    op.create_table(
        "llm_calls",
        id_column(),
        sa.Column("task_id", sa.Uuid, nullable=False),
        sa.Column("agent", sa.Text, nullable=False),
        sa.Column("model", sa.Text, nullable=False),
        sa.Column("input_tokens", sa.Integer, nullable=False),
        sa.Column("output_tokens", sa.Integer, nullable=False),
        sa.Column("cost_usd", sa.Numeric(18, 10), nullable=False),
        sa.Column("latency_ms", sa.Integer, nullable=False),
        created_at_column(),
        sa.PrimaryKeyConstraint("id", name="pk_llm_calls"),
        reference("llm_calls", "task_id", "tasks", "CASCADE"),
    )

    op.create_table(
        "memories",
        id_column(),
        sa.Column("user_id", sa.Uuid, nullable=False),
        sa.Column("task_id", sa.Uuid, nullable=False),
        sa.Column("content", sa.Text, nullable=False),
        sa.Column("embedding", Vector(768), nullable=False),
        created_at_column(),
        sa.PrimaryKeyConstraint("id", name="pk_memories"),
        reference("memories", "user_id", "users", "CASCADE"),
        reference("memories", "task_id", "tasks", "CASCADE"),
    )
    op.create_index(
        "ix_memories_embedding",
        "memories",
        ["embedding"],
        postgresql_using="hnsw",
        postgresql_ops={"embedding": "vector_cosine_ops"},
    )


def downgrade() -> None:
    # The vector extension stays: other schemas in the database may depend on it.
    for table in (
        "memories",
        "llm_calls",
        "side_effects",
        "approvals",
        "task_events",
        "tasks",
        "users",
    ):
        op.drop_table(table)
