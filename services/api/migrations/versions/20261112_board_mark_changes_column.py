"""Keep a board mark's gathered score changes out of its published value.

A score mark listed what each job changed, with configuration digests, in the part's
`value`, which Zero publishes to every reader of the board. A run on a public dataset's
task that those readers may not see put its digest there. The new `changes` column is
not in Zero's publication (`services/zero/publication.json`).

A standing mark keeps its value: the release running until the deploy reads
`value["changes"]`, and the one after it reads both places and moves them on write.

Revision ID: 3b8f6d2a9e71
Revises: 5d1a7c3e9b42
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "3b8f6d2a9e71"
down_revision: str | None = "5d1a7c3e9b42"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Add the column; standing marks keep the value the running release reads."""
    op.add_column("analyze_board_parts", sa.Column("changes", JSONB))


def downgrade() -> None:
    """Put each mark's changes back in the value the older release reads, then drop it."""
    op.execute(
        "UPDATE analyze_board_parts SET value = jsonb_set(value, '{changes}',"
        " changes || coalesce(value->'changes', '[]'::jsonb)) WHERE changes IS NOT NULL"
    )
    op.drop_column("analyze_board_parts", "changes")
