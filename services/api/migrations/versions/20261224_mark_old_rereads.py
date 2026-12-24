"""Mark the trace re-reads queued before #4626 as `drain_only`: without the mark each
is drained as the end of its run and asks for every board the run touched."""

from collections.abc import Sequence

from alembic import op

revision: str = "e7b30c5d92f1"
down_revision: str | None = "b64e1f9a27d3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

#: Re-reads began to queue rows at 02:03Z on 24 Dec (#4597) and carried the mark from
#: 07:07Z, so a row from between, whose job was over before, ended no run.
#: Review (mark only `queued_by_insert` rows) does not hold: a re-read updates its saved
#: row, so its queue row says false. Any other change marked here is still scored.
MARK = """
UPDATE score_refresh_queue SET drain_only = true WHERE queue_id IN (
    SELECT q.queue_id
    FROM score_refresh_queue q JOIN job_submissions j ON j.job_id = q.job_id
    WHERE NOT q.drain_only
        AND q.queued_at >= '2026-12-24 02:03:00+00'
        AND q.queued_at < '2026-12-24 07:07:00+00'
        AND j.finished_at < '2026-12-24 02:03:00+00'
    ORDER BY q.queue_id
    FOR UPDATE OF q SKIP LOCKED
)
"""

#: The asks `reader_change_score_refresh_queue_update` wrote for those rows. No reader
#: reads `drain_only`, so routing them would rebuild every benchmark for nothing.
FORGET = """
DELETE FROM reader_change_asks
WHERE source = 'score_refresh_queue' AND xmin = pg_current_xact_id()::xid
"""


def upgrade() -> None:
    """Mark the old rows, leaving out the family a drain holds, which waits minutes."""
    connection = op.get_bind()
    # Review (revisit the rows a drain holds) does not hold: a drain locks one family at
    # a time, for minutes, and a migration waits 2 s, so a wait would fail the release.
    # A family left out asks for its run's boards once more, as before.
    # bounded: 12,333 rows on production (2026-12-24 10:19Z), each still scored
    marked = connection.exec_driver_sql(MARK).rowcount
    # bounded: this transaction's own asks, one per row marked above
    forgotten = connection.exec_driver_sql(FORGET).rowcount
    print(f"old re-reads marked={marked} asks_dropped={forgotten}", flush=True)


def downgrade() -> None:
    """Keep the marks: every release since #4626 writes and reads them, and taking one
    away would only end a finished run again."""
