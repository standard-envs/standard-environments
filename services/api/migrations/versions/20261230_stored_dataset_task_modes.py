"""Give each stored dataset header the workflow modes its public tasks declare, which
Zero publishes with the page (STA-1949). Revision ID: 1949c7d2a6e0.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "1949c7d2a6e0"
down_revision = "f61bd84092f1"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add the column empty; a build or the worker's start pass fills it."""
    # bounded: sets session-local lock_timeout matching MIGRATION_LOCK_TIMEOUT_SECONDS.
    op.execute("SET LOCAL lock_timeout = '2s'")
    op.add_column(
        "stored_dataset_rounds",
        sa.Column("task_modes", sa.ARRAY(sa.Text()), nullable=True),
    )


def downgrade() -> None:
    """Drop the column."""
    op.drop_column("stored_dataset_rounds", "task_modes")
