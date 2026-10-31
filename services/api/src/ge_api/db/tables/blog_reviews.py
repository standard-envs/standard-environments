"""Blog draft review rounds, reviewers and comments; public comments on posts."""

from __future__ import annotations

from datetime import datetime
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column

from ge_api.db.base import Base, created_at


class BlogReviewer(Base):
    """One person asked to review one draft; their link works while active."""

    __tablename__ = "blog_reviewers"
    __table_args__ = (sa.UniqueConstraint("post_path", "email"),)

    id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True, default=uuid4)
    post_path: Mapped[str] = mapped_column(sa.Text, nullable=False)
    #: Stored lower-cased, so one address is one reviewer per post.
    email: Mapped[str] = mapped_column(sa.Text, nullable=False)
    name: Mapped[str | None] = mapped_column(sa.Text)
    created_by: Mapped[str] = mapped_column(
        sa.Text, sa.ForeignKey("users.user_id"), nullable=False
    )
    created_at: Mapped[datetime] = created_at()
    revoked_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))


class BlogReviewRound(Base):
    """One send-out of a draft, pinned to the source hash and build it was sent from."""

    __tablename__ = "blog_review_rounds"
    __table_args__ = (
        sa.UniqueConstraint("post_path", "number"),
        sa.CheckConstraint("number >= 1", name="number_positive"),
        sa.Index(
            "uq_blog_review_rounds_open_post_path",
            "post_path",
            unique=True,
            postgresql_where=sa.text("closed_at IS NULL"),
        ),
    )

    id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True, default=uuid4)
    post_path: Mapped[str] = mapped_column(sa.Text, nullable=False)
    post_title: Mapped[str] = mapped_column(sa.Text, nullable=False)
    number: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    source_sha256: Mapped[str] = mapped_column(sa.Text, nullable=False)
    build_commit: Mapped[str] = mapped_column(sa.Text, nullable=False)
    created_by: Mapped[str] = mapped_column(
        sa.Text, sa.ForeignKey("users.user_id"), nullable=False
    )
    created_at: Mapped[datetime] = created_at()
    closed_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))


class BlogReviewRoundBlock(Base):
    """One commentable block of the text a round was sent with, in page order."""

    __tablename__ = "blog_review_round_blocks"

    round_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("blog_review_rounds.id", ondelete="CASCADE"),
        primary_key=True,
    )
    position: Mapped[int] = mapped_column(sa.Integer, primary_key=True)
    block_id: Mapped[str] = mapped_column(sa.Text, nullable=False)
    block_kind: Mapped[str] = mapped_column(sa.Text, nullable=False)
    text: Mapped[str] = mapped_column(sa.Text, nullable=False)


class BlogDraftVersion(Base):
    """One build of a draft as shared, numbered per post; its page loads its files
    from `BlogDraftFile` rows, so later deploys do not change it."""

    __tablename__ = "blog_draft_versions"
    __table_args__ = (
        sa.UniqueConstraint("post_path", "build_commit"),
        sa.UniqueConstraint("post_path", "number"),
        sa.CheckConstraint("number >= 1", name="number_positive"),
    )

    id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True, default=uuid4)
    post_path: Mapped[str] = mapped_column(sa.Text, nullable=False)
    number: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    build_commit: Mapped[str] = mapped_column(sa.Text, nullable=False)
    page_html: Mapped[str] = mapped_column(sa.Text, nullable=False)
    created_by: Mapped[str] = mapped_column(
        sa.Text, sa.ForeignKey("users.user_id"), nullable=False
    )
    created_at: Mapped[datetime] = created_at()


class BlogDraftFile(Base):
    """A build's `/_astro/` file by hashed name, shared by every version using it."""

    __tablename__ = "blog_draft_files"

    name: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    content_type: Mapped[str] = mapped_column(sa.Text, nullable=False)
    body: Mapped[bytes] = mapped_column(sa.LargeBinary, nullable=False)
    created_at: Mapped[datetime] = created_at()


class BlogReviewRoundMember(Base):
    """A reviewer's place in one round; only a member of the open round may comment."""

    __tablename__ = "blog_review_round_members"

    round_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("blog_review_rounds.id", ondelete="CASCADE"),
        primary_key=True,
    )
    reviewer_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("blog_reviewers.id", ondelete="CASCADE"),
        primary_key=True,
        index=True,
    )
    added_by: Mapped[str] = mapped_column(
        sa.Text, sa.ForeignKey("users.user_id"), nullable=False
    )
    added_at: Mapped[datetime] = created_at()
    #: The version this member reads; None reads the live draft.
    version_id: Mapped[UUID | None] = mapped_column(
        sa.Uuid, sa.ForeignKey("blog_draft_versions.id")
    )


class BlogReviewComment(Base):
    """One comment on one block, with the text and source hash it was made on."""

    __tablename__ = "blog_review_comments"

    id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True, default=uuid4)
    round_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("blog_review_rounds.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    reviewer_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("blog_reviewers.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    block_id: Mapped[str] = mapped_column(sa.Text, nullable=False)
    block_kind: Mapped[str] = mapped_column(sa.Text, nullable=False)
    block_order: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    block_text: Mapped[str] = mapped_column(sa.Text, nullable=False)
    source_sha256: Mapped[str] = mapped_column(sa.Text, nullable=False)
    body: Mapped[str] = mapped_column(sa.Text, nullable=False)
    created_at: Mapped[datetime] = created_at()
    resolved_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    resolved_by: Mapped[str | None] = mapped_column(
        sa.Text, sa.ForeignKey("users.user_id")
    )
    #: The author's note on how the comment was handled; None when they left none.
    resolution: Mapped[str | None] = mapped_column(sa.Text)


class BlogPostComment(Base):
    """One public comment on a published post; admins and devs may delete it."""

    __tablename__ = "blog_post_comments"
    __table_args__ = (
        sa.Index(
            "ix_blog_post_comments_post_path_created_at_id",
            "post_path",
            "created_at",
            "id",
        ),
    )

    id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True, default=uuid4)
    post_path: Mapped[str] = mapped_column(sa.Text, nullable=False)
    name: Mapped[str | None] = mapped_column(sa.Text)
    body: Mapped[str] = mapped_column(sa.Text, nullable=False)
    created_at: Mapped[datetime] = created_at()


class BlogCommentRate(Base):
    """A public-comment quota window, retained even when comments are moderated away."""

    __tablename__ = "blog_comment_rates"
    __table_args__ = (sa.CheckConstraint("accepted >= 1", name="accepted_positive"),)

    key: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    accepted: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), nullable=False, index=True
    )
