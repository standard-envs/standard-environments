"""Add `compute_usage_attempt_views.organization_id`, which the drill-down reads by."""

import sqlalchemy as sa
from alembic import op

revision = "c41f7d90b2e6"
down_revision = "9cd2a4aad8f9"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add the column; the worker's next start rewrites every month's rows with it."""
    op.add_column(
        "compute_usage_attempt_views",
        sa.Column("organization_id", sa.Text(), nullable=True),
    )


def downgrade() -> None:
    """Drop the column."""
    op.drop_column("compute_usage_attempt_views", "organization_id")
