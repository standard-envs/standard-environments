"""SN-U13: the harness registry snapshot as a row per image instead of a file
under the data directory. Revision ID: 5d1f7b4c8e3a. Revises: 4c9e6a3b7d2f."""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "5d1f7b4c8e3a"
down_revision: str | None = "4c9e6a3b7d2f"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Create the table; the first request after deploy builds this image's row."""
    op.create_table(
        "harness_registry_snapshots",
        sa.Column("source_key", sa.Text(), primary_key=True),
        sa.Column("snapshot", JSONB(), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("attempted_at", sa.DateTime(timezone=True), nullable=False),
    )


def downgrade() -> None:
    """Drop the table; older code rebuilds its file snapshot on first read."""
    op.drop_table("harness_registry_snapshots")
