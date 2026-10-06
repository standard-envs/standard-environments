"""Private immutable source snapshots, conversion receipts, and sharing intent."""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from ge_api.db.base import Base, Timestamp, created_at, digest_check


class Skill2EnvSource(Base):
    """An owner's immutable selected skill snapshot."""

    __tablename__ = "skill2env_sources"
    __table_args__ = (digest_check("manifest_digest"),)
    source_id: Mapped[UUID] = mapped_column(
        sa.Uuid, primary_key=True, server_default=sa.func.gen_random_uuid()
    )
    owner_id: Mapped[str] = mapped_column(
        sa.Text,
        sa.ForeignKey("users.user_id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    manifest_digest: Mapped[str] = mapped_column(sa.Text, nullable=False)
    snapshot: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    created_at: Mapped[datetime] = created_at()


class Skill2EnvGeneration(Base):
    """One durable conversion linked to its existing job lifecycle."""

    __tablename__ = "skill2env_generations"
    __table_args__ = (sa.UniqueConstraint("owner_id", "idempotency_key"),)
    generation_id: Mapped[UUID] = mapped_column(
        sa.Uuid, primary_key=True, server_default=sa.func.gen_random_uuid()
    )
    job_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("job_submissions.job_id", ondelete="RESTRICT"),
        nullable=False,
        unique=True,
    )
    source_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("skill2env_sources.source_id", ondelete="RESTRICT"),
        nullable=False,
    )
    owner_id: Mapped[str] = mapped_column(
        sa.Text,
        sa.ForeignKey("users.user_id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    idempotency_key: Mapped[str] = mapped_column(sa.Text, nullable=False)
    options: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    stage: Mapped[str] = mapped_column(sa.Text, nullable=False, server_default="queued")
    candidates: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, nullable=False, server_default="[]"
    )
    error: Mapped[str | None] = mapped_column(sa.Text)
    created_at: Mapped[datetime] = created_at()
    updated_at: Mapped[datetime] = mapped_column(
        Timestamp, nullable=False, server_default=sa.func.now()
    )
    completed_at: Mapped[datetime | None] = mapped_column(Timestamp)


class Skill2EnvTaskOrigin(Base):
    """Exact-version lineage; runtime validation grants no publication approval."""

    __tablename__ = "skill2env_task_origins"
    __table_args__ = (
        sa.ForeignKeyConstraint(
            ("task_id", "digest"),
            ("tasks.task_id", "tasks.digest"),
            ondelete="RESTRICT",
        ),
        digest_check("digest"),
        digest_check("evidence_digest"),
    )
    task_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True)
    digest: Mapped[str] = mapped_column(sa.Text, nullable=False)
    generation_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("skill2env_generations.generation_id", ondelete="RESTRICT"),
        nullable=False,
    )
    source_task_id: Mapped[UUID | None] = mapped_column(
        sa.Uuid, sa.ForeignKey("tasks.task_id", ondelete="RESTRICT")
    )
    evidence_digest: Mapped[str | None] = mapped_column(sa.Text)
    validated_at: Mapped[datetime | None] = mapped_column(Timestamp)
    security_approved_at: Mapped[datetime | None] = mapped_column(Timestamp)
    created_at: Mapped[datetime] = created_at()


class Skill2EnvShareRequest(Base):
    """Owner intent for one version and an explicit, optional trial selection."""

    __tablename__ = "skill2env_share_requests"
    __table_args__ = (
        sa.ForeignKeyConstraint(
            ("task_id", "digest"),
            ("tasks.task_id", "tasks.digest"),
            ondelete="RESTRICT",
        ),
        sa.CheckConstraint("status IN ('pending', 'withdrawn')", name="status"),
    )
    request_id: Mapped[UUID] = mapped_column(
        sa.Uuid, primary_key=True, server_default=sa.func.gen_random_uuid()
    )
    owner_id: Mapped[str] = mapped_column(
        sa.Text, sa.ForeignKey("users.user_id", ondelete="RESTRICT"), nullable=False
    )
    task_id: Mapped[UUID] = mapped_column(sa.Uuid, nullable=False, index=True)
    digest: Mapped[str] = mapped_column(sa.Text, nullable=False)
    selected_trial_ids: Mapped[list[UUID]] = mapped_column(
        ARRAY(sa.Uuid), nullable=False, server_default="{}"
    )
    status: Mapped[str] = mapped_column(
        sa.Text, nullable=False, server_default="pending"
    )
    created_at: Mapped[datetime] = created_at()
    withdrawn_at: Mapped[datetime | None] = mapped_column(Timestamp)
