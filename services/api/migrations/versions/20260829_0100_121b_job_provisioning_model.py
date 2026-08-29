"""121b: per-job provisioning model (STANDARD/SPOT) for the GCP Batch lane.

Revision ID: 121b1c2d3e4f
Revises: 153c1b2c3d4e
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "121b1c2d3e4f"
down_revision: str | None = "153c1b2c3d4e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("job_submissions", sa.Column("sandbox_provisioning_model", sa.Text()))


def downgrade() -> None:
    op.drop_column("job_submissions", "sandbox_provisioning_model")
