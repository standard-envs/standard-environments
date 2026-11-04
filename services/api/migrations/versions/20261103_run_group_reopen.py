"""Run group reopen: `reopened_at` keeps a reopened group's stopped slots retryable."""

import sqlalchemy as sa
from alembic import op

revision = "e3b8c1f04a26"
down_revision = "9d2f6b8e4a17"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add the nullable column; no group has been reopened yet."""
    op.add_column(
        "run_groups",
        sa.Column("reopened_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    """Drop the column; a reopened group's leftover stopped slots stop being offered."""
    op.drop_column("run_groups", "reopened_at")
