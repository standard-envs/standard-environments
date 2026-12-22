"""Create live workflow runs and the agent sessions in them (STA-1139)."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c7e3a90d5f18"
down_revision: str | None = "a7c4e91f2b38"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_LOCK_TIMEOUT_SQL = "SET LOCAL lock_timeout = '2s'"


def upgrade() -> None:
    """Add two empty tables; their foreign keys lock the folder and group tables."""
    # bounded: sets the transaction's lock_timeout, so a busy table fails the migration.
    op.execute(_LOCK_TIMEOUT_SQL)
    op.create_table(
        "trace_runs",
        sa.Column("run_id", sa.Uuid(), primary_key=True),
        sa.Column(
            "workflow_id",
            sa.Uuid(),
            sa.ForeignKey("trace_folders.folder_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("lane", sa.Text(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("folder", sa.Text(), nullable=False),
        sa.Column("source_url", sa.Text()),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_event_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ended_at", sa.DateTime(timezone=True)),
        sa.UniqueConstraint("workflow_id", "lane", "name"),
        sa.UniqueConstraint("workflow_id", "lane", "folder"),
        sa.CheckConstraint("source_url ~ '^https?://'", name="source_url_is_web_link"),
    )
    op.create_index(
        "ix_trace_runs_workflow_id_started_at",
        "trace_runs",
        ["workflow_id", sa.text("started_at DESC"), "run_id"],
    )
    op.create_table(
        "trace_sessions",
        sa.Column("session_id", sa.Uuid(), primary_key=True),
        sa.Column(
            "run_id",
            sa.Uuid(),
            sa.ForeignKey("trace_runs.run_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("cli", sa.Text(), nullable=False),
        sa.Column("cli_session_id", sa.Text(), nullable=False),
        sa.Column("parent_cli_session_id", sa.Text()),
        sa.Column("seat", sa.Text()),
        sa.Column("se_key_prefix", sa.Text()),
        sa.Column(
            "last_batch", sa.Integer(), server_default=sa.text("0"), nullable=False
        ),
        sa.Column(
            "step_count", sa.Integer(), server_default=sa.text("0"), nullable=False
        ),
        sa.Column("total_tokens", sa.BigInteger()),
        sa.Column("estimated_cost_usd", sa.Double()),
        sa.Column("model_name", sa.Text()),
        sa.Column(
            "byte_count", sa.BigInteger(), server_default=sa.text("0"), nullable=False
        ),
        sa.Column(
            "metered_bytes",
            sa.BigInteger(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column(
            "trace_group_id",
            sa.Uuid(),
            sa.ForeignKey("trace_groups.group_id", ondelete="SET NULL"),
        ),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_event_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ended_at", sa.DateTime(timezone=True)),
        sa.UniqueConstraint("run_id", "cli", "cli_session_id"),
        sa.CheckConstraint("last_batch >= 0", name="last_batch_nonnegative"),
        sa.CheckConstraint("step_count >= 0", name="step_count_nonnegative"),
        sa.CheckConstraint("total_tokens >= 0", name="total_tokens_nonnegative"),
        sa.CheckConstraint("byte_count >= 0", name="byte_count_nonnegative"),
        sa.CheckConstraint(
            "metered_bytes BETWEEN 0 AND byte_count", name="metered_bytes_were_received"
        ),
        sa.CheckConstraint(
            "estimated_cost_usd >= 0", name="estimated_cost_usd_nonnegative"
        ),
        sa.CheckConstraint(
            "estimated_cost_usd NOT IN "
            "('NaN'::float8, 'Infinity'::float8, '-Infinity'::float8)",
            name="estimated_cost_usd_finite",
        ),
    )
    op.create_index(
        "ix_trace_sessions_trace_group_id",
        "trace_sessions",
        ["trace_group_id"],
        postgresql_where=sa.text("trace_group_id IS NOT NULL"),
    )


def downgrade() -> None:
    """Drop the sessions, then the runs they belong to."""
    # bounded: sets the transaction's lock_timeout, so a busy table fails the migration.
    op.execute(_LOCK_TIMEOUT_SQL)
    op.drop_table("trace_sessions")
    op.drop_table("trace_runs")
