"""Versioned, derived display content and its durable preparation queue."""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from ge_api.db.base import Base, created_at


class TaskDisplayProjection(Base):
    """Immutable task content, separate from current authorization and gates."""

    __tablename__ = "task_display_projections"
    __table_args__ = (
        sa.CheckConstraint(
            "state IN ('pending','ready','unavailable','failed')", name="state"
        ),
    )
    task_id: Mapped[UUID] = mapped_column(
        sa.ForeignKey("tasks.task_id", ondelete="CASCADE"), primary_key=True
    )
    source_digest: Mapped[str] = mapped_column(sa.Text)
    archive_digest: Mapped[str] = mapped_column(sa.Text)
    source_revision: Mapped[str] = mapped_column(sa.Text)
    projector_version: Mapped[int] = mapped_column(sa.Integer)
    state: Mapped[str] = mapped_column(sa.Text)
    document: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))
    reason: Mapped[str | None] = mapped_column(sa.Text)
    updated_at: Mapped[datetime] = created_at()


class TrialDisplayProjection(Base):
    """One atomically published playback revision for a retained artifact scope."""

    __tablename__ = "trial_display_projections"
    __table_args__ = (
        sa.UniqueConstraint("trial_id", "artifact_path", "revision"),
        sa.CheckConstraint(
            "state IN ('pending','ready','unavailable','failed')", name="state"
        ),
    )
    trial_id: Mapped[UUID] = mapped_column(
        sa.ForeignKey("trials.trial_id", ondelete="CASCADE"), primary_key=True
    )
    artifact_path: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    revision: Mapped[str] = mapped_column(sa.Text)
    source_revision: Mapped[str] = mapped_column(sa.Text)
    projector_version: Mapped[int] = mapped_column(sa.Integer)
    scrub_version: Mapped[int] = mapped_column(sa.Integer)
    scrub_fingerprint: Mapped[str] = mapped_column(sa.Text)
    scrub_owner_id: Mapped[str | None] = mapped_column(sa.Text)
    scrub_generation: Mapped[int] = mapped_column(
        sa.BigInteger, default=0, server_default="0"
    )
    state: Mapped[str] = mapped_column(sa.Text)
    metadata_document: Mapped[dict[str, Any] | None] = mapped_column(
        "metadata", JSONB(none_as_null=True)
    )
    chunk_count: Mapped[int] = mapped_column(sa.Integer, default=0)
    total_bytes: Mapped[int] = mapped_column(sa.BigInteger, default=0)
    reason: Mapped[str | None] = mapped_column(sa.Text)
    updated_at: Mapped[datetime] = created_at()


class TrialDisplayChunk(Base):
    """An ordered UTF-8 fragment of one lossless scrubbed ATIF step."""

    __tablename__ = "trial_display_chunks"
    __table_args__ = (
        sa.ForeignKeyConstraint(
            ("trial_id", "artifact_path", "revision"),
            (
                "trial_display_projections.trial_id",
                "trial_display_projections.artifact_path",
                "trial_display_projections.revision",
            ),
            ondelete="CASCADE",
        ),
        sa.CheckConstraint("octet_length(content) <= 131072", name="content_bytes"),
        sa.CheckConstraint(
            "chunk_index >= 0 AND step_index >= 0 AND part_index >= 0 "
            "AND part_index < part_count",
            name="position",
        ),
    )
    trial_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True)
    artifact_path: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    revision: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    chunk_index: Mapped[int] = mapped_column(sa.Integer, primary_key=True)
    step_index: Mapped[int] = mapped_column(sa.Integer)
    part_index: Mapped[int] = mapped_column(sa.Integer)
    part_count: Mapped[int] = mapped_column(sa.Integer)
    content: Mapped[str] = mapped_column(sa.Text)


class DisplayProjectionJob(Base):
    """A retryable preparation request leased by a bounded background consumer."""

    __tablename__ = "display_projection_jobs"
    __table_args__ = (
        sa.CheckConstraint(
            "(task_id IS NULL) <> (trial_id IS NULL)", name="one_subject"
        ),
        sa.Index(
            "uq_display_projection_jobs_task",
            "task_id",
            unique=True,
            postgresql_where=sa.text("task_id IS NOT NULL"),
        ),
        sa.Index(
            "uq_display_projection_jobs_trial",
            "trial_id",
            unique=True,
            postgresql_where=sa.text("trial_id IS NOT NULL"),
        ),
        sa.Index("ix_display_projection_jobs_available_at", "available_at"),
    )
    job_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        primary_key=True,
        default=uuid4,
        server_default=sa.text("gen_random_uuid()"),
    )
    task_id: Mapped[UUID | None] = mapped_column(
        sa.ForeignKey("tasks.task_id", ondelete="CASCADE")
    )
    trial_id: Mapped[UUID | None] = mapped_column(
        sa.ForeignKey("trials.trial_id", ondelete="CASCADE")
    )
    available_at: Mapped[datetime] = created_at()
    lease_id: Mapped[UUID | None] = mapped_column(sa.Uuid)
    attempts: Mapped[int] = mapped_column(sa.Integer, default=0, server_default="0")
    generation: Mapped[int] = mapped_column(sa.Integer, default=1, server_default="1")
    error: Mapped[str | None] = mapped_column(sa.Text)
