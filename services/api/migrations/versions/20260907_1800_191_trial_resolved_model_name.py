"""191: record the model the CLI actually ran, alongside the requested alias.

Revision ID: 191a1b2c3d4e
Revises: fc9ae19ee813
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "191a1b2c3d4e"
down_revision: str | Sequence[str] | None = "fc9ae19ee813"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "trials",
        sa.Column("resolved_model_name", sa.Text(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("trials", "resolved_model_name")
