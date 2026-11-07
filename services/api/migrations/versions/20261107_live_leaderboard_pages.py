"""Live leaderboard pages: a finished page build sends `leaderboard:<owner id>`.

A page answered Building waits on it, so a viewer Zero does not serve the stored row
leaves Building when the build clears the board's mark, or deletes the row because it
stores nothing.

Revises: 5cf673671c48
"""

from alembic import op

revision = "d34b2c464a82"
down_revision = "5cf673671c48"
branch_labels = None
depends_on = None

#: Each stored-page table and the column naming the benchmark or dataset it ranks.
PAGE_TABLES = (
    ("analyze_group_stats", "benchmark_id"),
    ("analyze_dataset_stats", "dataset_id"),
    ("analyze_model_stats", "benchmark_id"),
    ("analyze_dataset_model_stats", "dataset_id"),
)


#: The part `analyze_parts.mark_boards` writes and a finished build deletes (`MARK`).
MARK_PART = '["stale"]'


def upgrade() -> None:
    """A wake when a board's mark clears or a page row is deleted; no row changes."""
    lookups = "\n".join(
        f"    IF board_owner IS NULL THEN SELECT {column} INTO board_owner FROM {table}"
        " WHERE board_id = OLD.board_id; END IF;"
        for table, column in PAGE_TABLES
    )
    op.execute(
        f"""
CREATE FUNCTION live_leaderboard_built() RETURNS trigger LANGUAGE plpgsql AS $$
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
    )
    # A build clears the mark in the commit that stores its page, even an unchanged one.
    op.execute(
        f"""CREATE TRIGGER live_leaderboard_built AFTER DELETE ON analyze_board_parts
            FOR EACH ROW WHEN (OLD.part = '{MARK_PART}')
            EXECUTE FUNCTION live_leaderboard_built()"""
    )
    for column in sorted({column for _, column in PAGE_TABLES}):
        op.execute(
            f"""
CREATE FUNCTION live_leaderboard_{column}() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    PERFORM pg_notify('ge_live_changes', 'leaderboard:' || OLD.{column});
    RETURN NULL;
END;
$$;
"""
        )
    for table, column in PAGE_TABLES:
        # A build that stores nothing (unavailable tasks or runs, no active owner)
        # deletes the row, and its parts with it, so the mark's trigger finds no owner.
        op.execute(
            f"""CREATE TRIGGER live_leaderboard_gone AFTER DELETE ON {table}
                FOR EACH ROW EXECUTE FUNCTION live_leaderboard_{column}()"""
        )


def downgrade() -> None:
    """Drop the triggers, then their functions."""
    op.execute("DROP TRIGGER live_leaderboard_built ON analyze_board_parts")
    op.execute("DROP FUNCTION live_leaderboard_built()")
    for table, _ in PAGE_TABLES:
        op.execute(f"DROP TRIGGER live_leaderboard_gone ON {table}")
    for column in sorted({column for _, column in PAGE_TABLES}):
        op.execute(f"DROP FUNCTION live_leaderboard_{column}()")
