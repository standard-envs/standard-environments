"""Analyze board statistics, calculated when a run's scores change and stored; the page
reads these rows and calculates nothing."""

from datetime import datetime
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from ge_api.db.base import Base, created_at


class AnalyzeGroupStats(Base):
    """One leaderboard group partition's board document, as its benchmark owner sees
    the group, with the trials and runs it covers so a read can check the viewer."""

    __tablename__ = "analyze_group_stats"
    benchmark_id: Mapped[UUID] = mapped_column(
        sa.ForeignKey("custom_benchmarks.benchmark_id", ondelete="CASCADE"),
        primary_key=True,
    )
    group_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True)
    #: The group's version partition; empty for a legacy group's current revision.
    partition_id: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    revision: Mapped[str | None] = mapped_column(sa.Text)
    trial_ids: Mapped[list[UUID]] = mapped_column(ARRAY(sa.Uuid))
    run_group_ids: Mapped[list[UUID]] = mapped_column(ARRAY(sa.Uuid))
    document: Mapped[dict[str, Any]] = mapped_column(JSONB)
    computed_at: Mapped[datetime] = created_at()


class AnalyzeJudgeStats(Base):
    """A benchmark's agreement between every two graders of a case across its groups,
    paired by the case the tasks name and by model, agent and effort."""

    __tablename__ = "analyze_judge_stats"
    benchmark_id: Mapped[UUID] = mapped_column(
        sa.ForeignKey("custom_benchmarks.benchmark_id", ondelete="CASCADE"),
        primary_key=True,
    )
    trial_ids: Mapped[list[UUID]] = mapped_column(ARRAY(sa.Uuid))
    run_group_ids: Mapped[list[UUID]] = mapped_column(ARRAY(sa.Uuid))
    document: Mapped[dict[str, Any]] = mapped_column(JSONB)
    computed_at: Mapped[datetime] = created_at()
