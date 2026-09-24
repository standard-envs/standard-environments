"""Track ownership of controlled taxonomy rollout runs.

Revision ID: 457a1b2c3d4e
Revises: 212a1b2c3d4e
Create Date: 2026-09-24 01:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "457a1b2c3d4e"
down_revision: str | Sequence[str] | None = "212a1b2c3d4e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "task_taxonomy_classification_runs",
        sa.Column("rollout_operation_id", sa.Uuid(), nullable=True),
    )
    op.create_index(
        "ix_task_taxonomy_classification_rollout_operation",
        "task_taxonomy_classification_runs",
        ["rollout_operation_id"],
        unique=False,
    )


def downgrade() -> None:
    evidence_exists = op.get_bind().scalar(
        sa.text("SELECT EXISTS (SELECT 1 FROM task_taxonomy_classification_runs)")
    )
    if evidence_exists:
        raise RuntimeError("cannot downgrade after taxonomy evidence exists")
    op.drop_index(
        "ix_task_taxonomy_classification_rollout_operation",
        table_name="task_taxonomy_classification_runs",
    )
    op.drop_column(
        "task_taxonomy_classification_runs",
        "rollout_operation_id",
    )
