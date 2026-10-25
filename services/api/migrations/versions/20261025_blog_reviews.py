"""Blog draft review rounds with pinned block text, reviewers, their comments, and
published posts' public comments.

Revision ID: b6d2f81a3c47
Revises: e7a30c51d9b4
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "b6d2f81a3c47"
down_revision: str | None = "e7a30c51d9b4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _created_at() -> sa.Column:
    """The server-set creation time every table here carries."""
    return sa.Column(
        "created_at",
        sa.DateTime(timezone=True),
        server_default=sa.text("now()"),
        nullable=False,
    )


def upgrade() -> None:
    """Create the review tables and the public comments table."""
    op.create_table(
        "blog_reviewers",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("post_path", sa.Text(), nullable=False),
        sa.Column("email", sa.Text(), nullable=False),
        sa.Column("name", sa.Text(), nullable=True),
        sa.Column("created_by", sa.Text(), nullable=False),
        _created_at(),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["created_by"],
            ["users.user_id"],
            name=op.f("fk_blog_reviewers_created_by"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_blog_reviewers")),
        sa.UniqueConstraint(
            "post_path", "email", name=op.f("uq_blog_reviewers_post_path_email")
        ),
    )
    op.create_table(
        "blog_review_rounds",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("post_path", sa.Text(), nullable=False),
        sa.Column("post_title", sa.Text(), nullable=False),
        sa.Column("number", sa.Integer(), nullable=False),
        sa.Column("source_sha256", sa.Text(), nullable=False),
        sa.Column("build_commit", sa.Text(), nullable=False),
        sa.Column("created_by", sa.Text(), nullable=False),
        _created_at(),
        sa.Column("closed_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "number >= 1", name=op.f("ck_blog_review_rounds_number_positive")
        ),
        sa.ForeignKeyConstraint(
            ["created_by"],
            ["users.user_id"],
            name=op.f("fk_blog_review_rounds_created_by"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_blog_review_rounds")),
        sa.UniqueConstraint(
            "post_path", "number", name=op.f("uq_blog_review_rounds_post_path_number")
        ),
    )
    op.create_index(
        "uq_blog_review_rounds_open_post_path",
        "blog_review_rounds",
        ["post_path"],
        unique=True,
        postgresql_where=sa.text("closed_at IS NULL"),
    )
    op.create_table(
        "blog_review_round_blocks",
        sa.Column("round_id", sa.Uuid(), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("block_id", sa.Text(), nullable=False),
        sa.Column("block_kind", sa.Text(), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.ForeignKeyConstraint(
            ["round_id"],
            ["blog_review_rounds.id"],
            name=op.f("fk_blog_review_round_blocks_round_id"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint(
            "round_id", "position", name=op.f("pk_blog_review_round_blocks")
        ),
    )
    op.create_table(
        "blog_review_round_members",
        sa.Column("round_id", sa.Uuid(), nullable=False),
        sa.Column("reviewer_id", sa.Uuid(), nullable=False),
        sa.Column("added_by", sa.Text(), nullable=False),
        sa.Column(
            "added_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["added_by"],
            ["users.user_id"],
            name=op.f("fk_blog_review_round_members_added_by"),
        ),
        sa.ForeignKeyConstraint(
            ["reviewer_id"],
            ["blog_reviewers.id"],
            name=op.f("fk_blog_review_round_members_reviewer_id"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["round_id"],
            ["blog_review_rounds.id"],
            name=op.f("fk_blog_review_round_members_round_id"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint(
            "round_id", "reviewer_id", name=op.f("pk_blog_review_round_members")
        ),
    )
    op.create_index(
        op.f("ix_blog_review_round_members_reviewer_id"),
        "blog_review_round_members",
        ["reviewer_id"],
    )
    op.create_table(
        "blog_review_comments",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("round_id", sa.Uuid(), nullable=False),
        sa.Column("reviewer_id", sa.Uuid(), nullable=False),
        sa.Column("block_id", sa.Text(), nullable=False),
        sa.Column("block_kind", sa.Text(), nullable=False),
        sa.Column("block_order", sa.Integer(), nullable=False),
        sa.Column("block_text", sa.Text(), nullable=False),
        sa.Column("source_sha256", sa.Text(), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        _created_at(),
        sa.ForeignKeyConstraint(
            ["reviewer_id"],
            ["blog_reviewers.id"],
            name=op.f("fk_blog_review_comments_reviewer_id"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["round_id"],
            ["blog_review_rounds.id"],
            name=op.f("fk_blog_review_comments_round_id"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_blog_review_comments")),
    )
    op.create_index(
        op.f("ix_blog_review_comments_round_id"), "blog_review_comments", ["round_id"]
    )
    op.create_index(
        op.f("ix_blog_review_comments_reviewer_id"),
        "blog_review_comments",
        ["reviewer_id"],
    )
    op.create_table(
        "blog_post_comments",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("post_path", sa.Text(), nullable=False),
        sa.Column("name", sa.Text(), nullable=True),
        sa.Column("body", sa.Text(), nullable=False),
        _created_at(),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_blog_post_comments")),
    )
    op.create_index(
        "ix_blog_post_comments_post_path_created_at",
        "blog_post_comments",
        ["post_path", "created_at"],
    )


def downgrade() -> None:
    """Drop every table this revision created; the review data goes with them."""
    op.drop_table("blog_post_comments")
    op.drop_table("blog_review_comments")
    op.drop_table("blog_review_round_members")
    op.drop_table("blog_review_round_blocks")
    op.drop_table("blog_review_rounds")
    op.drop_table("blog_reviewers")
