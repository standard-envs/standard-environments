"""An admin key's balance its owner entered, and the day it was read."""

import sqlalchemy as sa
from alembic import op

revision = "c4e8a2d6f1b3"
down_revision = "a7d1c3e5f9b2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Two nullable columns; existing rows carry no balance."""
    op.add_column(
        "user_credentials", sa.Column("stated_balance", sa.Numeric(), nullable=True)
    )
    op.add_column(
        "user_credentials", sa.Column("stated_balance_on", sa.Date(), nullable=True)
    )


def downgrade() -> None:
    """Drop the entered balance and its day."""
    op.drop_column("user_credentials", "stated_balance_on")
    op.drop_column("user_credentials", "stated_balance")
