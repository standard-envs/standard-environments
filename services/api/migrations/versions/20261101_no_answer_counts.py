"""A no-answer whose agent produced output counts as a scored 0, so each family holding
a no-answer is queued for the start-up pass. Revision ID: 3e9b7c2d5a14."""

from alembic import op

revision = "3e9b7c2d5a14"
down_revision = "d81f5c3a9e27"
branch_labels = None
depends_on = None

# Every no-answer's family, by the task its job ran or the task its trial recorded.
QUEUE_NO_ANSWER_FAMILIES = (
    "INSERT INTO score_refresh_queue(task_org, task_name) "
    "SELECT t.org, t.name FROM trials r JOIN job_submissions j ON j.job_id = r.job_id "
    "JOIN tasks t ON t.task_id = j.task_id "
    "WHERE r.harbor_payload->>'_ge_score_reason' = 'no_answer' "
    "UNION SELECT t.org, t.name FROM trials r JOIN tasks t ON t.task_id = r.task_id "
    "WHERE r.harbor_payload->>'_ge_score_reason' = 'no_answer'"
)


def upgrade() -> None:
    """Queue each family whole (no job), so `project_queued` rebuilds its rows."""
    op.execute(QUEUE_NO_ANSWER_FAMILIES)


def downgrade() -> None:
    """The earlier release's rule rebuilds them the same way."""
    op.execute(QUEUE_NO_ANSWER_FAMILIES)
