"""Durable anonymous comment quotas and indexed keyset reads; retain every comment."""

import sqlalchemy as sa
from alembic import op

revision = "8f2c6a1d9b43"
down_revision = "6e1b9d4a7c25"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Create quota windows and extend the public-comment ordering index."""
    op.create_table(
        "blog_comment_rates",
        sa.Column("key", sa.Text, primary_key=True),
        sa.Column("accepted", sa.Integer, nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("accepted >= 1", name="accepted_positive"),
    )
    op.create_index(
        "ix_blog_comment_rates_expires_at", "blog_comment_rates", ["expires_at"]
    )
    op.create_index(
        "ix_blog_post_comments_post_path_created_at_id",
        "blog_post_comments",
        ["post_path", "created_at", "id"],
    )
    op.drop_index(
        "ix_blog_post_comments_post_path_created_at", table_name="blog_post_comments"
    )


def downgrade() -> None:
    """Remove quotas and restore the earlier index without touching comment rows."""
    op.create_index(
        "ix_blog_post_comments_post_path_created_at",
        "blog_post_comments",
        ["post_path", "created_at"],
    )
    op.drop_index(
        "ix_blog_post_comments_post_path_created_at_id", table_name="blog_post_comments"
    )
    op.drop_table("blog_comment_rates")
