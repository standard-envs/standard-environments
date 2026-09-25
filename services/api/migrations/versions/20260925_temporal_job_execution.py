"""Job rows carry their Temporal workflow and one wait reason (Temporal job execution).

Revision ID: 0a0bcd627c72
Revises: 63a252230ed3
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0a0bcd627c72"
down_revision: str | None = "63a252230ed3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_WAIT_REASONS = (
    "image_publish",
    "sandbox_preflight",
    "capacity",
    "studio_lane",
    "group_concurrency",
    "not_before",
)
_NEEDS_WORKFLOW = (
    "orchestration = 'temporal' AND workflow_run_id IS NULL "
    "AND terminal_status IS NULL "
    "AND status IN ('pending'::run_status, 'running'::run_status)"
)


def upgrade() -> None:
    op.add_column(
        "job_submissions",
        sa.Column(
            "orchestration", sa.Text(), nullable=False, server_default="temporal"
        ),
    )
    op.create_check_constraint(
        op.f("ck_job_submissions_orchestration_known"),
        "job_submissions",
        "orchestration IN ('temporal', 'external')",
    )
    op.add_column("job_submissions", sa.Column("workflow_run_id", sa.Text()))
    op.add_column("job_submissions", sa.Column("wait_reason", sa.Text()))
    op.create_check_constraint(
        op.f("ck_job_submissions_wait_reason_known"),
        "job_submissions",
        "wait_reason IS NULL OR wait_reason IN ("
        + ", ".join(f"'{reason}'" for reason in _WAIT_REASONS)
        + ")",
    )
    # Corpus rows rebuilt by ingest (`_ensure_submission`): RUNNING, never leased
    # or launched by a worker. No workflow may ever adopt them.
    op.execute(
        "UPDATE job_submissions SET orchestration = 'external' "
        "WHERE status = 'running'::run_status AND terminal_status IS NULL "
        "AND external_ref IS NULL AND lease_token IS NULL AND attempts = 0"
    )
    op.execute(
        "UPDATE job_submissions SET wait_reason = 'image_publish' "
        "WHERE status = 'pending'::run_status "
        "AND pending_image_publish_workflow_id IS NOT NULL"
    )
    op.execute(
        "UPDATE job_submissions SET wait_reason = 'sandbox_preflight' "
        "WHERE status = 'pending'::run_status AND wait_reason IS NULL "
        "AND sandbox_preflight_pending_at IS NOT NULL"
    )
    op.create_index(
        "ix_job_submissions_needs_workflow",
        "job_submissions",
        ["submitted_at"],
        postgresql_where=sa.text(_NEEDS_WORKFLOW),
    )


def downgrade() -> None:
    op.drop_index("ix_job_submissions_needs_workflow", table_name="job_submissions")
    op.drop_constraint(
        op.f("ck_job_submissions_wait_reason_known"), "job_submissions", type_="check"
    )
    op.drop_column("job_submissions", "wait_reason")
    op.drop_column("job_submissions", "workflow_run_id")
    op.drop_constraint(
        op.f("ck_job_submissions_orchestration_known"),
        "job_submissions",
        type_="check",
    )
    op.drop_column("job_submissions", "orchestration")
