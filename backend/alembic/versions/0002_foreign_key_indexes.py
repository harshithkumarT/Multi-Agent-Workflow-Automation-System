"""Index the foreign keys that cascades and per-user lookups filter on.

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-25
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

INDEXES = (
    ("side_effects", "task_id"),
    ("llm_calls", "task_id"),
    ("memories", "task_id"),
    ("memories", "user_id"),
)


def upgrade() -> None:
    for table, column in INDEXES:
        op.create_index(f"ix_{table}_{column}", table, [column])


def downgrade() -> None:
    for table, column in reversed(INDEXES):
        op.drop_index(f"ix_{table}_{column}", table_name=table)
