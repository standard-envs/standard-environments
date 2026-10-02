"""A gcpbatch job records the GPUs its task declares, per phase.
Revision ID: 3b8d5f2a0c6e. Revises: 2a7c4e1f9b3d."""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "3b8d5f2a0c6e"
down_revision: str | None = "2a7c4e1f9b3d"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Add the nullable `sandbox_gpus` column; existing jobs declared none."""
    op.add_column("job_submissions", sa.Column("sandbox_gpus", JSONB(), nullable=True))


def downgrade() -> None:
    """Drop the column; GPU jobs then place like CPU jobs."""
    op.drop_column("job_submissions", "sandbox_gpus")
