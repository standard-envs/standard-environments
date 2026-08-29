"""155: typed failure facts and immutable retry lineage.

Revision ID: 155b1c2d3e4f
Revises: 121b1c2d3e4f
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "155b1c2d3e4f"
down_revision: str | Sequence[str] | None = "121b1c2d3e4f"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("job_submissions", sa.Column("failure_stage", sa.Text()))
    op.add_column("job_submissions", sa.Column("failure_reason", sa.Text()))
    op.add_column("job_submissions", sa.Column("failure_retryable", sa.Boolean()))
    op.add_column("job_submissions", sa.Column("retry_of_job_id", sa.Uuid()))
    op.add_column("job_submissions", sa.Column("retry_of_trial_id", sa.Uuid()))
    op.add_column("job_submissions", sa.Column("source_evidence_digest", sa.Text()))
    op.create_check_constraint(
        "failure_stage_known",
        "job_submissions",
        "failure_stage IS NULL OR failure_stage IN ('agent', 'grader')",
    )
    op.create_foreign_key(
        "fk_job_submissions_retry_of_job_id",
        "job_submissions",
        "job_submissions",
        ["retry_of_job_id"],
        ["job_id"],
        ondelete="RESTRICT",
    )
    op.create_unique_constraint(
        "uq_job_submissions_retry_of_job_id",
        "job_submissions",
        ["retry_of_job_id"],
    )
    op.create_check_constraint(
        "one_retry_source",
        "job_submissions",
        "NOT (retry_of_job_id IS NOT NULL AND retry_of_trial_id IS NOT NULL)",
    )
    op.create_foreign_key(
        "fk_job_submissions_retry_of_trial_id",
        "job_submissions",
        "trials",
        ["retry_of_trial_id"],
        ["trial_id"],
        ondelete="RESTRICT",
    )
    op.create_unique_constraint(
        "uq_job_submissions_retry_of_trial_id",
        "job_submissions",
        ["retry_of_trial_id"],
    )


def downgrade() -> None:
    op.drop_constraint(
        "uq_job_submissions_retry_of_trial_id", "job_submissions", type_="unique"
    )
    op.drop_constraint(
        "fk_job_submissions_retry_of_trial_id",
        "job_submissions",
        type_="foreignkey",
    )
    op.drop_constraint("one_retry_source", "job_submissions", type_="check")
    op.drop_constraint(
        "uq_job_submissions_retry_of_job_id", "job_submissions", type_="unique"
    )
    op.drop_constraint(
        "fk_job_submissions_retry_of_job_id", "job_submissions", type_="foreignkey"
    )
    op.drop_constraint("failure_stage_known", "job_submissions", type_="check")
    op.drop_column("job_submissions", "retry_of_job_id")
    op.drop_column("job_submissions", "source_evidence_digest")
    op.drop_column("job_submissions", "retry_of_trial_id")
    op.drop_column("job_submissions", "failure_retryable")
    op.drop_column("job_submissions", "failure_reason")
    op.drop_column("job_submissions", "failure_stage")
