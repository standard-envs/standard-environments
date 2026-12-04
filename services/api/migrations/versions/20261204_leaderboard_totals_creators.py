"""Store whether a dataset creator's private-family totals are synced so folds read
one row instead of scanning trials (STA-326). Revision ID: a4d9e2f7c1b8."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "a4d9e2f7c1b8"
down_revision: str | Sequence[str] | None = "e3b7a9d41c20"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Create the creator state table, empty so rolling pods sync before folding."""
    op.create_table(
        "leaderboard_totals_creators",
        sa.Column("dataset_id", sa.Uuid(), nullable=False),
        sa.Column("creator", sa.Text(), nullable=False),
        sa.Column(
            "writer_version", sa.SmallInteger(), nullable=False, server_default="1"
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint(
            "dataset_id",
            "creator",
            name=op.f("pk_leaderboard_totals_creators"),
        ),
    )


def downgrade() -> None:
    """Drop the creator state table; older code checks private gaps directly."""
    op.drop_table("leaderboard_totals_creators")
