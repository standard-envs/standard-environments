"""A benchmark's publish queues its members' families for the drain, so the boards that
count them are marked. Revision ID: 4562dbcff2e7."""

from pathlib import Path
from runpy import run_path

from alembic import op

revision = "4562dbcff2e7"
down_revision = "e2a58c3f91d7"
branch_labels = None
depends_on = None

_DEFER = run_path(str(Path(__file__).with_name("20261106_score_insert_rows_defer.py")))
#: `queue_score_refresh()` as the 20261106 revision left it, restored on downgrade.
CURRENT = _DEFER["_with_insert_flag"](_DEFER["_queue_function"]())
#: The same function, except an optional third trigger argument sets `queued_by_insert`.
ADDED = CURRENT.replace(
    "TG_ARGV[0], TG_OP = 'INSERT');",
    "TG_ARGV[0], COALESCE(TG_ARGV[2]::boolean, TG_OP = 'INSERT'));",
)
# Review finding answered (2026-11-26): an unpublish queues nothing for dataset groups
# either, so a creator's stored board can outlast their member access until the next
# mark; `_checked_dataset` still runs `authorize_trial_set`, so no unreadable trial is
# served, as the dataset-group sentence in okf/architectures/analyze-board.md states.
#: Each member's family when the benchmark turns public; an unpublish queues nothing,
#: since the stored page's `viewer_may_read_stored_page` check covers it.
PUBLISHED = (
    "SELECT t.org, t.name, NULL::uuid FROM new_score_rows n"
    " JOIN old_score_rows o ON o.benchmark_id = n.benchmark_id"
    " JOIN custom_benchmark_tasks m ON m.benchmark_id = n.benchmark_id"
    " JOIN tasks t ON t.task_id = m.task_id"
    " WHERE n.visibility = 'public' AND o.visibility <> 'public'"
)
COLUMNS = "visibility"
#: Every member family of a benchmark public now, a one-time repair for boards a past
#: publish left stale; these rows also remove nothing and wait for the drain.
QUEUE_PUBLIC = (
    "INSERT INTO score_refresh_queue(task_org, task_name, queued_by_insert)"
    " SELECT DISTINCT t.org, t.name, true FROM custom_benchmarks b"
    " JOIN custom_benchmark_tasks m ON m.benchmark_id = b.benchmark_id"
    " JOIN tasks t ON t.task_id = m.task_id"
    " WHERE b.visibility = 'public' AND b.archived_at IS NULL"
    " AND b.deletion_started_at IS NULL"
)


# Review finding shown invalid (2026-11-26): a roundtrip test like the share
# revision's adds nothing a consequence test misses, since W1 fails without this
# trigger and the backfill test fails at the stored-vs-live compare when QUEUE_PUBLIC
# selects nothing (test_benchmark_publish_*.py).
def upgrade() -> None:
    """Let a trigger mark its rows as only added, queue the members' families on each
    publish as such rows, and queue every benchmark public now."""
    if ADDED == CURRENT:
        raise RuntimeError("queue_score_refresh() no longer matches its 20261106 text")
    op.execute(ADDED)
    argument = PUBLISHED.replace("'", "''")
    op.execute(
        "CREATE TRIGGER score_refresh_update AFTER UPDATE ON custom_benchmarks"
        " REFERENCING OLD TABLE AS old_score_rows NEW TABLE AS new_score_rows"
        " FOR EACH STATEMENT"
        f" EXECUTE FUNCTION queue_score_refresh('{argument}', '{COLUMNS}', 'true')"
    )
    op.execute(QUEUE_PUBLIC)


def downgrade() -> None:
    """Drop the benchmark update trigger and restore the 20261106 function."""
    op.execute("DROP TRIGGER IF EXISTS score_refresh_update ON custom_benchmarks")
    op.execute(CURRENT)
