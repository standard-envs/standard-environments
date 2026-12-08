"""Add nullable owner_id to plugin_history_runs for owner-scoped run summaries.
Revision ID: f3b9c4a1d72e."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "f3b9c4a1d72e"
down_revision = "a4c9f1d2e803"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add nullable owner_id (NULL on existing shared rows until the sync trigger populates it)."""
    op.add_column(
        "plugin_history_runs", sa.Column("owner_id", sa.Text(), nullable=True)
    )


def downgrade() -> None:
    """Drop the nullable owner_id column from plugin_history_runs."""
    op.drop_column("plugin_history_runs", "owner_id")
