"""Leaderboard rounds count each run's counted attempt only, so each family whose stored
usage lists an earlier attempt is queued whole for the start-up pass, which rewrites
`trial_outcomes.retained_*`. Revision ID: 5b1d8e3a7c92."""

from alembic import op

revision = "5b1d8e3a7c92"
down_revision = "453d5f70e2e0"
branch_labels = None
depends_on = None

# Families holding an outcome whose usage names a receipt other than its own trial's.
QUEUE_FAMILIES_WITH_EARLIER_ATTEMPTS = (
    "INSERT INTO score_refresh_queue(task_org, task_name) "
    "SELECT DISTINCT o.task_org, o.task_name FROM trial_outcomes o "
    "CROSS JOIN LATERAL jsonb_array_elements(o.usage->'usage_receipts') e "
    "WHERE jsonb_typeof(o.usage->'usage_receipts') = 'array' "
    "AND e->>'receipt_trial_id' IS DISTINCT FROM o.trial_id::text"
)


def upgrade() -> None:
    """Queue each such family whole (no job), so `project_queued` rebuilds its rows."""
    op.execute(QUEUE_FAMILIES_WITH_EARLIER_ATTEMPTS)


def downgrade() -> None:
    """The earlier release's rule rebuilds them the same way."""
    op.execute(QUEUE_FAMILIES_WITH_EARLIER_ATTEMPTS)
