"""Watched groups: a saved group whose new trials are analyzed when its runs finish."""

import sqlalchemy as sa
from alembic import op

revision = "c5e81d7f2a64"
down_revision = "c5d81e7a3f24"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add the table; no group is watched until someone turns watching on."""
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


def downgrade() -> None:
    """Drop the table; the groups themselves are untouched."""
    op.drop_table("watched_groups")
