"""Store a background re-probe's claim on its endpoint row.
Revision ID: 7c41e9a2d5b8."""

import sqlalchemy as sa
from alembic import op

revision = "7c41e9a2d5b8"
down_revision = "1e72a3f6db74"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add one nullable column, a catalog change with no table rewrite. A null value
    leaves the endpoint unclaimed, so its next stale read may re-probe it."""
    op.add_column(
        "model_endpoints",
        sa.Column("probe_requested_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    """Drop the column; the older code keeps its re-probe backoff in process."""
    op.drop_column("model_endpoints", "probe_requested_at")
