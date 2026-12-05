"""Uploaded trace folders, their readers, and the native and converted agent lanes."""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.engine import Dialect
from sqlalchemy.orm import Mapped, mapped_column

from ge_api.db.base import Base, Timestamp, created_at, digest_check


class TraceSource(StrEnum):
    """The native harness represented by a trace group."""

    CLAUDE_CODE = "claude-code"
    CODEX = "codex"
    ANTIGRAVITY = "antigravity"
    CURSOR = "cursor"
    HARBOR = "harbor"
    MIXED = "mixed"


class TraceGroupStatus(StrEnum):
    """The conversion state of one uploaded trace group."""

    UPLOADED = "uploaded"
    CONVERTING = "converting"
    READY = "ready"
    FAILED = "failed"


class _TraceEnumText[T: StrEnum](sa.TypeDecorator[T]):
    """Load a typed trace enum from its existing checked TEXT column."""

    impl = sa.Text
    cache_ok = True

    def __init__(self, enum_type: type[T]) -> None:
        """Keep the enum class used to decode stored values."""
        super().__init__()
        self.enum_type = enum_type

    def process_result_value(self, value: str | None, dialect: Dialect) -> T | None:
        """Return the enum member corresponding to a stored text value."""
        return None if value is None else self.enum_type(value)


class TraceFolder(Base):
    """An owner's named collection of uploaded trace groups."""

    __tablename__ = "trace_folders"
    __table_args__ = (sa.UniqueConstraint("owner_id", "name"),)

    folder_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True, default=uuid4)
    owner_id: Mapped[str] = mapped_column(
        sa.Text, sa.ForeignKey("users.user_id", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(sa.Text, nullable=False)
    created_at: Mapped[datetime] = created_at()


class TraceFolderShare(Base):
    """A reader's access to all groups within a trace folder."""

    __tablename__ = "trace_folder_shares"
    __table_args__ = (
        sa.Index("ix_trace_folder_shares_user_id_folder_id", "user_id", "folder_id"),
    )

    folder_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("trace_folders.folder_id", ondelete="CASCADE"),
        primary_key=True,
    )
    user_id: Mapped[str] = mapped_column(
        sa.Text,
        sa.ForeignKey("users.user_id", ondelete="CASCADE"),
        primary_key=True,
    )


class TraceGroup(Base):
    """One upload and its conversion outcome; lanes may be added after upload."""

    __tablename__ = "trace_groups"
    __table_args__ = (
        sa.CheckConstraint(
            sa.column("source").in_(tuple(TraceSource)), name="source_allowed"
        ),
        sa.CheckConstraint(
            sa.column("status").in_(tuple(TraceGroupStatus)), name="status_allowed"
        ),
        sa.CheckConstraint("byte_count >= 0", name="byte_count_nonnegative"),
        sa.CheckConstraint("lane_count >= 0", name="lane_count_nonnegative"),
        digest_check("upload_manifest_digest"),
        sa.Index("ix_trace_groups_folder_id_uploaded_at", "folder_id", "uploaded_at"),
        sa.Index(
            "ix_trace_groups_look_at",
            "look_at",
            postgresql_where=sa.text("look_at IS NOT NULL"),
        ),
        sa.Index(
            "ix_trace_groups_active",
            "deployment",
            "status",
            postgresql_where=sa.text("status IN ('uploaded', 'converting')"),
        ),
    )

    group_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True, default=uuid4)
    folder_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("trace_folders.folder_id", ondelete="CASCADE"),
        nullable=False,
    )
    label: Mapped[str] = mapped_column(sa.Text, nullable=False)
    source: Mapped[TraceSource] = mapped_column(
        _TraceEnumText(TraceSource), nullable=False
    )
    status: Mapped[TraceGroupStatus] = mapped_column(
        _TraceEnumText(TraceGroupStatus),
        nullable=False,
        server_default=TraceGroupStatus.UPLOADED.value,
    )
    failure: Mapped[str | None] = mapped_column(sa.Text)
    upload_manifest_digest: Mapped[str | None] = mapped_column(sa.Text)
    lead_path: Mapped[str | None] = mapped_column(sa.Text)
    uploaded_at: Mapped[datetime] = created_at()
    byte_count: Mapped[int] = mapped_column(
        sa.BigInteger, nullable=False, server_default=sa.text("0")
    )
    lane_count: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, server_default=sa.text("0")
    )
    #: Stack deployment owning conversion; NULL until claimed by a worker pass.
    deployment: Mapped[str | None] = mapped_column(sa.Text)
    #: Cloud Run execution name running conversion; matched by `RUN_EVENTS`.
    execution: Mapped[str | None] = mapped_column(sa.Text)
    #: Next wake timestamp written by provider events and drained by the dispatcher.
    look_at: Mapped[datetime | None] = mapped_column(Timestamp)


class TraceLane(Base):
    """One agent's native trace and its optional converted ATIF in a group tree."""

    __tablename__ = "trace_lanes"
    __table_args__ = (
        sa.UniqueConstraint("group_id", "lane_id"),
        sa.ForeignKeyConstraint(
            ["group_id", "parent_lane_id"],
            ["trace_lanes.group_id", "trace_lanes.lane_id"],
            ondelete="CASCADE",
        ),
        sa.CheckConstraint(
            "parent_lane_id IS NULL OR parent_lane_id <> lane_id",
            name="parent_not_self",
        ),
        sa.CheckConstraint("depth >= 0", name="depth_nonnegative"),
        # Trace conversion (STA-283) checks ancestry and derives depth.
        # This row check enforces the lead or child shape.
        sa.CheckConstraint(
            "(parent_lane_id IS NULL AND depth = 0) OR "
            "(parent_lane_id IS NOT NULL AND depth > 0)",
            name="parent_depth_matches",
        ),
        sa.CheckConstraint("event_count >= 0", name="event_count_nonnegative"),
        sa.CheckConstraint(
            "started_at IS NULL OR ended_at IS NULL OR ended_at >= started_at",
            name="timestamps_ordered",
        ),
        digest_check("native_digest"),
        digest_check("atif_digest"),
        sa.Index(
            "uq_trace_lanes_group_lead",
            "group_id",
            unique=True,
            postgresql_where=sa.text("parent_lane_id IS NULL"),
        ),
    )

    lane_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True, default=uuid4)
    group_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("trace_groups.group_id", ondelete="CASCADE"),
        nullable=False,
    )
    parent_lane_id: Mapped[UUID | None] = mapped_column(sa.Uuid)
    agent_id: Mapped[str | None] = mapped_column(sa.Text)
    harness: Mapped[str] = mapped_column(sa.Text, nullable=False)
    native_digest: Mapped[str] = mapped_column(sa.Text, nullable=False)
    atif_digest: Mapped[str | None] = mapped_column(sa.Text)
    event_count: Mapped[int] = mapped_column(
        sa.BigInteger, nullable=False, server_default=sa.text("0")
    )
    started_at: Mapped[datetime | None] = mapped_column(Timestamp)
    ended_at: Mapped[datetime | None] = mapped_column(Timestamp)
    depth: Mapped[int] = mapped_column(sa.Integer, nullable=False)
