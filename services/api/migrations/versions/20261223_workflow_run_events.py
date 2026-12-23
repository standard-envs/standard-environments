"""Keep the event a workflow's owner sends when a run has ended (STA-1364)."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "e3a9d47c1b58"
down_revision: str | None = "b27d5e0f9a63"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_LOCK_TIMEOUT_SQL = "SET LOCAL lock_timeout = '2s'"


def upgrade() -> None:
    """Add one empty table; its foreign keys lock the workflow and run tables."""
    # bounded: sets the transaction's lock_timeout, so a busy table fails the migration.
    op.execute(_LOCK_TIMEOUT_SQL)
    op.create_table(
        "workflow_run_events",
        sa.Column("event_id", sa.Uuid(), primary_key=True),
        sa.Column(
            "workflow_id",
            sa.Uuid(),
            sa.ForeignKey("trace_folders.folder_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "run_id",
            sa.Uuid(),
            sa.ForeignKey("trace_runs.run_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ended_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("se_key_prefix", sa.Text()),
        sa.Column("attempts", sa.Integer(), server_default="0", nullable=False),
        sa.Column("next_attempt_at", sa.DateTime(timezone=True)),
        sa.Column("last_error", sa.Text()),
        sa.Column("delivered_at", sa.DateTime(timezone=True)),
        sa.Column("refused_at", sa.DateTime(timezone=True)),
        sa.UniqueConstraint("run_id"),
        sa.CheckConstraint("attempts >= 0", name="attempts_nonnegative"),
        sa.CheckConstraint(
            "last_error IN ('no_answer', 'try_later', 'not_allowed', 'not_found', "
            "'error', 'facts_changed', 'not_understood')",
            name="last_error_known",
        ),
        sa.CheckConstraint(
            "refused_at IS NULL OR (delivered_at IS NULL AND last_error IS NOT NULL)",
            name="refused_with_a_reason",
        ),
    )
    op.create_index(
        "ix_workflow_run_events_workflow_id_at",
        "workflow_run_events",
        ["workflow_id", sa.text("at DESC"), sa.text("event_id DESC")],
    )
    op.create_index(
        "ix_workflow_run_events_to_send",
        "workflow_run_events",
        ["at", "event_id"],
        postgresql_where=sa.text("delivered_at IS NULL AND refused_at IS NULL"),
    )


def downgrade() -> None:
    """Drop the events; the runs and when they ended stay."""
    # bounded: sets the transaction's lock_timeout, so a busy table fails the migration.
    op.execute(_LOCK_TIMEOUT_SQL)
    op.drop_table("workflow_run_events")
