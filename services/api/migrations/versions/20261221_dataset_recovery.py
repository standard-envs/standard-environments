"""Retain the source, schedule and progress of interrupted dataset uploads."""

import sqlalchemy as sa
from alembic import op

revision = "09b73d1ee5c8"
down_revision = "1e2ab0933b2e"
branch_labels = None
depends_on = None
TABLE = "dataset_pipeline_runs"


def upgrade() -> None:
    """Existing runs have no retry request or retained source pointer."""
    op.add_column(TABLE, sa.Column("resume_of", sa.Uuid(), nullable=True))
    op.add_column(TABLE, sa.Column("envelope_run_id", sa.Uuid(), nullable=True))
    op.add_column(TABLE, sa.Column("definition_digest", sa.Text(), nullable=True))
    op.add_column(
        TABLE, sa.Column("retry_at", sa.DateTime(timezone=True), nullable=True)
    )
    op.add_column(
        TABLE,
        sa.Column("retry_attempt", sa.Integer(), nullable=False, server_default="0"),
    )
    op.add_column(TABLE, sa.Column("upload_stall", sa.Text(), nullable=True))
    op.add_column(TABLE, sa.Column("upload_progress", sa.JSON(), nullable=True))
    op.create_check_constraint(
        "definition_digest_format",
        TABLE,
        "definition_digest IS NULL OR definition_digest ~ '^sha256:[a-f0-9]{64}$'",
    )
    for column in ("resume_of", "envelope_run_id"):
        op.create_foreign_key(
            f"fk_dataset_pipeline_runs_{column}",
            TABLE,
            TABLE,
            [column],
            ["run_id"],
        )
    op.create_unique_constraint("uq_dataset_run_resume_of", TABLE, ["resume_of"])


def downgrade() -> None:
    """Remove projections after reverting the worker and API."""
    for column in ("resume_of", "envelope_run_id"):
        op.drop_constraint(
            f"fk_dataset_pipeline_runs_{column}",
            TABLE,
            type_="foreignkey",
        )
    op.drop_constraint("definition_digest_format", TABLE, type_="check")
    op.drop_constraint("uq_dataset_run_resume_of", TABLE, type_="unique")
    for name in (
        "resume_of",
        "envelope_run_id",
        "definition_digest",
        "retry_at",
        "retry_attempt",
        "upload_stall",
        "upload_progress",
    ):
        op.drop_column(TABLE, name)
