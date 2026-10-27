"""Analyze board statistics, calculated when a run's scores change and stored; the page
reads these rows and calculates nothing."""

from datetime import datetime
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from ge_api.db.base import Base, created_at


class StoredBoard:
    """The columns every stored board row shares: the trials and runs it covers, so a
    read can check the viewer, and the document the page draws."""

    trial_ids: Mapped[list[UUID]] = mapped_column(ARRAY(sa.Uuid))
    run_group_ids: Mapped[list[UUID]] = mapped_column(ARRAY(sa.Uuid))
    document: Mapped[dict[str, Any]] = mapped_column(JSONB)
    computed_at: Mapped[datetime] = created_at()


class AnalyzeGroupStats(StoredBoard, Base):
    """One leaderboard group partition's board document, as its benchmark owner sees
    the group."""

    __tablename__ = "analyze_group_stats"
    benchmark_id: Mapped[UUID] = mapped_column(
        sa.ForeignKey("custom_benchmarks.benchmark_id", ondelete="CASCADE"),
        primary_key=True,
    )
    group_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True)
    #: The group's version partition; empty for a legacy group's current revision.
    partition_id: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    revision: Mapped[str | None] = mapped_column(sa.Text)
    #: The partition's whole ranked leaderboard page, usage summed; None for a row
    #: stored before pages, until its next refresh.
    page: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    #: The tasks the page names or compares: who may read it, and their score state.
    task_ids: Mapped[list[UUID] | None] = mapped_column(ARRAY(sa.Uuid))


class AnalyzeJudgeStats(StoredBoard, Base):
    """A benchmark's agreement between every two graders of a case across its groups,
    paired by the case the tasks name and by model, agent and effort."""

    __tablename__ = "analyze_judge_stats"
    benchmark_id: Mapped[UUID] = mapped_column(
        sa.ForeignKey("custom_benchmarks.benchmark_id", ondelete="CASCADE"),
        primary_key=True,
    )


class AnalyzeDatasetStats(StoredBoard, Base):
    """A public dataset's board over its community pool, keyed like a custom group's
    so a later saved public group is one more row; the whole pool is `group_id`."""

    __tablename__ = "analyze_dataset_stats"
    dataset_id: Mapped[UUID] = mapped_column(
        sa.ForeignKey(
            "canonical_dataset_publications.dataset_id",
            ondelete="CASCADE",
            name="fk_analyze_dataset_stats_dataset",
        ),
        primary_key=True,
    )
    group_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True)
    partition_id: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    revision: Mapped[str | None] = mapped_column(sa.Text)


class AnalyzeDatasetJudgeStats(StoredBoard, Base):
    """A public dataset's agreement between every two graders of a case on its board."""

    __tablename__ = "analyze_dataset_judge_stats"
    dataset_id: Mapped[UUID] = mapped_column(
        sa.ForeignKey(
            "canonical_dataset_publications.dataset_id",
            ondelete="CASCADE",
            name="fk_analyze_dataset_judge_stats_dataset",
        ),
        primary_key=True,
    )
