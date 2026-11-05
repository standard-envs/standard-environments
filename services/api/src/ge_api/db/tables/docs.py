"""Collaborative documentation pages, immutable content, and revision-bound
discussion."""

from datetime import datetime
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column

from ge_api.db.base import Base, created_at


class DocPage(Base):
    """Stable identity with separate draft and published revision pointers."""

    __tablename__ = "doc_pages"
    __table_args__ = (
        sa.ForeignKeyConstraint(
            ["id", "revision_id"],
            ["doc_revisions.page_id", "doc_revisions.id"],
            use_alter=True,
            name="fk_doc_pages_draft",
        ),
        sa.ForeignKeyConstraint(
            ["id", "published_revision_id"],
            ["doc_revisions.page_id", "doc_revisions.id"],
            use_alter=True,
            name="fk_doc_pages_published",
        ),
    )
    id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True, default=uuid4)
    revision_id: Mapped[UUID | None] = mapped_column(sa.Uuid)
    published_revision_id: Mapped[UUID | None] = mapped_column(sa.Uuid)
    updated_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), server_default=sa.func.now()
    )


class DocRevision(Base):
    """One complete immutable document, including its navigation and source
    references."""

    __tablename__ = "doc_revisions"
    __table_args__ = (sa.UniqueConstraint("page_id", "id"),)
    id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True, default=uuid4)
    page_id: Mapped[UUID] = mapped_column(
        sa.Uuid, sa.ForeignKey("doc_pages.id"), index=True
    )
    slug: Mapped[str] = mapped_column(sa.Text)
    title: Mapped[str] = mapped_column(sa.Text)
    parent_id: Mapped[UUID | None] = mapped_column(
        sa.Uuid, sa.ForeignKey("doc_pages.id")
    )
    position: Mapped[int] = mapped_column(sa.Integer)
    blocks: Mapped[str] = mapped_column(sa.Text)
    targets: Mapped[str] = mapped_column(sa.Text)
    source_refs: Mapped[str] = mapped_column(sa.Text)
    search_text: Mapped[str] = mapped_column(sa.Text)
    created_by: Mapped[str] = mapped_column(sa.Text, sa.ForeignKey("users.user_id"))
    created_at: Mapped[datetime] = created_at()


class DocPublication(Base):
    """Record that a revision was published without modifying its immutable content."""

    __tablename__ = "doc_publications"
    revision_id: Mapped[UUID] = mapped_column(
        sa.Uuid, sa.ForeignKey("doc_revisions.id"), primary_key=True
    )
    created_by: Mapped[str] = mapped_column(sa.Text, sa.ForeignKey("users.user_id"))
    created_at: Mapped[datetime] = created_at()


class DocComment(Base):
    """A page or block thread whose original text never follows later edits."""

    __tablename__ = "doc_comments"
    __table_args__ = (
        sa.ForeignKeyConstraint(
            ["page_id", "revision_id"],
            ["doc_revisions.page_id", "doc_revisions.id"],
            name="fk_doc_comments_owned_revision",
        ),
    )
    id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True, default=uuid4)
    page_id: Mapped[UUID] = mapped_column(
        sa.Uuid, sa.ForeignKey("doc_pages.id"), index=True
    )
    revision_id: Mapped[UUID] = mapped_column(
        sa.Uuid, sa.ForeignKey("doc_revisions.id")
    )
    block_id: Mapped[str | None] = mapped_column(sa.Text)
    quote: Mapped[str | None] = mapped_column(sa.Text)
    start: Mapped[int | None] = mapped_column(sa.Integer)
    end: Mapped[int | None] = mapped_column(sa.Integer)
    original_text: Mapped[str | None] = mapped_column(sa.Text)
    body: Mapped[str] = mapped_column(sa.Text)
    parent_id: Mapped[UUID | None] = mapped_column(
        sa.Uuid, sa.ForeignKey("doc_comments.id")
    )
    resolved: Mapped[bool] = mapped_column(sa.Boolean, default=False)
    public: Mapped[bool] = mapped_column(
        sa.Boolean, default=False, server_default=sa.false()
    )
    author_id: Mapped[str] = mapped_column(sa.Text, sa.ForeignKey("users.user_id"))
    author_name: Mapped[str | None] = mapped_column(sa.Text)
    created_at: Mapped[datetime] = created_at()


class DocProposal(Base):
    """An immutable suggestion accepted into a draft only once against its base."""

    __tablename__ = "doc_proposals"
    __table_args__ = (
        sa.CheckConstraint(
            "status IN ('pending', 'accepted', 'rejected')", name="status"
        ),
        sa.ForeignKeyConstraint(
            ["page_id", "base_revision_id"],
            ["doc_revisions.page_id", "doc_revisions.id"],
            name="fk_doc_proposals_owned_base_revision",
        ),
    )
    id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True, default=uuid4)
    page_id: Mapped[UUID | None] = mapped_column(
        sa.Uuid, sa.ForeignKey("doc_pages.id"), index=True
    )
    base_revision_id: Mapped[UUID | None] = mapped_column(
        sa.Uuid, sa.ForeignKey("doc_revisions.id")
    )
    kind: Mapped[str] = mapped_column(sa.Text)
    target_block_id: Mapped[str | None] = mapped_column(sa.Text)
    blocks: Mapped[str] = mapped_column(sa.Text)
    title: Mapped[str | None] = mapped_column(sa.Text)
    slug: Mapped[str | None] = mapped_column(sa.Text)
    parent_id: Mapped[UUID | None] = mapped_column(
        sa.Uuid, sa.ForeignKey("doc_pages.id")
    )
    position: Mapped[int] = mapped_column(sa.Integer, default=0)
    status: Mapped[str] = mapped_column(sa.Text, default="pending", index=True)
    public: Mapped[bool] = mapped_column(sa.Boolean, default=False)
    decision_note: Mapped[str | None] = mapped_column(sa.Text)
    author_id: Mapped[str] = mapped_column(sa.Text, sa.ForeignKey("users.user_id"))
    author_name: Mapped[str | None] = mapped_column(sa.Text)
    accepted_revision_id: Mapped[UUID | None] = mapped_column(
        sa.Uuid, sa.ForeignKey("doc_revisions.id")
    )
    created_at: Mapped[datetime] = created_at()


class DocImage(Base):
    """An allowlisted image's CAS metadata; bytes remain in the shared CAS bucket."""

    __tablename__ = "doc_images"
    sha256: Mapped[str] = mapped_column(sa.String(64), primary_key=True)
    content_type: Mapped[str] = mapped_column(sa.Text)
    size_bytes: Mapped[int] = mapped_column(sa.Integer)
    created_by: Mapped[str] = mapped_column(sa.Text, sa.ForeignKey("users.user_id"))
    created_at: Mapped[datetime] = created_at()
