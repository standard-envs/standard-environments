"""Each job row names the deployment that owns it, so stacks sharing one database
never claim each other's rows. Revision ID: 471a1b2c3d4e. Revises: 470a1b2c3d4e."""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "471a1b2c3d4e"
down_revision: str | None = "470a1b2c3d4e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_NEEDS_WORKFLOW = (
    "orchestration = 'temporal' AND workflow_run_id IS NULL "
    "AND status IN ('pending'::run_status, 'running'::run_status)"
)


def upgrade() -> None:
    # Every existing row came from the laptop stack, whose deployment is `local`.
    op.add_column(
        "job_submissions",
        sa.Column("deployment", sa.Text(), nullable=False, server_default="local"),
    )
    op.drop_index("ix_job_submissions_needs_workflow", table_name="job_submissions")
    op.create_index(
        "ix_job_submissions_needs_workflow",
        "job_submissions",
        ["deployment", "submitted_at"],
        postgresql_where=sa.text(_NEEDS_WORKFLOW),
    )


def downgrade() -> None:
    op.drop_index("ix_job_submissions_needs_workflow", table_name="job_submissions")
    op.create_index(
        "ix_job_submissions_needs_workflow",
        "job_submissions",
        ["submitted_at"],
        postgresql_where=sa.text(_NEEDS_WORKFLOW),
    )
    op.drop_column("job_submissions", "deployment")
