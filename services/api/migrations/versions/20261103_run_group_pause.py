"""Run group pause: queued trials wait while `paused_at` is set."""

import sqlalchemy as sa
from alembic import op

revision = "7c4e2a91b5d3"
down_revision = "7b3f9d1c4a60"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add the nullable column; no existing group is paused."""
    op.add_column(
        "run_groups",
        sa.Column("paused_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    """Drop the column; a paused group's queued trials become admissible again."""
    op.drop_column("run_groups", "paused_at")
