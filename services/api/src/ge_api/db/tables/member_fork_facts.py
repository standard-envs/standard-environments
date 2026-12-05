"""Shared canonical/custom member fork facts and viewer-private origin projections."""

from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from ge_api.db.base import Base


class BenchmarkMemberForkFact(Base):
    """One task version's source benchmark and publication readiness."""

    __tablename__ = "benchmark_member_fork_facts"

    # Avoid FK locks on task rows: the invalidation trigger and drain share this row.
    task_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True)
    source_benchmark: Mapped[str | None] = mapped_column(sa.Text)
    ready: Mapped[bool] = mapped_column(
        sa.Boolean, nullable=False, server_default=sa.false()
    )


class BenchmarkMemberForkOrigin(Base):
    """One exact viewer's fork origin, explicitly null when not visible."""

    __tablename__ = "benchmark_member_fork_origins"
    __table_args__ = (
        sa.CheckConstraint(
            "(origin IS NULL AND origin_task_id IS NULL AND latest_task_id IS NULL)"
            " OR (origin IS NOT NULL AND origin_task_id IS NOT NULL"
            " AND ((origin ->> 'latest_version') IS NULL) = (latest_task_id IS NULL))",
            name="origin_keys_match",
        ),
    )

    task_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True)
    viewer_id: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    origin_task_id: Mapped[UUID | None] = mapped_column(sa.Uuid)
    latest_task_id: Mapped[UUID | None] = mapped_column(sa.Uuid)
    origin: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB(none_as_null=True), nullable=True
    )


class BenchmarkMemberForkChange(Base):
    """One durable transition-row seed re-evaluated after its writer commits."""

    __tablename__ = "benchmark_member_fork_changes"

    ask_id: Mapped[int] = mapped_column(
        sa.BigInteger, sa.Identity(always=True), primary_key=True
    )
    source: Mapped[str] = mapped_column(sa.Text, nullable=False)
    rows: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, nullable=False)
