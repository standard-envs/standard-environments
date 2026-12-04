"""Upload sessions: a task's file list, sent ahead of its bytes, which the client then
puts straight into object storage; the API verifies and indexes them at finalize."""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.engine import Dialect
from sqlalchemy.orm import Mapped, mapped_column

from ge_api.db.base import Base, created_at, digest_check


class UploadSessionKind(StrEnum):
    """What an upload session finalizes into: a task version or a trace group."""

    TASK = "task"
    TRACE_GROUP = "trace_group"


class _UploadSessionKindText(sa.TypeDecorator[UploadSessionKind]):
    """Load and validate `UploadSessionKind` from its checked TEXT column."""

    impl = sa.Text
    cache_ok = True

    def process_bind_param(
        self, value: UploadSessionKind | str | None, dialect: Dialect
    ) -> str | None:
        """Validate enum membership before writing the text discriminator."""
        del dialect
        return None if value is None else UploadSessionKind(value).value

    def process_result_value(
        self, value: str | None, dialect: Dialect
    ) -> UploadSessionKind | None:
        """Decode stored text into its `UploadSessionKind` member."""
        del dialect
        return None if value is None else UploadSessionKind(value)


class UploadSession(Base):
    """One upload session, finalized into a task version or a private trace group."""

    __tablename__ = "upload_sessions"
    __table_args__ = (
        sa.Index("ix_upload_sessions_owner", "owner_id", "expires_at"),
        sa.CheckConstraint(
            "kind IN ('task', 'trace_group')",
            name="kind_allowed",
        ),
        # Review (PR 3446), declined: trace_group permits both folder_name and
        # folder_id NULL so ON DELETE SET NULL on folder_id never fails deletion;
        # UploadSessionCreate enforces folder XOR folder_id at session creation.
        sa.CheckConstraint(
            "(kind = 'task' AND folder_name IS NULL AND folder_id IS NULL "
            "AND trace_label IS NULL AND trace_group_id IS NULL) OR "
            "(kind = 'trace_group' AND task_name IS NULL AND task_id IS NULL "
            "AND NOT (folder_name IS NOT NULL AND folder_id IS NOT NULL))",
            name="trace_fields_match_kind",
        ),
    )

    session_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True, default=uuid4)
    owner_id: Mapped[str] = mapped_column(
        sa.Text, sa.ForeignKey("users.user_id", ondelete="CASCADE"), nullable=False
    )
    #: `task` (default) or `trace_group` (STA-281).
    kind: Mapped[UploadSessionKind] = mapped_column(
        _UploadSessionKindText(),
        nullable=False,
        default=UploadSessionKind.TASK,
        server_default=sa.text("'task'"),
    )
    #: The `org/name` the client says it pushes; it only narrows the skipped files.
    task_name: Mapped[str | None] = mapped_column(sa.Text)
    #: Target trace folder name for `kind='trace_group'` (owner get-or-create).
    folder_name: Mapped[str | None] = mapped_column(sa.Text)
    #: Existing owned trace folder id for `kind='trace_group'` (owner-only).
    folder_id: Mapped[UUID | None] = mapped_column(
        sa.Uuid, sa.ForeignKey("trace_folders.folder_id", ondelete="SET NULL")
    )
    #: Optional user-supplied label for the created `TraceGroup`.
    trace_label: Mapped[str | None] = mapped_column(sa.Text)
    #: `se push --allow` globs, applied by the credential check at finalize.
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
    #: The trace group finalize created; a repeated finalize answers with it.
    trace_group_id: Mapped[UUID | None] = mapped_column(
        sa.Uuid, sa.ForeignKey("trace_groups.group_id", ondelete="SET NULL")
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
