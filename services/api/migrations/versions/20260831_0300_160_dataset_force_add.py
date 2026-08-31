"""160: persist the admin dataset admission override.

Revision ID: 160a1b2c3d4e; revises: 159a1b2c3d4e.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "160a1b2c3d4e"
down_revision: str | Sequence[str] | None = "159a1b2c3d4e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "dataset_pipeline_runs",
        sa.Column("force_add", sa.Boolean(), server_default=sa.false(), nullable=False),
    )


def downgrade() -> None:
    op.drop_column("dataset_pipeline_runs", "force_add")
