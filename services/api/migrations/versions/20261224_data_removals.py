"""Date the removal of a deleted workflow or a closed account (STA-1417)."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c3a91e5d7f08"
down_revision: str | None = "c3d58f1a7e40"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Add one empty table that references no other, so nothing live is locked."""
    # Review, shown invalid: "index the rows still open". Among 10,000 removed ones,
    # 1,003 open rows took 286 pages and 1.1 ms, and only a deletion adds a row.
    op.create_table(
        "data_removals",
        sa.Column("removal_id", sa.Uuid(), primary_key=True),
        sa.Column("owner_id", sa.Text(), nullable=False),
        sa.Column("workflow_id", sa.Uuid()),
        sa.Column("name", sa.Text()),
        sa.Column("remove_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("stopped_at", sa.DateTime(timezone=True)),
        sa.Column("removed_at", sa.DateTime(timezone=True)),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("next_attempt_at", sa.DateTime(timezone=True)),
        sa.Column("last_error", sa.Text()),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.UniqueConstraint(
            "owner_id", "workflow_id", postgresql_nulls_not_distinct=True
        ),
    )


def downgrade() -> None:
    """Drop the dates; what they were for stays where it is, at the service."""
    op.drop_table("data_removals")
