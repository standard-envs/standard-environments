"""A reward map sentinel score after agent output counts as a scored 0, so each family
holding one is queued for the start-up pass. Revision ID: 5d2f8a1c7b39."""

from alembic import op

revision = "5d2f8a1c7b39"
down_revision = "e4b7c2a91d36"
branch_labels = None
depends_on = None

# Both mapped sentinels are -1 (sldbench, repo2rlenv-scaler); queue every family holding
# one, by the task its job ran or the task its trial recorded.
QUEUE_SENTINEL_FAMILIES = (
    "INSERT INTO score_refresh_queue(task_org, task_name) "
    "SELECT t.org, t.name FROM trial_rewards w "
    "JOIN trials r ON r.trial_id = w.trial_id "
    "JOIN job_submissions j ON j.job_id = r.job_id "
    "JOIN tasks t ON t.task_id = j.task_id "
    "WHERE w.dimension = 'reward' AND w.value = -1 "
    "UNION SELECT t.org, t.name FROM trial_rewards w "
    "JOIN trials r ON r.trial_id = w.trial_id JOIN tasks t ON t.task_id = r.task_id "
    "WHERE w.dimension = 'reward' AND w.value = -1"
)


def upgrade() -> None:
    """Queue each family whole (no job), so `project_queued` rebuilds its rows."""
    op.execute(QUEUE_SENTINEL_FAMILIES)


def downgrade() -> None:
    """The earlier release's rule rebuilds them the same way."""
    op.execute(QUEUE_SENTINEL_FAMILIES)
