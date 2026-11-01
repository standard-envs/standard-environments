"""Leaderboard evidence now times every attempt, including one outside a complete round,
so each stored page that holds such an attempt without its time is marked for the app's
own rebuild. Revision ID: 7c3e5a1f9b24."""

from alembic import op

revision = "7c3e5a1f9b24"
down_revision = "b6d40e7f3a19"
branch_labels = None
depends_on = None

#: A stored page holding an in-progress attempt that has no completion time.
UNTIMED = (
    "(jsonb_path_exists({page}, '$.items[*].evidence[*] ?"
    " (@.included == false && @.completion_seconds == null)')"
    " OR jsonb_path_exists({page}, '$.incomplete[*].evidence[*] ?"
    " (@.included == false && @.completion_seconds == null)'))"
)
#: A data mark keeps serving the page and its next read starts the rebuild; an existing
#: definition mark keeps its reason, as `analyze_parts.mark_boards` does.
# Review (ee94b349b4, upsert hitting one board twice): `StoredBoard.board_id` is unique
# per stored row, so this SELECT yields each board once and the upsert touches each
# mark once; production on 2026-11-01 held 14 rows on 14 boards.
MARK_STORED_PAGES = f"""
INSERT INTO analyze_board_parts (board_id, part, digest, value)
SELECT board_id, '["stale"]', clock_timestamp()::text, '{{"why": "data"}}'::jsonb
FROM analyze_group_stats
WHERE page IS NOT NULL AND {UNTIMED.format(page="page")}
ON CONFLICT (board_id, part) DO UPDATE SET digest = EXCLUDED.digest
"""
#: A dirty shared model-group setup reads live, and its next read starts the rebuild.
DIRTY_MODEL_PAGES = f"""
UPDATE leaderboard_model_settings SET dirty = true
WHERE aggregate_page IS NOT NULL AND {UNTIMED.format(page="aggregate_page")}
"""


def upgrade() -> None:
    """Mark every stored leaderboard page missing an in-progress attempt's time."""
    op.execute(MARK_STORED_PAGES)
    op.execute(DIRTY_MODEL_PAGES)


def downgrade() -> None:
    """The marks only ask for a rebuild the older code also accepts; nothing to undo."""
