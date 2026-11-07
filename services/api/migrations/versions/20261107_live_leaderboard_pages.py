"""Live leaderboard pages: storing or deleting a page sends `leaderboard:<owner id>`.

A page answered Building waits on it, so a viewer Zero does not serve the stored row
leaves Building when the build lands, or deletes the row because it stores nothing.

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


def upgrade() -> None:
    """One notify function per owner column, two triggers per table; no row changes."""
    for column in sorted({column for _, column in PAGE_TABLES}):
        op.execute(
            f"""
CREATE FUNCTION live_leaderboard_{column}() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    PERFORM pg_notify('ge_live_changes', 'leaderboard:' ||
        CASE WHEN TG_OP = 'DELETE' THEN OLD.{column} ELSE NEW.{column} END);
    RETURN NULL;
END;
$$;
"""
        )
    for table, column in PAGE_TABLES:
        op.execute(
            f"""CREATE TRIGGER live_leaderboard_page AFTER INSERT OR UPDATE OF page
                ON {table} FOR EACH ROW WHEN (NEW.page IS NOT NULL)
                EXECUTE FUNCTION live_leaderboard_{column}()"""
        )
        # A build that stores nothing (unavailable tasks or runs, no active owner)
        # deletes the row; a page waiting on the build hears that too.
        op.execute(
            f"""CREATE TRIGGER live_leaderboard_gone AFTER DELETE ON {table}
                FOR EACH ROW EXECUTE FUNCTION live_leaderboard_{column}()"""
        )


def downgrade() -> None:
    """Drop the triggers, then their functions."""
    for table, _ in PAGE_TABLES:
        op.execute(f"DROP TRIGGER live_leaderboard_gone ON {table}")
        op.execute(f"DROP TRIGGER live_leaderboard_page ON {table}")
    for column in sorted({column for _, column in PAGE_TABLES}):
        op.execute(f"DROP FUNCTION live_leaderboard_{column}()")
