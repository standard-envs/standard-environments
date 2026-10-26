"""Blog reviews: numbered versions of a shared draft with their files, each member's
version, and comments an author resolves.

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
    """Add versions, files, the member's version and a comment's resolution."""
    op.create_table(
        "blog_draft_versions",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("post_path", sa.Text(), nullable=False),
        sa.Column("number", sa.Integer(), nullable=False),
        sa.Column("build_commit", sa.Text(), nullable=False),
        sa.Column("page_html", sa.Text(), nullable=False),
        sa.Column(
            "created_by", sa.Text(), sa.ForeignKey("users.user_id"), nullable=False
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.UniqueConstraint("post_path", "build_commit"),
        sa.UniqueConstraint("post_path", "number"),
        sa.CheckConstraint("number >= 1", name="number_positive"),
    )
    op.create_table(
        "blog_draft_files",
        sa.Column("name", sa.Text(), primary_key=True),
        sa.Column("content_type", sa.Text(), nullable=False),
        sa.Column("body", sa.LargeBinary(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
    )
    op.add_column(
        "blog_review_round_members",
        sa.Column(
            "version_id",
            sa.Uuid(),
            sa.ForeignKey("blog_draft_versions.id"),
            nullable=True,
        ),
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
    """Drop them; versions, pins and resolutions are lost."""
    op.drop_column("blog_review_comments", "resolution")
    op.drop_column("blog_review_comments", "resolved_by")
    op.drop_column("blog_review_comments", "resolved_at")
    op.drop_column("blog_review_round_members", "version_id")
    op.drop_table("blog_draft_files")
    op.drop_table("blog_draft_versions")
