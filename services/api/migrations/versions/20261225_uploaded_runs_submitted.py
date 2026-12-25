"""Submit each run uploaded with a task at its upload: the importer stored its start,
which said it had waited 0 ms (STA-1589). Revision ID: 9d27f5b8c3e4."""

from collections.abc import Sequence

from alembic import op

revision: str = "9d27f5b8c3e4"
down_revision: str | None = "c4a7e19d35f2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

#: A trial is stored in its upload's own transaction, so its time is the upload's.
#: Of two regrades of a run the one submitted later counts, so 1 us keeps their order.
SUBMIT = """
UPDATE job_submissions j SET submitted_at = upload.submitted_at FROM (
    SELECT s.job_id, t.ingested_at + interval '1 microsecond' * (row_number() OVER (
        PARTITION BY t.ingested_at ORDER BY s.started_at, s.job_id
    ) - 1) AS submitted_at
    FROM job_submissions s JOIN trials t ON t.job_id = s.job_id
    WHERE s.imported_history IS NOT NULL AND s.submitted_at = s.started_at
) upload
WHERE upload.job_id = j.job_id
"""

#: Every upload's list row, not only those moved: one stored before the version was read
#: from the upload still names the version it was pushed with.
ASK = """
INSERT INTO run_list_asks (job_id)
SELECT job_id FROM job_submissions WHERE imported_history IS NOT NULL
ON CONFLICT DO NOTHING
"""


def upgrade() -> None:
    """Move the uploads still submitted at their start, then ask for the list rows."""
    connection = op.get_bind()
    # bounded: the team uploads stored before this release, none on a second run
    moved = connection.exec_driver_sql(SUBMIT).rowcount
    # bounded: one ask per team upload
    asked = connection.exec_driver_sql(ASK).rowcount
    print(f"uploaded runs moved={moved} list_rows_asked={asked}", flush=True)


def downgrade() -> None:
    """Put the start back, the value every release before this one stored."""
    # bounded: the team uploads that recorded a start
    op.execute(
        "UPDATE job_submissions SET submitted_at = started_at "
        "WHERE imported_history IS NOT NULL AND started_at IS NOT NULL"
    )
