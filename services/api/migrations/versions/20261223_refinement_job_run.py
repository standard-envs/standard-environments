"""Record the ended run a refinement job may read (STA-1420)."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "8c41f0b7d6e2"
down_revision: str | None = "8a4c1f6e2d73"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_LOCK_TIMEOUT_SQL = "SET LOCAL lock_timeout = '2s'"


def upgrade() -> None:
    """Add an empty column; its foreign key locks `trace_runs`, which agents write to."""
    # bounded: sets the transaction's lock_timeout, so a busy table fails the migration.
    op.execute(_LOCK_TIMEOUT_SQL)
    op.add_column(
        "refinement_jobs",
        sa.Column(
            "trace_run_id",
            sa.Uuid(),
            sa.ForeignKey("trace_runs.run_id", ondelete="SET NULL"),
        ),
    )
    op.create_index(
        "ix_refinement_jobs_trace_run_id", "refinement_jobs", ["trace_run_id"]
    )


def downgrade() -> None:
    """Drop the column; a running job then has no run to ask for."""
    # bounded: sets the transaction's lock_timeout, so a busy table fails the migration.
    op.execute(_LOCK_TIMEOUT_SQL)
    op.drop_index("ix_refinement_jobs_trace_run_id", "refinement_jobs")
    op.drop_column("refinement_jobs", "trace_run_id")
