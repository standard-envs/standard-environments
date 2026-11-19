"""Rounds a custom-benchmark rebuild stored for a covered reader."""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from ge_api.db.base import Base, created_at


class StoredBenchmarkRounds(Base):
    """The rounds one rebuild stored for a benchmark, built in the owner's principal.

    A read with no row is still served live.
    """

    __tablename__ = "stored_benchmark_rounds"

    benchmark_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("custom_benchmarks.benchmark_id", ondelete="CASCADE"),
        primary_key=True,
    )
    computed_at: Mapped[datetime] = created_at()
    unattributed_failures: Mapped[list[Any]] = mapped_column(JSONB, nullable=False)
    trial_ids: Mapped[list[UUID]] = mapped_column(ARRAY(sa.Uuid), nullable=False)
    run_group_ids: Mapped[list[UUID]] = mapped_column(ARRAY(sa.Uuid), nullable=False)
    named_run_group_ids: Mapped[list[UUID]] = mapped_column(
        ARRAY(sa.Uuid), nullable=False
    )
    task_ids: Mapped[list[UUID]] = mapped_column(ARRAY(sa.Uuid), nullable=False)
    page_trial_ids: Mapped[list[UUID]] = mapped_column(ARRAY(sa.Uuid), nullable=False)


class StoredBenchmarkRoundRow(Base):
    """One stored round: its page payload and the columns the page orders by."""

    __tablename__ = "stored_benchmark_round_rows"

    benchmark_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("stored_benchmark_rounds.benchmark_id", ondelete="CASCADE"),
        primary_key=True,
    )
    config_digest: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    round_pool: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    round_number: Mapped[int] = mapped_column(sa.Integer, primary_key=True)
    group_id: Mapped[UUID] = mapped_column(sa.Uuid, nullable=False)
    complete: Mapped[bool] = mapped_column(sa.Boolean, nullable=False)
    score: Mapped[float] = mapped_column(sa.Float, nullable=False)
    completed_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), nullable=False
    )
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
