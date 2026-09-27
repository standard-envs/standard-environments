"""Job rows carry their Temporal workflow and one wait reason; lease columns go.

Revision ID: 0a0bcd627c72
Revises: 466a1b2c3d4e
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0a0bcd627c72"
down_revision: str | None = "466a1b2c3d4e"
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
    "AND status IN ('pending'::run_status, 'running'::run_status)"
)


_RETIRED = (
    sa.Column("lease_token", sa.Uuid()),
    sa.Column("lease_expires_at", sa.DateTime(timezone=True)),
    sa.Column("pending_image_publish_workflow_id", sa.Text()),
    sa.Column("pending_image_publish_run_id", sa.Text()),
    sa.Column("pending_image_publish_dataset", sa.Text()),
    sa.Column("pending_image_publish_deadline_at", sa.DateTime(timezone=True)),
    sa.Column("sandbox_preflight_pending_at", sa.DateTime(timezone=True)),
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
    # The workflow owns the row now: leases and the image hold's state go.
    for column in _RETIRED:
        op.drop_column("job_submissions", column.name)


def downgrade() -> None:
    for column in _RETIRED:
        op.add_column("job_submissions", column.copy())
    # The holds come back from the wait reason and the org they were keyed on.
    op.execute(
        "UPDATE job_submissions SET sandbox_preflight_pending_at = now() "
        "WHERE wait_reason = 'sandbox_preflight'"
    )
    # `submit_task_job` held on `images_workflow_id(org)` of the task or the draft
    # (`jobs.publish_org`); a NULL run id polls the latest run.
    held = (
        "SELECT j.job_id, COALESCE(t.org, d.org) AS org FROM job_submissions AS j "
        "LEFT JOIN tasks AS t ON t.task_id = j.task_id "
        "LEFT JOIN draft_revision_runs AS r ON r.job_id = j.job_id "
        "LEFT JOIN draft_revisions AS v ON v.revision_id = r.revision_id "
        "LEFT JOIN task_drafts AS d ON d.draft_id = v.draft_id "
        "WHERE j.wait_reason = 'image_publish'"
    )
    unresolved = op.get_bind().scalar(
        sa.text(f"SELECT count(*) FROM ({held}) AS h WHERE h.org IS NULL")
    )
    if unresolved:
        raise RuntimeError(
            f"{unresolved} job(s) held on an image publish name no task or draft org; "
            "the old worker would launch them unheld"
        )
    op.execute(
        "UPDATE job_submissions AS j SET "
        "pending_image_publish_workflow_id = 'dataset-images/plain/' || h.org, "
        "pending_image_publish_dataset = h.org, "
        "pending_image_publish_deadline_at = j.submitted_at + interval '45 minutes' "
        f"FROM ({held}) AS h WHERE h.job_id = j.job_id"
    )
    # An admitted reservation with no handle comes back only through an expired
    # lease (main's `reclaim_expired`); corpus rows are `external` and stay put.
    op.execute(
        "UPDATE job_submissions SET lease_token = gen_random_uuid(), "
        "lease_expires_at = now() WHERE orchestration = 'temporal' "
        "AND status = 'running'::run_status AND external_ref IS NULL "
        "AND terminal_status IS NULL AND cancel_requested_at IS NULL"
    )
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
