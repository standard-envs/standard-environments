"""Drop watched groups: Analyze now runs only when someone starts it.

Revision ID: e3a91c7d5b08.
"""

import sqlalchemy as sa
from alembic import op

revision = "e3a91c7d5b08"
down_revision = "b4e7a20c9d31"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Drop the table; the saved groups themselves are untouched."""
    op.drop_table("watched_groups")


def downgrade() -> None:
    """Add the table back empty, as `c5e81d7f2a64` made it; no group is watched."""
    op.create_table(
        "watched_groups",
        sa.Column(
            "group_row_id",
            sa.Uuid(),
            sa.ForeignKey("leaderboard_groups.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column(
            "watched_by",
            sa.Text(),
            sa.ForeignKey("users.user_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("launched_digest", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
    )
