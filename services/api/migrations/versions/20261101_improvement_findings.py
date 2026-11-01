"""Keep what analysts concluded as rows: the attempts a report read, its misses, and
durable issues with their verdicts."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "b6d40e7f3a19"
down_revision = "c4e8b2169a03"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Create the four tables and the mark that an analysis has been projected."""
    op.add_column(
        "analyses",
        sa.Column("findings_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_table(
        "analysis_attempts",
        sa.Column("analysis_id", sa.Uuid(), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("trial_id", sa.Uuid(), nullable=True),
        sa.Column("job_id", sa.Uuid(), nullable=True),
        sa.Column("group_id", sa.Uuid(), nullable=True),
        sa.Column("task_id", sa.Uuid(), nullable=True),
        sa.Column("task_name", sa.Text(), nullable=True),
        sa.Column("capability_key", sa.Text(), nullable=True),
        sa.Column("harness", sa.Text(), nullable=True),
        sa.Column("model", sa.Text(), nullable=True),
        sa.Column("outcome", sa.Text(), nullable=True),
        sa.Column("reward", sa.Float(), nullable=True),
        sa.Column("error_type", sa.Text(), nullable=True),
        sa.ForeignKeyConstraint(
            ["analysis_id"], ["analyses.analysis_id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(["trial_id"], ["trials.trial_id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("analysis_id", "position"),
    )
    op.create_index("ix_analysis_attempts_trial_id", "analysis_attempts", ["trial_id"])
    op.create_table(
        "analysis_misses",
        sa.Column("analysis_id", sa.Uuid(), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("task_id", sa.Uuid(), nullable=True),
        sa.Column("task_name", sa.Text(), nullable=True),
        sa.Column("configuration", sa.Text(), nullable=True),
        sa.Column("cause", sa.Text(), nullable=False),
        sa.Column("habit", sa.Text(), nullable=True),
        sa.ForeignKeyConstraint(
            ["analysis_id"], ["analyses.analysis_id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("analysis_id", "position"),
    )
    op.create_table(
        "improvement_issues",
        sa.Column("issue_id", sa.Uuid(), nullable=False),
        sa.Column("custom_benchmark_id", sa.Uuid(), nullable=True),
        sa.Column("dataset_id", sa.Uuid(), nullable=True),
        sa.Column("origin_analysis_id", sa.Uuid(), nullable=False),
        sa.Column("suggestion_id", sa.Text(), nullable=False),
        sa.Column("suggestion", JSONB(), nullable=False),
        sa.Column("tasks", sa.ARRAY(sa.Text()), nullable=False),
        sa.Column("state", sa.Text(), nullable=False),
        sa.Column("first_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("dismissed_reason", sa.Text(), nullable=True),
        sa.Column("dismissed_by", sa.Text(), nullable=True),
        sa.Column("dismissed_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "(custom_benchmark_id IS NULL) <> (dataset_id IS NULL)", name="one_scope"
        ),
        sa.CheckConstraint(
            "state IN ('open', 'resolved', 'dismissed')", name="state_known"
        ),
        sa.ForeignKeyConstraint(
            ["custom_benchmark_id"],
            ["custom_benchmarks.benchmark_id"],
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["dataset_id"],
            ["canonical_dataset_publications.dataset_id"],
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["origin_analysis_id"], ["analyses.analysis_id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["dismissed_by"], ["users.user_id"], ondelete="SET NULL"
        ),
        sa.PrimaryKeyConstraint("issue_id"),
        sa.UniqueConstraint("origin_analysis_id", "suggestion_id"),
    )
    op.create_index(
        "ix_improvement_issues_custom_benchmark_id",
        "improvement_issues",
        ["custom_benchmark_id"],
    )
    op.create_index(
        "ix_improvement_issues_dataset_id", "improvement_issues", ["dataset_id"]
    )
    op.create_table(
        "issue_verdicts",
        sa.Column("issue_id", sa.Uuid(), nullable=False),
        sa.Column("analysis_id", sa.Uuid(), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("verdict", sa.Text(), nullable=False),
        sa.Column("evidence", sa.Text(), nullable=False),
        sa.Column("configuration", sa.Text(), nullable=True),
        sa.ForeignKeyConstraint(
            ["issue_id"], ["improvement_issues.issue_id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["analysis_id"], ["analyses.analysis_id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("issue_id", "analysis_id", "position"),
    )
    op.create_index("ix_issue_verdicts_analysis_id", "issue_verdicts", ["analysis_id"])


def downgrade() -> None:
    """Drop the rows; every report they came from stays in the content store."""
    op.drop_table("issue_verdicts")
    op.drop_table("improvement_issues")
    op.drop_table("analysis_misses")
    op.drop_table("analysis_attempts")
    op.drop_column("analyses", "findings_at")
