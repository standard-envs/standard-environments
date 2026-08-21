from __future__ import annotations

from datetime import datetime
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column

from ge_api.db.base import Base, created_at, digest_check

DRAFT_REVISION_APPEND_ONLY_TRIGGER = "trg_draft_revisions_append_only"


class TaskDraft(Base):
    __tablename__ = "task_drafts"
    __table_args__ = (
        sa.UniqueConstraint("base_task_id"),
        sa.UniqueConstraint("draft_id", "current_revision_id"),
        sa.ForeignKeyConstraint(
            ("draft_id", "current_revision_id"),
            ("draft_revisions.draft_id", "draft_revisions.revision_id"),
            name="fk_task_drafts_current_revision_same_draft",
            ondelete="RESTRICT",
            deferrable=True,
            initially="DEFERRED",
            use_alter=True,
        ),
        sa.Index("ix_task_drafts_contributor_created", "contributor_id", "created_at"),
        sa.Index(
            "uq_task_drafts_new_identity",
            "contributor_id",
            "org",
            "name",
            unique=True,
            postgresql_where=sa.text("base_task_id IS NULL"),
        ),
    )

    draft_id: Mapped[UUID] = mapped_column(
        sa.Uuid, primary_key=True, server_default=sa.func.gen_random_uuid()
    )
    contributor_id: Mapped[str] = mapped_column(
        sa.Text,
        sa.ForeignKey("users.user_id", ondelete="RESTRICT"),
        nullable=False,
    )
    org: Mapped[str] = mapped_column(sa.Text, nullable=False)
    name: Mapped[str] = mapped_column(sa.Text, nullable=False)
    base_task_id: Mapped[UUID | None] = mapped_column(
        sa.Uuid, sa.ForeignKey("tasks.task_id", ondelete="RESTRICT")
    )
    current_revision_id: Mapped[UUID] = mapped_column(sa.Uuid, nullable=False)
    created_at: Mapped[datetime] = created_at()


class DraftRevision(Base):
    __tablename__ = "draft_revisions"
    __table_args__ = (
        sa.UniqueConstraint("draft_id", "revision_id"),
        sa.UniqueConstraint("draft_id", "sequence"),
        sa.ForeignKeyConstraint(
            ("draft_id", "parent_revision_id"),
            ("draft_revisions.draft_id", "draft_revisions.revision_id"),
            name="fk_draft_revisions_parent_same_draft",
            ondelete="RESTRICT",
            deferrable=True,
            initially="DEFERRED",
        ),
        sa.CheckConstraint(
            "(sequence = 1 AND parent_revision_id IS NULL) OR "
            "(sequence > 1 AND parent_revision_id IS NOT NULL)",
            name="parent_shape",
        ),
        sa.CheckConstraint("sequence >= 1", name="sequence_positive"),
        digest_check("manifest_digest"),
        digest_check("harbor_digest"),
        sa.Index("ix_draft_revisions_draft_created", "draft_id", "created_at"),
    )

    revision_id: Mapped[UUID] = mapped_column(
        sa.Uuid, primary_key=True, server_default=sa.func.gen_random_uuid()
    )
    draft_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey(
            "task_drafts.draft_id",
            ondelete="RESTRICT",
            deferrable=True,
            initially="DEFERRED",
        ),
        nullable=False,
    )
    parent_revision_id: Mapped[UUID | None] = mapped_column(sa.Uuid)
    sequence: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    manifest_digest: Mapped[str] = mapped_column(sa.Text, nullable=False)
    harbor_digest: Mapped[str] = mapped_column(sa.Text, nullable=False)
    created_by: Mapped[str] = mapped_column(
        sa.Text,
        sa.ForeignKey("users.user_id", ondelete="RESTRICT"),
        nullable=False,
    )
    created_at: Mapped[datetime] = created_at()
