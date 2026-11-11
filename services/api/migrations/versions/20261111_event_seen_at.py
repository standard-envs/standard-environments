"""Record when a Batch event last reached each job row, apart from the wake's `look_at`.

The wake path clears `look_at` once it delivers it, so the reconcile could not tell a
change whose event arrived from one no event reported; this column is never cleared.

Revision ID: 9a4d2c7e1f35
Revises: 3b8e5d1f9a27
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "9a4d2c7e1f35"
down_revision: str | None = "3b8e5d1f9a27"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Add the nullable column; no row has an event recorded before this migration."""
    op.add_column(
        "job_submissions",
        sa.Column("event_seen_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    """Drop the column."""
    op.drop_column("job_submissions", "event_seen_at")
