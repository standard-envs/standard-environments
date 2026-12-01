"""Keep leaderboard totals per owner, pool, configuration and task (STA-125).

Revision ID: b8e2d4f6a1c3.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY, JSONB

revision: str = "b8e2d4f6a1c3"
down_revision: str | Sequence[str] | None = "7ed01c51b572"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Create the totals table; the score drain fills it as families score."""
    op.create_table(
        "leaderboard_task_totals",
        sa.Column("owner_kind", sa.Text(), nullable=False),
        sa.Column("owner_id", sa.Uuid(), nullable=False),
        sa.Column("round_pool", sa.Text(), nullable=False),
        sa.Column("config_digest", sa.Text(), nullable=False),
        sa.Column("task_key", sa.Text(), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("successes", sa.Integer(), nullable=False),
        sa.Column("rewards", ARRAY(sa.Float()), nullable=False),
        sa.Column("trial_ids", ARRAY(sa.Uuid()), nullable=False),
        sa.Column("root_trial_ids", ARRAY(sa.Uuid()), nullable=False),
        sa.Column("judges", JSONB(), nullable=False),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint(
            "owner_kind",
            "owner_id",
            "round_pool",
            "config_digest",
            "task_key",
            name=op.f("pk_leaderboard_task_totals"),
        ),
    )


def downgrade() -> None:
    """Drop the totals table."""
    op.drop_table("leaderboard_task_totals")
