"""Record when a refinement job's usage line was closed, and index the jobs still open."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "05a8e3bce654"
down_revision: str | None = "d7b2f04c9e61"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_INDEX = "ix_refinement_jobs_unbooked"
_LOCK_TIMEOUT_SQL = "SET LOCAL lock_timeout = '2s'"


def upgrade() -> None:
    """Add the time, take it from each line closed already, and index the rest."""
    # bounded: sets the transaction's lock_timeout, so a busy table fails the migration.
    op.execute(_LOCK_TIMEOUT_SQL)
    op.add_column("refinement_jobs", sa.Column("booked_at", sa.DateTime(timezone=True)))
    # bounded: one update of each refinement job whose line is closed, by its one line.
    op.execute("""
        UPDATE refinement_jobs j SET booked_at = c.recorded_at
        FROM compute_usage_attempts a
        JOIN compute_usage_closes c ON c.attempt_id = a.attempt_id
        WHERE a.attempt_key = j.batch_job
    """)
    op.create_index(
        _INDEX,
        "refinement_jobs",
        ["job_id"],
        postgresql_where=sa.text("booked_at IS NULL"),
    )


def downgrade() -> None:
    """Drop the time; the usage books still say which lines are closed."""
    # bounded: sets the transaction's lock_timeout, so a busy table fails the migration.
    op.execute(_LOCK_TIMEOUT_SQL)
    op.drop_index(_INDEX, "refinement_jobs")
    op.drop_column("refinement_jobs", "booked_at")
