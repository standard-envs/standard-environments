"""Choose leaderboard task sources and opt into matching across versions."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY

revision = "d842e1c79a30"
down_revision = "a73d6b904e12"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Keep existing comparisons exact and based on current benchmark tasks."""
    op.add_column(
        "benchmark_membership_snapshots",
        sa.Column("comparison_source_group_ids", ARRAY(sa.Uuid()), nullable=True),
    )
    op.add_column(
        "benchmark_membership_snapshots",
        sa.Column(
            "independent_comparison",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
    )
    op.add_column(
        "custom_benchmarks",
        sa.Column("leaderboard_source_group_id", sa.Uuid(), nullable=True),
    )
    op.add_column(
        "custom_benchmarks",
        sa.Column(
            "leaderboard_ignore_task_versions",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
    )


def downgrade() -> None:
    """Remove comparison settings without changing any execution evidence."""
    op.drop_column("benchmark_membership_snapshots", "independent_comparison")
    op.drop_column("benchmark_membership_snapshots", "comparison_source_group_ids")
    op.drop_column("custom_benchmarks", "leaderboard_ignore_task_versions")
    op.drop_column("custom_benchmarks", "leaderboard_source_group_id")
