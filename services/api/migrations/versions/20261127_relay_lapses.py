"""Record when reconcile disconnected a relay after its heartbeat lapsed."""

import sqlalchemy as sa
from alembic import op

revision = "413eb7d9c2f6"
down_revision = "9d947f4c332d"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add the relay lapse timestamp without rewriting endpoint rows."""
    op.add_column(
        "model_endpoints",
        sa.Column("relay_lapsed_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    """Drop the recorded relay lapse timestamp."""
    op.drop_column("model_endpoints", "relay_lapsed_at")
