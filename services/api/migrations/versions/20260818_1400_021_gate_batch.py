"""021: require explicit authorization before gate oracle chaining.

Revision ID: 021a1b2c3d4e
Revises: 016a1b2c3d4e
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "021a1b2c3d4e"
down_revision: str | None = "016a1b2c3d4e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "validity_gate_runs",
        sa.Column(
            "oracle_authorized",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
    )


def downgrade() -> None:
    op.drop_column("validity_gate_runs", "oracle_authorized")
