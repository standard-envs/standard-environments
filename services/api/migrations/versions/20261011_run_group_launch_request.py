"""The launch request a run group was submitted with, so Run again can replay it."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "7c2e4b9d1f30"
down_revision = "8c12e7d4a690"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add `run_groups.launch_request`; groups launched before it stay null."""
    op.add_column(
        "run_groups",
        sa.Column("launch_request", postgresql.JSONB(), nullable=True),
    )


def downgrade() -> None:
    """Drop `run_groups.launch_request`."""
    op.drop_column("run_groups", "launch_request")
