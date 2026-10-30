"""Store `owner_only` on each trial outcome, so a flip of it is a change the projection
sees and marks a board for. Existing rows read false until their family is projected
again. Revision ID: 6e1b9d4a7c25."""

import sqlalchemy as sa
from alembic import op

revision = "6e1b9d4a7c25"
down_revision = "d4a7c19e6b52"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add the column, false until a family's rows are projected again."""
    op.add_column(
        "trial_outcomes",
        sa.Column(
            "owner_only", sa.Boolean(), nullable=False, server_default=sa.false()
        ),
    )


def downgrade() -> None:
    """Drop the column; the earlier release's projection never held it."""
    op.drop_column("trial_outcomes", "owner_only")
