"""Analyze board statistics, calculated when a run's scores change and stored; the page
reads these rows and calculates nothing."""

from datetime import datetime
from typing import Any
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from ge_api.db.base import Base, created_at


class StoredBoard:
    """The columns every stored board row shares: the trials and runs it covers, so a
    read can check the viewer, and the id its parts (the page's document) carry."""

    #: Kept across refreshes, so a refresh rewrites only the parts that changed.
    board_id: Mapped[UUID] = mapped_column(
        sa.Uuid, unique=True, default=uuid4, server_default=sa.text("gen_random_uuid()")
    )
    trial_ids: Mapped[list[UUID]] = mapped_column(ARRAY(sa.Uuid))
    run_group_ids: Mapped[list[UUID]] = mapped_column(ARRAY(sa.Uuid))
    computed_at: Mapped[datetime] = created_at()


class AnalyzeGroupStats(StoredBoard, Base):
    """One leaderboard group partition's board document, as its benchmark owner sees
    the group; the page columns are deferred, as the board read never loads them."""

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
    page: Mapped[dict[str, Any] | None] = mapped_column(JSONB, deferred=True)
    #: The tasks the page names or compares: who may read it, and their score state.
    task_ids: Mapped[list[UUID] | None] = mapped_column(ARRAY(sa.Uuid))
    #: The owner's runs the group's page names in any partition: a viewer gets the page
    #: only when they see all of them and no run the owner does not.
    named_run_group_ids: Mapped[list[UUID] | None] = mapped_column(ARRAY(sa.Uuid))
    #: Every trial the page's evidence carries, counted or not; `trial_ids` stays the
    #: board's counted set, so the board refuses no viewer for an uncounted sample.
    page_trial_ids: Mapped[list[UUID] | None] = mapped_column(ARRAY(sa.Uuid))
    #: Derived from what the page covers, so a refresh that changes the trials, runs or
    #: tasks it covers changes the id and leaves every viewer's allow list at once.
    page_id: Mapped[UUID | None] = mapped_column(sa.Uuid, index=True)
    #: The group's index in the saved list; 0 is the group a read naming none returns.
    group_position: Mapped[int | None] = mapped_column(sa.Integer)
    #: The partition a read naming none returns.
    is_default: Mapped[bool] = mapped_column(sa.Boolean, server_default=sa.false())
    #: `"<column>:asc|desc"` to the page's row indexes in that order, so a viewer sorts
    #: by choosing a list; None until the row's refresh after this column.
    page_orders: Mapped[dict[str, list[int]] | None] = mapped_column(
        JSONB, deferred=True
    )
    #: The scores the page covers have a change queued, or a failed projection.
    scores_updating: Mapped[bool] = mapped_column(sa.Boolean, server_default=sa.false())
    scores_stale: Mapped[bool] = mapped_column(sa.Boolean, server_default=sa.false())
    #: The group's entry in the groups summary, as the benchmark owner sees it.
    group_summary: Mapped[dict[str, Any] | None] = mapped_column(JSONB, deferred=True)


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


class StoredModelPage(StoredBoard):
    """A saved model setup's stored row: its Model groups page and the board over its
    groups, with the coverage a viewer must have to read the page."""

    settings_id: Mapped[UUID] = mapped_column(
        sa.ForeignKey("leaderboard_model_settings.id", ondelete="CASCADE"),
        primary_key=True,
    )
    #: The setup's whole Model groups page, usage summed; None until its first build.
    page: Mapped[dict[str, Any] | None] = mapped_column(JSONB, deferred=True)
    #: The tasks the page compares: who may read it, and their score state.
    task_ids: Mapped[list[UUID] | None] = mapped_column(ARRAY(sa.Uuid))
    #: The runs the page names: a viewer gets it only when they see all of them.
    named_run_group_ids: Mapped[list[UUID] | None] = mapped_column(ARRAY(sa.Uuid))
    #: Every trial the page's evidence carries, counted or not.
    page_trial_ids: Mapped[list[UUID] | None] = mapped_column(ARRAY(sa.Uuid))
    #: Derived from what the page covers, as `AnalyzeGroupStats.page_id` is.
    page_id: Mapped[UUID | None] = mapped_column(sa.Uuid, index=True)
    #: `"<column>:asc|desc"` to the page's row indexes in that order.
    page_orders: Mapped[dict[str, list[int]] | None] = mapped_column(
        JSONB, deferred=True
    )
    scores_updating: Mapped[bool] = mapped_column(sa.Boolean, server_default=sa.false())
    scores_stale: Mapped[bool] = mapped_column(sa.Boolean, server_default=sa.false())


class AnalyzeModelStats(StoredModelPage, Base):
    """A custom benchmark's model setup, as its benchmark owner sees the groups."""

    __tablename__ = "analyze_model_stats"
    benchmark_id: Mapped[UUID] = mapped_column(
        sa.ForeignKey("custom_benchmarks.benchmark_id", ondelete="CASCADE"), index=True
    )


class AnalyzeDatasetModelStats(StoredModelPage, Base):
    """A public dataset's model setup, shared or personal, as its preparer sees it."""

    __tablename__ = "analyze_dataset_model_stats"
    dataset_id: Mapped[UUID] = mapped_column(
        sa.ForeignKey("canonical_dataset_publications.dataset_id", ondelete="CASCADE"),
        index=True,
    )


class AnalyzeBoardPart(Base):
    """One part of a stored board's document (`services/analyze_parts.py`); a board
    row's delete trigger removes its parts, as `board_id` names a row in six tables."""

    __tablename__ = "analyze_board_parts"
    board_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True)
    part: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    digest: Mapped[str] = mapped_column(sa.Text)
    # Column `value`: Zero's bootstrap refuses publishing a column named content.
    content: Mapped[Any] = mapped_column("value", JSONB)
