"""Derived viewer-scoped comparison payloads and bounded preparation leases."""

from datetime import datetime
from typing import Any
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from ge_api.db.base import Base, created_at


class ComparisonRead(Base):
    """One replaceable authorized display snapshot, never an independent evidence
    source."""

    __tablename__ = "comparison_reads"
    __table_args__ = (
        sa.UniqueConstraint("user_id", "request_key"),
        sa.CheckConstraint(
            "state IN ('pending','ready','unavailable','failed')", name="state"
        ),
        sa.Index("ix_comparison_reads_work", "available_at"),
        sa.Index("ix_comparison_reads_benchmark", "benchmark_id"),
    )
    snapshot_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True, default=uuid4)
    user_id: Mapped[str] = mapped_column(
        sa.ForeignKey("users.user_id", ondelete="CASCADE")
    )
    benchmark_id: Mapped[UUID] = mapped_column(
        sa.ForeignKey("custom_benchmarks.benchmark_id", ondelete="CASCADE")
    )
    request_key: Mapped[str] = mapped_column(sa.Text)
    group_id: Mapped[UUID | None] = mapped_column(sa.Uuid)
    partition_id: Mapped[str | None] = mapped_column(sa.Text)
    revision: Mapped[str | None] = mapped_column(sa.Text)
    offset: Mapped[int] = mapped_column(sa.Integer)
    candidate_ids: Mapped[list[str] | None] = mapped_column(ARRAY(sa.Text))
    sort: Mapped[list[str] | None] = mapped_column(ARRAY(sa.Text))
    source_version: Mapped[int] = mapped_column(
        sa.BigInteger, default=0, server_default="0"
    )
    generation: Mapped[int] = mapped_column(
        sa.BigInteger, default=1, server_default="1"
    )
    published_generation: Mapped[int] = mapped_column(
        sa.BigInteger, default=0, server_default="0"
    )
    authorization_epoch: Mapped[int] = mapped_column(sa.BigInteger)
    state: Mapped[str] = mapped_column(
        sa.Text, default="pending", server_default="pending"
    )
    document: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))
    updated_at: Mapped[datetime] = created_at()
    renewed_at: Mapped[datetime] = created_at()
    available_at: Mapped[datetime] = created_at()
    dirty_since: Mapped[datetime | None] = mapped_column(
        sa.DateTime(timezone=True), server_default=sa.func.now()
    )
    lease_id: Mapped[UUID | None] = mapped_column(sa.Uuid)
    attempts: Mapped[int] = mapped_column(sa.Integer, default=0, server_default="0")


class ComparisonSourceVersion(Base):
    """Private source counters survive the absence of any registered replica request."""

    __tablename__ = "comparison_source_versions"
    benchmark_id: Mapped[UUID] = mapped_column(
        sa.ForeignKey("custom_benchmarks.benchmark_id", ondelete="CASCADE"),
        primary_key=True,
    )
    version: Mapped[int] = mapped_column(sa.BigInteger, default=0, server_default="0")
