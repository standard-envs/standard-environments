"""Store each stored leaderboard page's keys, matched against a viewer's stored list.

Revision ID: f4b8d2e6a371.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "f4b8d2e6a371"
down_revision: str | Sequence[str] | None = "e3a9c7d1f254"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

#: The rows a board row owns, each dropped with it by the one delete trigger.
OWNED = (
    "analyze_board_parts",
    "analyze_board_cells",
    "analyze_board_trials",
    "analyze_board_configs",
    "analyze_board_keys",
)


def _drop(tables: Sequence[str]) -> str:
    """The delete trigger's function: a deleted board row's rows of *tables* go too."""
    deletes = "\n".join(
        f"  DELETE FROM {table} o USING gone WHERE o.board_id = gone.board_id;"
        for table in tables
    )
    return (
        "CREATE OR REPLACE FUNCTION analyze_board_parts_drop() RETURNS trigger\n"
        f"LANGUAGE plpgsql AS $$\nBEGIN\n{deletes}\n  RETURN NULL;\nEND $$"
    )


def upgrade() -> None:
    """Create `analyze_page_keys`, empty (worker start writes every page's keys), and
    make a board row's delete drop its page keys too."""
    op.create_table(
        "analyze_page_keys",
        sa.Column("board_id", sa.Uuid(), primary_key=True),
        sa.Column("page_id", sa.Uuid(), primary_key=True),
        sa.Column("key", sa.Text(), primary_key=True),
    )
    op.execute(_drop((*OWNED, "analyze_page_keys")))


def downgrade() -> None:
    """Drop `analyze_page_keys` and its line of the delete trigger."""
    op.execute(_drop(OWNED))
    op.drop_table("analyze_page_keys")
