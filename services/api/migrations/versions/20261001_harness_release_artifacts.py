"""Each harness release records the linux build the main VM lists from.
Revision ID: 2a7c4e1f9b3d. Revises: 1d9e2f3a4b5c."""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "2a7c4e1f9b3d"
down_revision: str | None = "1d9e2f3a4b5c"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Add the nullable `artifact` column; the next sync fills existing rows."""
    op.add_column("harness_releases", sa.Column("artifact", JSONB(), nullable=True))


def downgrade() -> None:
    """Drop the column; releases keep their versions and timestamps."""
    op.drop_column("harness_releases", "artifact")
