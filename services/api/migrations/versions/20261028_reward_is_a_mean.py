"""Store whether each trial and job is solved apart from its score, filled as
`score >= 1` (today's rule) until a family is re-projected through the reward map."""

import sqlalchemy as sa
from alembic import op

revision = "7c1d4e9a52b3"
down_revision = "b6e2d8f4a1c3"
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
    """Add `solved`, fill it from today's score, and queue every family so the
    start-up pass re-projects scores and verdicts through the reward map."""
    op.add_column("trial_outcomes", sa.Column("solved", sa.Boolean(), nullable=True))
    op.execute(
        "UPDATE trial_outcomes SET solved = score_reward >= 1"
        " WHERE score_reward IS NOT NULL"
    )
    op.add_column("job_outcomes", sa.Column("solved", sa.Boolean(), nullable=True))
    op.execute(
        "UPDATE job_outcomes SET solved = best_display_reward >= 1"
        " WHERE best_display_reward IS NOT NULL"
    )
    op.execute(QUEUE_EVERY_FAMILY)


def downgrade() -> None:
    """Drop both `solved` columns; the earlier release's rule rebuilds the scores."""
    op.drop_column("job_outcomes", "solved")
    op.drop_column("trial_outcomes", "solved")
    op.execute(QUEUE_EVERY_FAMILY)
