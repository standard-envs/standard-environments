"""Store on each board configuration the task versions and runs its samples cover.

A row's errored attempts count on the versions and runs any row of the board sampled. A
follow rebuilds one row, so it reads the others' coverage from here.

Revision ID: 7e2c9b41d5a3
Revises: 3b8e5d1f9a27
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "7e2c9b41d5a3"
down_revision: str | None = "3b8e5d1f9a27"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Add the nullable column; each row's next build fills it."""
    op.add_column("analyze_board_configs", sa.Column("sampled", JSONB, nullable=True))


def downgrade() -> None:
    """Drop the column; a rebuild derives it again."""
    op.drop_column("analyze_board_configs", "sampled")
