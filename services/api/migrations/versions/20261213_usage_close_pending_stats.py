"""Collect planner statistics for job_submissions.usage_close_pending after backfill."""

from __future__ import annotations

from alembic import op

revision = "e4f7a2c91b03"
down_revision = "d7e1a5c024b8"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Gather column stats on usage_close_pending inside the revision transaction."""
    op.execute("ANALYZE job_submissions (usage_close_pending)")


def downgrade() -> None:
    """Nothing to undo: planner statistics change neither schema nor row data."""
