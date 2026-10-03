"""SN-U7b: a finished trial's transcript re-fold, kept as one row per trial.
Revision ID: 3b8d5f2a6c1e. Revises: 2b8d5f2a0c4e."""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "3b8d5f2a6c1e"
down_revision: str | None = "2b8d5f2a0c4e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Create the table; existing trials are projected on their first view."""
    op.create_table(
        "trial_transcript_projections",
        sa.Column(
            "trial_id",
            sa.Uuid(),
            sa.ForeignKey("trials.trial_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("document", JSONB(), nullable=True),
        sa.Column(
            "projected_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
    )


def downgrade() -> None:
    """Drop the table; projections are recomputed from the stored transcripts."""
    op.drop_table("trial_transcript_projections")
