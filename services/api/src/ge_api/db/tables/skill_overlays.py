"""Uploaded skill folders that replace a task image's own skills for a run."""

from __future__ import annotations

from datetime import datetime
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column

from ge_api.db.base import Base, created_at, digest_check


class SkillOverlay(Base):
    """One owner's uploaded skill folders, an immutable layer manifest in CAS; a run
    names the overlay by id and its folders by content digest."""

    __tablename__ = "skill_overlays"
    __table_args__ = (
        sa.CheckConstraint("file_count > 0", name="file_count_positive"),
        sa.CheckConstraint("unpacked_bytes >= 0", name="unpacked_bytes_nonnegative"),
        sa.CheckConstraint(
            "label IS NULL OR char_length(label) BETWEEN 1 AND 200",
            name="label_length",
        ),
        sa.CheckConstraint(
            "cardinality(folders) > 0",
            name="folders_nonempty",
        ),
        digest_check("manifest_digest"),
        sa.Index("ix_skill_overlays_owner_created", "owner_id", "created_at"),
    )

    overlay_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True, default=uuid4)
    owner_only: Mapped[bool] = mapped_column(
        sa.Boolean, nullable=False, server_default=sa.false()
    )
    owner_id: Mapped[str] = mapped_column(
        sa.Text, sa.ForeignKey("users.user_id", ondelete="CASCADE"), nullable=False
    )
    manifest_digest: Mapped[str] = mapped_column(sa.Text, nullable=False)
    #: The skill folder names at the tree's top level, sorted.
    folders: Mapped[list[str]] = mapped_column(sa.ARRAY(sa.Text), nullable=False)
    file_count: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    unpacked_bytes: Mapped[int] = mapped_column(sa.BigInteger, nullable=False)
    label: Mapped[str | None] = mapped_column(sa.Text)
    created_at: Mapped[datetime] = created_at()
