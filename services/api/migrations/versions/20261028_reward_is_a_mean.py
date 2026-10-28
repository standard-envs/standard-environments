"""Store whether each trial and job is solved apart from its score, filled as
`score >= 1` (today's rule) until a family is re-projected through the reward map."""

import sqlalchemy as sa
from alembic import op

revision = "7c1d4e9a52b3"
down_revision = "e00393c4d6fd"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add `solved` and fill it from the score every row holds today."""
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


def downgrade() -> None:
    """Drop both `solved` columns."""
    op.drop_column("job_outcomes", "solved")
    op.drop_column("trial_outcomes", "solved")
