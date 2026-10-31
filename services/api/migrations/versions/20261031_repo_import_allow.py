"""Imports keep the `[scan] allow` globs of the manifest they read.

Revision ID: e41c7d2a9b03
Revises: b3e8f17a4d26
Create Date: 2026-10-31
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "e41c7d2a9b03"
down_revision: str | Sequence[str] | None = "b3e8f17a4d26"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Every existing import read with no globs."""
    op.add_column(
        "repo_imports",
        sa.Column("allow_globs", JSONB(), nullable=False, server_default="[]"),
    )


def downgrade() -> None:
    """Drop the column; a running import falls back to no globs."""
    op.drop_column("repo_imports", "allow_globs")
