"""A benchmark's publish or unpublish queues its members' families for re-projection, so
the boards that count them are marked. Revision ID: 4562dbcff2e7."""

from pathlib import Path
from runpy import run_path

from alembic import op

revision = "4562dbcff2e7"
down_revision = "e2a58c3f91d7"
branch_labels = None
depends_on = None

#: Every member's family with no job, stated once in the benchmark-share migration.
FAMILIES = run_path(
    str(Path(__file__).with_name("20261126_benchmark_share_marks_boards.py"))
)["FAMILIES"]
#: Only a publish or unpublish moves `visibility`; an archive or delete only closes a
#: publication, which the stored page's `viewer_may_read_stored_page` check covers.
COLUMNS = "benchmark_id, visibility"
#: Every member family of a benchmark public now, a one-time repair for boards a past
#: publish left stale; a past unpublish leaves no stored trace to queue from.
QUEUE_PUBLIC = (
    "INSERT INTO score_refresh_queue(task_org, task_name)"
    " SELECT DISTINCT t.org, t.name FROM custom_benchmarks b"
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
    """Queue the members' families when a benchmark's visibility changes, and for every
    benchmark public now."""
    argument = FAMILIES.replace("'", "''")
    op.execute(
        "CREATE TRIGGER score_refresh_update AFTER UPDATE ON custom_benchmarks"
        " REFERENCING OLD TABLE AS old_score_rows NEW TABLE AS new_score_rows"
        " FOR EACH STATEMENT"
        f" EXECUTE FUNCTION queue_score_refresh('{argument}', '{COLUMNS}')"
    )
    op.execute(QUEUE_PUBLIC)


def downgrade() -> None:
    """Drop the benchmark update trigger."""
    op.execute("DROP TRIGGER IF EXISTS score_refresh_update ON custom_benchmarks")
