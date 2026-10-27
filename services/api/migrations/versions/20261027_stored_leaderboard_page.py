"""Store each leaderboard group partition's ranked page beside its Analyze board, and
make a stored page's write dirty the benchmark's comparison documents."""

from pathlib import Path
from runpy import run_path

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY, JSONB

revision = "e7a3c58d1b94"
down_revision = "98edd63ee752"
branch_labels = None
depends_on = None

STORED = "analyze_group_stats"
# Bookkeeping writes dirty a document without erasing it: a refresh deletes then
# re-inserts a group's rows, and the queue is already such a source.
BOOKKEEPING = ("score_refresh_queue", STORED)
EVENTS = {
    "INSERT": "NEW TABLE AS new_comparison_rows",
    "UPDATE": "OLD TABLE AS old_comparison_rows NEW TABLE AS new_comparison_rows",
    "DELETE": "OLD TABLE AS old_comparison_rows",
}
# The tables the activation barrier locks besides the base sources.
EARLIER = ("trial_outcomes", "score_refresh_queue")


def _comparison_reads() -> dict:
    """The comparison-read migration's trigger helpers and source list."""
    return run_path(str(Path(__file__).with_name("20261019_comparison_reads.py")))


def _invalidate(comparison: dict, erased_except: tuple[str, ...]) -> str:
    """The comparison-read trigger function that erases a DELETE's documents except
    those of the named bookkeeping tables."""
    sql = comparison["INVALIDATE"].replace(
        "CREATE FUNCTION", "CREATE OR REPLACE FUNCTION"
    )
    plain = "USING TG_OP = 'DELETE';"
    if sql.count(plain) != 1:
        raise RuntimeError("dirty_comparison_reads no longer has one DELETE erase rule")
    names = ",".join(f"'{table}'" for table in erased_except)
    return sql.replace(
        plain, f"USING TG_OP = 'DELETE' AND TG_TABLE_NAME NOT IN ({names});"
    )


def upgrade() -> None:
    """Add the page columns and dirty comparison documents when a stored page changes."""
    op.add_column(STORED, sa.Column("page", JSONB(), nullable=True))
    op.add_column(STORED, sa.Column("task_ids", ARRAY(sa.Uuid()), nullable=True))
    comparison = _comparison_reads()
    op.execute(_invalidate(comparison, BOOKKEEPING))
    fields = comparison["transition_fields"](("benchmark_id",)).replace("'", "''")
    for event, transition in EVENTS.items():
        op.execute(
            f"CREATE TRIGGER comparison_read_dirty_{event.lower()} AFTER {event} "
            f"ON {STORED} REFERENCING {transition} FOR EACH STATEMENT "
            f"EXECUTE FUNCTION dirty_comparison_reads('{fields}')"
        )
    op.execute(
        comparison["_activation_sql"]((*comparison["SOURCES"], *EARLIER, STORED))
    )


def downgrade() -> None:
    """Drop the triggers, restore the earlier erase rule and activation, drop the columns."""
    comparison = _comparison_reads()
    for event in EVENTS:
        op.execute(f"DROP TRIGGER comparison_read_dirty_{event.lower()} ON {STORED}")
    op.execute(_invalidate(comparison, BOOKKEEPING[:1]))
    op.execute(comparison["_activation_sql"]((*comparison["SOURCES"], *EARLIER)))
    op.drop_column(STORED, "task_ids")
    op.drop_column(STORED, "page")
