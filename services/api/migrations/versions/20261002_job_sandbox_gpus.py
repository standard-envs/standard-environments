"""A gcpbatch job records the GPUs each phase of its task declares.
Revision ID: 3b8d5f2a0c6e. Revises: 3b8d5e2f7a10."""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY

revision: str = "3b8d5f2a0c6e"
down_revision: str | None = "3b8d5e2f7a10"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Add `job_sandbox_gpus`; existing jobs declared none."""
    op.create_table(
        "job_sandbox_gpus",
        sa.Column(
            "job_id",
            sa.Uuid(),
            sa.ForeignKey("job_submissions.job_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("phase", sa.Text(), primary_key=True),
        sa.Column("count", sa.Integer(), nullable=False),
        sa.Column(
            "gpu_types", ARRAY(sa.Text()), nullable=False, server_default="{}"
        ),
    )


def downgrade() -> None:
    """Drop the table; GPU jobs then place like CPU jobs."""
    op.drop_table("job_sandbox_gpus")
