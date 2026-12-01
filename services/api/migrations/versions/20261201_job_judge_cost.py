"""A gateway-judged job records its judge key's metered spend apart from the agent's.
Revision ID: 9aed92c3ee1c."""

import sqlalchemy as sa
from alembic import op

revision = "9aed92c3ee1c"
down_revision = "9d2f6b1c4e87"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add the judge key's spend, which is never added to the agent's `cost_usd`."""
    op.add_column("jobs", sa.Column("judge_cost_usd", sa.Float()))


def downgrade() -> None:
    """Drop the judge key's recorded spend."""
    op.drop_column("jobs", "judge_cost_usd")
