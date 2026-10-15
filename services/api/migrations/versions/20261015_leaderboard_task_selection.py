"""Store each private benchmark's optional leaderboard task selection."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY

revision = "a73d6b904e12"
down_revision = "f6b8a02d913c"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Null tracks all current tasks; an explicit array never broadens on removal."""
    op.add_column(
        "custom_benchmarks",
        sa.Column("leaderboard_task_ids", ARRAY(sa.Uuid()), nullable=True),
    )


def downgrade() -> None:
    """Remove the saved selection without deleting snapshots or run evidence."""
    op.drop_column("custom_benchmarks", "leaderboard_task_ids")
