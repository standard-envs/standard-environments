"""A dataset's rounds header build sends `leaderboard:<dataset id>`, as a page does.

`live_leaderboard_built()` found a cleared mark's owner only in the four stored-page
tables, so a dataset with no saved group sent nothing when its header built.

Revises: e59b6c2a174d
"""

from alembic import op

revision = "9d947f4c332d"
down_revision = "e59b6c2a174d"
branch_labels = None
depends_on = None

#: The stored-page tables `d34b2c464a82` looked owners up in.
PAGE_TABLES = (
    ("analyze_group_stats", "benchmark_id"),
    ("analyze_dataset_stats", "dataset_id"),
    ("analyze_model_stats", "benchmark_id"),
    ("analyze_dataset_model_stats", "dataset_id"),
)
#: The rounds header table this revision adds to that lookup.
HEADER_TABLE = ("stored_dataset_rounds", "dataset_id")


def _built_function(tables: tuple[tuple[str, str], ...]) -> str:
    """`live_leaderboard_built()` looking a cleared mark's board up in *tables*."""
    lookups = "\n".join(
        f"    IF board_owner IS NULL THEN SELECT {column} INTO board_owner FROM {table}"
        " WHERE board_id = OLD.board_id; END IF;"
        for table, column in tables
    )
    return f"""
CREATE OR REPLACE FUNCTION live_leaderboard_built()
RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE board_owner uuid;
BEGIN
{lookups}
    IF board_owner IS NOT NULL THEN
        PERFORM pg_notify('ge_live_changes', 'leaderboard:' || board_owner);
    END IF;
    RETURN NULL;
END;
$$;
"""


def upgrade() -> None:
    """Look the header up too, and wake the owner when its header row is deleted."""
    op.execute(_built_function((*PAGE_TABLES, HEADER_TABLE)))
    # Review findings shown invalid: `live_leaderboard_dataset_id()` comes from ancestor
    # `20261107_live_leaderboard_pages` and the header table from ancestor
    # `20261123_stored_dataset_rounds` (86641f090fe7), so Alembic applies both first,
    # and CREATE TRIGGER would fail by name on every migrated database without either.
    op.execute(
        f"""CREATE TRIGGER live_leaderboard_gone AFTER DELETE ON {HEADER_TABLE[0]}
            FOR EACH ROW EXECUTE FUNCTION live_leaderboard_{HEADER_TABLE[1]}()"""
    )


def downgrade() -> None:
    """Drop the header's trigger and look the owner up in the page tables only."""
    op.execute(f"DROP TRIGGER live_leaderboard_gone ON {HEADER_TABLE[0]}")
    op.execute(_built_function(PAGE_TABLES))
