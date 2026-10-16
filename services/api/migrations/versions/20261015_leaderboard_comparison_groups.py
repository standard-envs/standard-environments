"""Save configurable private leaderboard comparison groups."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "f15c0a8b9e21"
down_revision = "d842e1c79a30"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Leave existing comparisons on their unchanged legacy projection."""
    op.add_column(
        "custom_benchmarks", sa.Column("leaderboard_groups", JSONB(), nullable=True)
    )


def downgrade() -> None:
    """Remove saved comparison settings without touching execution evidence."""
    op.drop_column("custom_benchmarks", "leaderboard_groups")
