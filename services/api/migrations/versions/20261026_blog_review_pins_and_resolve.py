"""Blog reviews: each member's pinned build, and comments an author resolves.

Revision ID: 3c9e1a7d5b20
Revises: 601adf162373
"""

import sqlalchemy as sa
from alembic import op

revision = "3c9e1a7d5b20"
down_revision = "601adf162373"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add the member's build pin and a comment's resolution; old rows stay open."""
    op.add_column(
        "blog_review_round_members", sa.Column("build_commit", sa.Text(), nullable=True)
    )
    op.add_column(
        "blog_review_comments",
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "blog_review_comments",
        sa.Column(
            "resolved_by", sa.Text(), sa.ForeignKey("users.user_id"), nullable=True
        ),
    )
    op.add_column(
        "blog_review_comments", sa.Column("resolution", sa.Text(), nullable=True)
    )


def downgrade() -> None:
    """Drop the four columns; pins and resolutions are lost."""
    op.drop_column("blog_review_comments", "resolution")
    op.drop_column("blog_review_comments", "resolved_by")
    op.drop_column("blog_review_comments", "resolved_at")
    op.drop_column("blog_review_round_members", "build_commit")
