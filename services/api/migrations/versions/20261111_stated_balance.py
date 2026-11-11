"""An admin key's balance its owner entered, and the day it was read."""

import sqlalchemy as sa
from alembic import op

revision = "c4e8a2d6f1b3"
down_revision = "a7d1c3e5f9b2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """The balance and its day on credentials and on the reads that used them."""
    for table in ("user_credentials", "credential_usage_reads"):
        op.add_column(table, sa.Column("stated_balance", sa.Numeric(), nullable=True))
        op.add_column(table, sa.Column("stated_balance_on", sa.Date(), nullable=True))


def downgrade() -> None:
    """Drop the entered balance and its day from both tables."""
    for table in ("credential_usage_reads", "user_credentials"):
        op.drop_column(table, "stated_balance_on")
        op.drop_column(table, "stated_balance")
