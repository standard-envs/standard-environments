"""Store the worker's last Studio lane status attempt on its endpoint."""

import sqlalchemy as sa
from alembic import op

revision = "ab03d24e8f51"
down_revision = "7c2d4e8a1b6f"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add the nullable timestamp without changing endpoint live notifications."""
    op.add_column(
        "model_endpoints",
        sa.Column(
            "studio_lane_refreshed_at", sa.DateTime(timezone=True), nullable=True
        ),
    )


def downgrade() -> None:
    """Remove the timestamp when returning to process-local tracking."""
    op.drop_column("model_endpoints", "studio_lane_refreshed_at")
