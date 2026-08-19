"""104: serialize ordinary launches by principal and task.

Revision ID: 104b1c2d3e4f
Revises: 104a1b2c3d4e
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "104b1c2d3e4f"
down_revision: str | None = "104a1b2c3d4e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "job_submissions",
        sa.Column(
            "task_id",
            sa.Uuid(),
            sa.ForeignKey("tasks.task_id", ondelete="SET NULL"),
            nullable=True,
        ),
    )
    op.create_index("ix_job_submissions_task_id", "job_submissions", ["task_id"])


def downgrade() -> None:
    op.drop_index("ix_job_submissions_task_id", table_name="job_submissions")
    op.drop_column("job_submissions", "task_id")
