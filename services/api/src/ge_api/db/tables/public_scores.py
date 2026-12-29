"""Public leaderboard evidence and derived search metrics."""

from datetime import datetime
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from ge_api.db.base import Base, created_at


class _Snapshot:
    """One source revision with normalized scores and optional measured duration."""

    source_adapter: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    source_url: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    source_revision: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    score_unit: Mapped[str] = mapped_column(sa.Text)
    model_count: Mapped[int] = mapped_column(sa.Integer)
    strongest_model: Mapped[str] = mapped_column(sa.Text)
    strongest_score: Mapped[float] = mapped_column(sa.Double)
    weakest_model: Mapped[str] = mapped_column(sa.Text)
    weakest_score: Mapped[float] = mapped_column(sa.Double)
    mean_score: Mapped[float] = mapped_column(sa.Double)
    median_score: Mapped[float] = mapped_column(sa.Double)
    per_model_scores: Mapped[dict[str, float]] = mapped_column(JSONB)
    typical_runtime_sec: Mapped[float | None] = mapped_column(sa.Double)
    runtime_field_name: Mapped[str | None] = mapped_column(sa.Text)
    runtime_unit: Mapped[str | None] = mapped_column(sa.Text)
    imported_at: Mapped[datetime] = created_at()


class _Metrics:
    """One audience's empirical scores and observed runtime."""

    audience: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    source: Mapped[str] = mapped_column(sa.Text)
    model_count: Mapped[int] = mapped_column(sa.Integer)
    strongest_score: Mapped[float | None] = mapped_column(sa.Double)
    weakest_score: Mapped[float | None] = mapped_column(sa.Double)
    mean_score: Mapped[float | None] = mapped_column(sa.Double)
    difficulty_band: Mapped[str | None] = mapped_column(sa.Text)
    typical_runtime_sec: Mapped[float | None] = mapped_column(sa.Double)
    updated_at: Mapped[datetime] = created_at()


def _task_version() -> sa.ForeignKeyConstraint:
    """Pin the task digest so a new version cannot inherit existing evidence."""
    return sa.ForeignKeyConstraint(
        ("task_id", "digest"), ("tasks.task_id", "tasks.digest"), ondelete="CASCADE"
    )


def _publication() -> Mapped[UUID]:
    """Key benchmark evidence by its canonical publication."""
    return mapped_column(
        sa.Uuid,
        sa.ForeignKey("canonical_dataset_publications.dataset_id", ondelete="CASCADE"),
        primary_key=True,
    )


def _snapshot_checks() -> tuple[sa.CheckConstraint, ...]:
    """Build independent check constraints for each snapshot table."""
    return (
        sa.CheckConstraint(
            "source_adapter ~ '[^[:space:]]' AND source_revision ~ '[^[:space:]]' "
            "AND source_url ~* '^https?://[^/@?#[:space:]]+([/?#][^[:space:]]*)?$'",
            name="provenance",
        ),
        sa.CheckConstraint(
            "score_unit IN ('pass_rate', 'binary_pass', "
            "'normalized_0_1', 'raw_bounded')",
            name="score_unit",
        ),
        sa.CheckConstraint(
            "model_count >= 1 AND strongest_score BETWEEN 0 AND 1 "
            "AND weakest_score BETWEEN 0 AND 1 AND weakest_score <= strongest_score "
            "AND mean_score BETWEEN 0 AND 1 AND median_score BETWEEN 0 AND 1 "
            "AND mean_score BETWEEN weakest_score AND strongest_score "
            "AND median_score BETWEEN weakest_score AND strongest_score",
            name="scores",
        ),
        sa.CheckConstraint(
            "public_score_models_valid(per_model_scores, score_unit, model_count, "
            "strongest_model, strongest_score, weakest_model, weakest_score)",
            name="models",
        ),
        sa.CheckConstraint(
            "(typical_runtime_sec IS NULL AND runtime_field_name IS NULL "
            "AND runtime_unit IS NULL) OR "
            "(typical_runtime_sec IS NOT NULL AND typical_runtime_sec > 0 "
            "AND typical_runtime_sec < 'Infinity'::float8 "
            "AND runtime_field_name IS NOT NULL "
            "AND runtime_field_name ~ '[^[:space:]]' "
            "AND runtime_unit IS NOT NULL "
            "AND runtime_unit IN ('nanoseconds', 'milliseconds', 'seconds', "
            "'minutes', 'hours'))",
            name="runtime",
        ),
    )


def _metrics_checks() -> tuple[sa.CheckConstraint, ...]:
    """Build independent check constraints for each metrics table."""
    return (
        sa.CheckConstraint("audience IN ('public', 'signed_in')", name="audience"),
        sa.CheckConstraint(
            "source IN ('internal_ge', 'public_leaderboard', 'blended')",
            name="source",
        ),
        sa.CheckConstraint(
            "(model_count = 0 AND strongest_score IS NULL AND weakest_score IS NULL "
            "AND mean_score IS NULL AND difficulty_band IS NULL "
            "AND typical_runtime_sec IS NOT NULL) OR "
            "(model_count >= 1 AND strongest_score IS NOT NULL "
            "AND weakest_score IS NOT NULL AND mean_score IS NOT NULL "
            "AND weakest_score >= 0 AND weakest_score <= mean_score "
            "AND mean_score <= strongest_score AND strongest_score <= 1 "
            "AND (difficulty_band IS NULL OR difficulty_band ~ '[^[:space:]]'))",
            name="evidence",
        ),
        sa.CheckConstraint(
            "typical_runtime_sec > 0 AND typical_runtime_sec < 'Infinity'::float8",
            name="runtime",
        ),
    )


class TaskPublicScoreSnapshot(_Snapshot, Base):
    """Public scores for an exact task version under its upstream labels."""

    __tablename__ = "task_public_score_snapshots"
    __table_args__ = (
        _task_version(),
        *_snapshot_checks(),
        sa.CheckConstraint(
            "benchmark ~ '[^[:space:]]' AND task_name ~ '[^[:space:]]'",
            name="labels",
        ),
    )

    task_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True)
    digest: Mapped[str] = mapped_column(sa.Text)
    benchmark: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    task_name: Mapped[str] = mapped_column(sa.Text)


class BenchmarkPublicScoreSnapshot(_Snapshot, Base):
    """A leaderboard split or, when split_name is empty, a benchmark total."""

    __tablename__ = "benchmark_public_score_snapshots"
    __table_args__ = (
        *_snapshot_checks(),
        sa.CheckConstraint(
            "split_name = '' OR split_name ~ '[^[:space:]]'", name="split"
        ),
    )

    dataset_id: Mapped[UUID] = _publication()
    split_name: Mapped[str] = mapped_column(
        sa.Text, primary_key=True, server_default=sa.text("''")
    )


class TaskSearchMetric(_Metrics, Base):
    """Search metrics for one exact task version and audience."""

    __tablename__ = "task_search_metrics"
    __table_args__ = (_task_version(), *_metrics_checks())

    task_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True)
    digest: Mapped[str] = mapped_column(sa.Text)


class BenchmarkSearchMetric(_Metrics, Base):
    """Publication metrics with the task coverage of the score evidence."""

    __tablename__ = "benchmark_search_metrics"
    __table_args__ = (
        *_metrics_checks(),
        sa.CheckConstraint(
            "scored_task_count >= 0 AND scored_task_count <= total_task_count",
            name="coverage",
        ),
    )

    dataset_id: Mapped[UUID] = _publication()
    scored_task_count: Mapped[int] = mapped_column(sa.Integer)
    total_task_count: Mapped[int] = mapped_column(sa.Integer)
