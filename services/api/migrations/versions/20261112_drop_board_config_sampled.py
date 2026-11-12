"""Drop the coverage columns of a stored board configuration.

Only the follow workflow read them, to rebuild one row beside rows it left alone. A
build under a score mark reads the whole page, so nothing reads them now.

Revision ID: 5d1a7c3e9b42
Revises: c4e8a1f2b7d3
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY

revision: str = "5d1a7c3e9b42"
down_revision: str | None = "c4e8a1f2b7d3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

#: Parallel arrays of (task, version) pairs, and the runs; a version may be null.
COLUMNS = (
    ("sampled_tasks", sa.Uuid()),
    ("sampled_versions", sa.Integer()),
    ("sampled_runs", sa.Uuid()),
)


def upgrade() -> None:
    """Drop the three columns."""
    for name, _ in COLUMNS:
        op.drop_column("analyze_board_configs", name)


def downgrade() -> None:
    """Add the nullable columns back; a build of the older release fills them."""
    for name, kind in COLUMNS:
        op.add_column("analyze_board_configs", sa.Column(name, ARRAY(kind)))
