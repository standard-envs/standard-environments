"""A task share's grant or revoke queues the shared task's family for re-projection, so
the boards that count it are marked. Revision ID: b93eba7a8b05."""

from alembic import op

revision = "b93eba7a8b05"
down_revision = "7d41c0e9a5b3"
branch_labels = None
depends_on = None

# Review (2026-11-26) kept: 20261022's `_source_triggers` makes INSERT, UPDATE and
# DELETE triggers for every table, and 20261027 writes its skill2env_task_origins
# triggers by hand the same way, so this table's two events are written here.

#: The shared version's family with no job, so the whole family is marked.
FAMILIES = (
    "SELECT t.org, t.name, NULL::uuid FROM changed c"
    " JOIN tasks t ON t.task_id = c.task_id"
)
COLUMNS = "task_id"
#: Every family a share already names, queued as 20261027's `QUEUE_FAMILIES` queues the
#: scored ones, so a board built before its grant is rebuilt as a new grant's is.
QUEUE_SHARED = (
    "INSERT INTO score_refresh_queue(task_org, task_name)"
    " SELECT DISTINCT t.org, t.name FROM task_shares s"
    " JOIN tasks t ON t.task_id = s.task_id"
)

# Review (CWE-200, a share change flips a public board's `scores_updating`) does not
# hold: a `tasks` insert or delete of any version, private too, already queues the same
# jobless family (20261022:61-65), and the flag names no task, owner or share.

# A share that changes no access still queues its family (review 2026-11-26, accepted):
# a visibility filter would copy `SHARE_SCOPED` (`ge_core/models/task.py`) into this SQL
# and go stale when it gains a value, and a rebuild that finds the same numbers moves no
# stamp (`test_analyze_board_marks.py:746`).

# The two triggers also mark dataset boards: a share decides whether a custom group's
# creator reads every member (`test_share_grant_dataset_board.py`).

#: No UPDATE trigger: a repeat grant sets only `can_edit` and `granted_by`, and no
#: viewer's read of a stored page depends on either.
EVENTS = (
    ("INSERT", "NEW TABLE AS new_score_rows"),
    ("DELETE", "OLD TABLE AS old_score_rows"),
)


def upgrade() -> None:
    """Queue the shared task's family on each share insert and delete, and for each
    share already stored."""
    argument = FAMILIES.replace("'", "''")
    for event, transition in EVENTS:
        op.execute(
            f"CREATE TRIGGER score_refresh_{event.lower()} AFTER {event}"
            f" ON task_shares REFERENCING {transition} FOR EACH STATEMENT"
            f" EXECUTE FUNCTION queue_score_refresh('{argument}', '{COLUMNS}')"
        )
    op.execute(QUEUE_SHARED)


def downgrade() -> None:
    """Drop the two share triggers."""
    for event, _transition in EVENTS:
        op.execute(
            f"DROP TRIGGER IF EXISTS score_refresh_{event.lower()} ON task_shares"
        )
