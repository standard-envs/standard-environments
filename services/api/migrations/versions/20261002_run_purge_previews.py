"""Q-SN4: purge previews as rows instead of a per-process dict, so any replica
honours a token. Revision ID: 6e2a8c5d9f4b. Revises: 5d1f7b4c8e3a."""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY

revision: str = "6e2a8c5d9f4b"
down_revision: str | None = "5d1f7b4c8e3a"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Create the table; a preview minted before the deploy must be taken again."""
    op.create_table(
        "run_purge_previews",
        sa.Column("token_sha256", sa.Text(), primary_key=True),
        sa.Column("statuses", ARRAY(sa.Text()), nullable=False),
        sa.Column("lanes", ARRAY(sa.Text()), nullable=True),
        sa.Column("older_than_days", sa.Integer(), nullable=False),
        sa.Column("job_ids", ARRAY(sa.Uuid()), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
    )


def downgrade() -> None:
    """Drop the table; older code keeps previews in its process again."""
    op.drop_table("run_purge_previews")
