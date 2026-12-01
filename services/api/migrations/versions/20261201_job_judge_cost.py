"""A gateway-judged job records its judge key's metered spend apart from the agent's,
and the judge share of its launch estimate. Revision ID: 9aed92c3ee1c."""

import sqlalchemy as sa
from alembic import op

revision = "9aed92c3ee1c"
down_revision = "9d2f6b1c4e87"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add the judge key's spend, never added to the agent's `cost_usd`, and the
    judge share the launch budgeted, which the retry ceiling counts on a short read."""
    op.add_column("jobs", sa.Column("judge_cost_usd", sa.Float()))
    op.add_column("job_submissions", sa.Column("judge_estimated_usd", sa.Float()))


def downgrade() -> None:
    """Drop the judge key's recorded spend and the judge share of the estimate."""
    op.drop_column("job_submissions", "judge_estimated_usd")
    op.drop_column("jobs", "judge_cost_usd")
