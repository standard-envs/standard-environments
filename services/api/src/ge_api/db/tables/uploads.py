"""Upload sessions: a task's file list, sent ahead of its bytes, which the client then
puts straight into object storage; the API verifies and indexes them at finalize."""

from __future__ import annotations

from datetime import datetime
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import Mapped, mapped_column

from ge_api.db.base import Base, created_at, digest_check


class UploadSession(Base):
    """One task upload, finalized once its files are verified and indexed."""

    __tablename__ = "upload_sessions"
    __table_args__ = (sa.Index("ix_upload_sessions_owner", "owner_id", "expires_at"),)

    session_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True, default=uuid4)
    owner_id: Mapped[str] = mapped_column(
        sa.Text, sa.ForeignKey("users.user_id", ondelete="CASCADE"), nullable=False
    )
    #: The `org/name` the client says it pushes; it only narrows the skipped files.
    task_name: Mapped[str | None] = mapped_column(sa.Text)
    #: `ge push --allow` globs, applied by the credential check at finalize.
    allow: Mapped[list[str]] = mapped_column(
        ARRAY(sa.Text), nullable=False, server_default="{}"
    )
    expires_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), nullable=False
    )
    #: The version finalize indexed; a repeated finalize answers with it.
    task_id: Mapped[UUID | None] = mapped_column(
        sa.Uuid, sa.ForeignKey("tasks.task_id", ondelete="SET NULL")
    )
    finalized_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    #: When the client last read targets or sent a file; an idle one may be replaced.
    last_active_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
    )
    created_at: Mapped[datetime] = created_at()


class UploadSessionFile(Base):
    """One file of a session's task, and whether its bytes must be uploaded."""

    __tablename__ = "upload_session_files"
    __table_args__ = (
        sa.UniqueConstraint("session_id", "path"),
        digest_check("digest"),
        sa.CheckConstraint("size >= 0", name="size_nonnegative"),
    )

    session_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("upload_sessions.session_id", ondelete="CASCADE"),
        primary_key=True,
    )
    ordinal: Mapped[int] = mapped_column(sa.Integer, primary_key=True)
    path: Mapped[str] = mapped_column(sa.Text, nullable=False)
    digest: Mapped[str] = mapped_column(sa.Text, nullable=False)
    size: Mapped[int] = mapped_column(sa.BigInteger, nullable=False)
    executable: Mapped[bool] = mapped_column(sa.Boolean, nullable=False)
    #: False when the caller's own versions already hold these bytes.
    needed: Mapped[bool] = mapped_column(sa.Boolean, nullable=False)
