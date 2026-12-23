"""Log each call that sends a workflow's run-ended event (STA-1372)."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "f7c25b8e0d36"
down_revision: str | None = "e3a9d47c1b58"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_LOCK_TIMEOUT_SQL = "SET LOCAL lock_timeout = '2s'"


def upgrade() -> None:
    """Add one empty table; its foreign keys lock the workflow and run tables."""
    # bounded: sets the transaction's lock_timeout, so a busy table fails the migration.
    op.execute(_LOCK_TIMEOUT_SQL)
    op.create_table(
        "workflow_run_event_calls",
        sa.Column("call_id", sa.Uuid(), primary_key=True),
        sa.Column(
            "workflow_id",
            sa.Uuid(),
            sa.ForeignKey("trace_folders.folder_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("outcome", sa.Text(), nullable=False),
        sa.Column(
            "run_id",
            sa.Uuid(),
            sa.ForeignKey("trace_runs.run_id", ondelete="CASCADE"),
        ),
        sa.CheckConstraint(
            "outcome IN ('accepted', 'repeated', 'wrong_type', 'wrong_version', "
            "'no_run', 'bad_field', 'not_json', 'unknown_run')",
            name="outcome_known",
        ),
    )
    op.create_index(
        "ix_workflow_run_event_calls_workflow_id_at",
        "workflow_run_event_calls",
        ["workflow_id", sa.text("at DESC"), sa.text("call_id DESC")],
    )
    op.create_index(
        "ix_workflow_run_event_calls_run_id", "workflow_run_event_calls", ["run_id"]
    )


def downgrade() -> None:
    """Drop the log; the events it speaks of stay."""
    # bounded: sets the transaction's lock_timeout, so a busy table fails the migration.
    op.execute(_LOCK_TIMEOUT_SQL)
    op.drop_table("workflow_run_event_calls")
