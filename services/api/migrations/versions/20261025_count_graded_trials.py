"""A graded trial counts whatever its siblings in the job did, so every family's
stored scores are queued for the start-up pass. Revision ID: c4f1a8e93b27."""

from alembic import op

revision = "c4f1a8e93b27"
down_revision = "d8e2a61f4c97"
branch_labels = None
depends_on = None

# Every family a harbor run touched, by the task it ran or a trial it recorded.
QUEUE_EVERY_FAMILY = (
    "INSERT INTO score_refresh_queue(task_org, task_name) "
    "SELECT t.org, t.name FROM tasks t JOIN job_submissions j "
    "ON j.task_id = t.task_id WHERE j.kind = 'harbor_run' "
    "UNION SELECT t.org, t.name FROM tasks t "
    "JOIN trials r ON r.task_id = t.task_id "
    "JOIN job_submissions j ON j.job_id = r.job_id WHERE j.kind = 'harbor_run'"
)


def upgrade() -> None:
    """Queue each family whole (no job), so `project_queued` rebuilds its rows."""
    op.execute(QUEUE_EVERY_FAMILY)


def downgrade() -> None:
    """The earlier release's rule rebuilds them the same way."""
    op.execute(QUEUE_EVERY_FAMILY)
