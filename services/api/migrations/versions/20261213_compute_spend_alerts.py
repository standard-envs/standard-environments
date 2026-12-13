"""Record the first monthly spend alert for each organization and threshold."""

import sqlalchemy as sa
from alembic import op

revision = "b98c09d51d22"
down_revision = "e4f7a2c91b03"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Create the worker's spend alert records."""
    op.create_table(
        "compute_spend_alerts",
        sa.Column("month", sa.Text(), primary_key=True),
        sa.Column("organization_id", sa.Text(), primary_key=True),
        sa.Column("threshold_cents", sa.BigInteger(), primary_key=True),
        sa.Column("charged_cents", sa.BigInteger(), nullable=False),
    )


def downgrade() -> None:
    """Remove the spend alert records."""
    op.drop_table("compute_spend_alerts")
