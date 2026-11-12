"""Drop the coverage columns of a stored board configuration.

Only the follow workflow read them, to rebuild one row beside rows it left alone. A
build under a score mark reads the whole page, so nothing reads them now.

Review (drop them a release later) is the owner's call, made 2026-09-24: a change ships
its column drops. Between this migration and its deploy the older worker's board
rebuilds fail and keep their marks; the downgrade's empty columns are the "no coverage
stored" case that release already rebuilds whole.

Revision ID: 5d1a7c3e9b42
Revises: 9c4e7a2d5f18
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY

revision: str = "5d1a7c3e9b42"
down_revision: str | None = "9c4e7a2d5f18"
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
