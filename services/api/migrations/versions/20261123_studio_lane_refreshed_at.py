"""Store the worker's last Studio lane status attempt on its endpoint."""

import sqlalchemy as sa
from alembic import op

revision = "ab03d24e8f51"
down_revision = "7c2d4e8a1b6f"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add the check time and fact fence without changing live notifications."""
    op.add_column(
        "model_endpoints",
        sa.Column(
            "studio_lane_refreshed_at", sa.DateTime(timezone=True), nullable=True
        ),
    )

    op.add_column(
        "model_endpoints",
        sa.Column(
            "studio_loaded_facts_version",
            sa.BigInteger(),
            nullable=False,
            server_default=sa.text("0"),
        ),
    )


def downgrade() -> None:
    """Remove the fact fence and timestamp when returning to local tracking."""
    op.drop_column("model_endpoints", "studio_loaded_facts_version")
    op.drop_column("model_endpoints", "studio_lane_refreshed_at")
