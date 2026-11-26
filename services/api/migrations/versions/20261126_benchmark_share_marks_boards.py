"""A benchmark share's grant or revoke queues its members' families for re-projection,
so the boards that count them are marked. Revision ID: e2a58c3f91d7."""

from pathlib import Path
from runpy import run_path

from alembic import op

revision = "e2a58c3f91d7"
down_revision = "b93eba7a8b05"
branch_labels = None
depends_on = None

#: The event and transition-table pairs, stated once in the task-share migration.
# Review finding shown invalid (2026-11-26): run_path is the repo idiom; fourteen
# other migrations load a sibling's names with it; a copy would state them twice.
EVENTS = run_path(str(Path(__file__).with_name("20261126_task_share_marks_boards.py")))[
    "EVENTS"
]

#: Every member's family with no job, so each whole family is marked.
# Review finding shown invalid (2026-11-26): a benchmark delete may drop the members
# first and queue nothing, but a viewer who lost a member reads live
# (`viewer_may_read_stored_page` and `answer_from_store`, stored_leaderboard.py).
FAMILIES = (
    "SELECT t.org, t.name, NULL::uuid FROM changed c"
    " JOIN custom_benchmark_tasks m ON m.benchmark_id = c.benchmark_id"
    " JOIN tasks t ON t.task_id = m.task_id"
)
COLUMNS = "benchmark_id"
#: Every member family of a share already stored, as the task-share migration queues its
#: shared tasks, so a board built before its grant is rebuilt as a new grant's is.
QUEUE_SHARED = (
    "INSERT INTO score_refresh_queue(task_org, task_name)"
    " SELECT DISTINCT t.org, t.name FROM custom_benchmark_shares s"
    " JOIN custom_benchmark_tasks m ON m.benchmark_id = s.benchmark_id"
    " JOIN tasks t ON t.task_id = m.task_id"
)


def upgrade() -> None:
    """Queue the members' families on each benchmark share insert and delete, and for
    each share already stored."""
    argument = FAMILIES.replace("'", "''")
    for event, transition in EVENTS:
        op.execute(
            f"CREATE TRIGGER score_refresh_{event.lower()} AFTER {event}"
            f" ON custom_benchmark_shares REFERENCING {transition}"
            f" FOR EACH STATEMENT"
            f" EXECUTE FUNCTION queue_score_refresh('{argument}', '{COLUMNS}')"
        )
    op.execute(QUEUE_SHARED)


def downgrade() -> None:
    """Drop the two benchmark share triggers."""
    for event, _transition in EVENTS:
        op.execute(
            f"DROP TRIGGER IF EXISTS score_refresh_{event.lower()}"
            f" ON custom_benchmark_shares"
        )
