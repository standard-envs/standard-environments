"""Category B: the audit trail for admin run purges (455). Job ids are plain
columns, not foreign keys, so the record never depends on the rows it names."""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import Mapped, mapped_column, relationship

from ge_api.db.base import Base, Timestamp, created_at


class RunPurge(Base):
    """One admin purge of failed/cancelled runs: who, when, and the filter."""

    __tablename__ = "run_purges"
    __table_args__ = (
        sa.CheckConstraint("older_than_days >= 0", name="older_than_days_non_negative"),
    )

    purge_id: Mapped[UUID] = mapped_column(
        sa.Uuid, primary_key=True, server_default=sa.func.gen_random_uuid()
    )
    requested_by: Mapped[str | None] = mapped_column(
        sa.Text, sa.ForeignKey("users.user_id", ondelete="SET NULL"), index=True
    )
    statuses: Mapped[list[str]] = mapped_column(ARRAY(sa.Text), nullable=False)
    lanes: Mapped[list[str] | None] = mapped_column(ARRAY(sa.Text))
    older_than_days: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    #: The exact set the admin's preview showed; `outcomes` covers every one.
    job_ids: Mapped[list[UUID]] = mapped_column(
        ARRAY(sa.Uuid), nullable=False, server_default="{}"
    )
    bucket_objects_deleted: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, server_default="0"
    )
    local_bytes_freed: Mapped[int] = mapped_column(
        sa.BigInteger, nullable=False, server_default="0"
    )
    created_at: Mapped[datetime] = created_at()

    outcomes: Mapped[list[RunPurgeJobOutcome]] = relationship(
        back_populates="purge",
        cascade="all, delete-orphan",
        lazy="selectin",
        order_by="RunPurgeJobOutcome.job_id",
    )


class RunPurgePreviewToken(Base):
    """One persisted admin or owner preview, consumed once across API replicas.
    A null owner retains the admin scope; expiry bounds unused tokens."""

    __tablename__ = "run_purge_previews"

    #: sha256 of the token; the token itself is never stored.
    token_sha256: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    owner_id: Mapped[str | None] = mapped_column(sa.Text)
    statuses: Mapped[list[str]] = mapped_column(ARRAY(sa.Text), nullable=False)
    lanes: Mapped[list[str] | None] = mapped_column(ARRAY(sa.Text))
    older_than_days: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    job_ids: Mapped[list[UUID]] = mapped_column(ARRAY(sa.Uuid), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(Timestamp, nullable=False)


class RunPurgeJobOutcome(Base):
    """One purged job's result: which step it reached, and why it stopped."""

    __tablename__ = "run_purge_job_outcomes"

    purge_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("run_purges.purge_id", ondelete="CASCADE"),
        primary_key=True,
    )
    job_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True)
    lane: Mapped[str] = mapped_column(sa.Text, nullable=False)
    purged: Mapped[bool] = mapped_column(sa.Boolean, nullable=False)
    bucket_objects_deleted: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    local_bytes_freed: Mapped[int] = mapped_column(sa.BigInteger, nullable=False)
    #: Null when `purged` is true, or the job was already ineligible at purge
    #: time (`reason` alone says why).
    failed_step: Mapped[str | None] = mapped_column(sa.Text)
    reason: Mapped[str | None] = mapped_column(sa.Text)

    purge: Mapped[RunPurge] = relationship(back_populates="outcomes")
