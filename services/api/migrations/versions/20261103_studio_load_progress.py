"""Studio load progress: the follower stores each running load's progress on its row."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "7c1d3e9a5b20"
down_revision = "5d1c0e7a9b42"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add the nullable progress column; existing rows read null, as idle ones do."""
    op.add_column(
        "model_endpoints", sa.Column("studio_load_progress", JSONB, nullable=True)
    )


def downgrade() -> None:
    """Drop the column; a load in flight falls back to its process-local job."""
    op.drop_column("model_endpoints", "studio_load_progress")
