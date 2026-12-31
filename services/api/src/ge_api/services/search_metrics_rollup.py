"""Audience-separated rollup service for task and benchmark search metrics."""

from __future__ import annotations

import logging
import math
import time
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime
from itertools import batched
from statistics import mean
from typing import Any, Literal
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import Insert
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from ge_api.db.base import uuid_array
from ge_api.db.tables import (
    BenchmarkPublicScoreSnapshot,
    BenchmarkSearchMetric,
    CanonicalDatasetPublication,
    CanonicalDatasetTask,
    JobSubmission,
    RunListKey,
    Task,
    TaskPublicScoreSnapshot,
    TaskSearchMetric,
    Trial,
)
from ge_api.db.tables.score_projection import TrialOutcome
from ge_api.services.agent_receipts import replaced_by_retry
from ge_api.services.dataset_filters import current_publication_ids, member_task_join
from ge_api.services.gate import NOP_AGENT, ORACLE_AGENT
from ge_api.services.run_visibility import (
    account_run_keys,
    audience_keys,
    pinned_version_of,
    run_family,
)
from ge_api.services.task_run_times import (
    RunTimes,
    bulk_task_run_times,
    spread,
    task_run_times,
    trial_agent_worked,
)

logger = logging.getLogger(__name__)

MetricAudience = Literal["public", "signed_in"]
MetricSource = Literal["internal_ge", "public_leaderboard", "blended"]

#: Audiences materialized into `task_search_metrics` and `benchmark_search_metrics`.
METRIC_AUDIENCES: tuple[MetricAudience, ...] = ("public", "signed_in")
#: Minimum distinct scored models needed to assign an empirical difficulty band.
MIN_DIFFICULTY_MODEL_COUNT = 2
#: Minimum scored-task fraction required to assign a member-derived benchmark band.
MIN_BENCHMARK_DIFFICULTY_COVERAGE = 0.5
#: Inclusive lower `mean_score` boundary for `"easy"` empirical difficulty.
DIFFICULTY_EASY_MIN_MEAN = 0.70
#: Inclusive lower `mean_score` boundary for `"medium"` empirical difficulty.
DIFFICULTY_MEDIUM_MIN_MEAN = 0.35
#: Control harnesses excluded from model score aggregation.
_CONTROL_AGENTS: tuple[str, ...] = (NOP_AGENT, ORACLE_AGENT)
#: Statement chunk size keeping parameters well below asyncpg's 32,767 bind limit.
UPSERT_BATCH_SIZE = 500
#: Task ID chunk size for `task_run_times` and internal score batch queries.
QUERY_TASK_BATCH_SIZE = 5000
#: Shared advisory lock key serializing `build_zero_search` and CLI rollup `--apply`.
ROLLUP_ADVISORY_LOCK_KEY = "zero-search-build"

_TASK_DATA_COLUMNS = (
    "digest",
    "source",
    "model_count",
    "strongest_score",
    "weakest_score",
    "mean_score",
    "difficulty_band",
    "typical_runtime_sec",
)
_BENCHMARK_DATA_COLUMNS = (
    "source",
    "model_count",
    "strongest_score",
    "weakest_score",
    "mean_score",
    "difficulty_band",
    "typical_runtime_sec",
    "scored_task_count",
    "total_task_count",
)


class RollupBenchmarkNotFoundError(LookupError):
    """Raised when `--benchmark` names no current canonical publication."""


@dataclass(frozen=True, slots=True)
class SnapshotEvidence:
    """One public leaderboard snapshot row loaded for deterministic merging."""

    source_key: tuple[str, ...]
    imported_at: datetime
    source_revision: str
    per_model_scores: Mapping[str, float]
    typical_runtime_sec: float | None = None


@dataclass(frozen=True, slots=True)
class PublicEvidence:
    """Merged public leaderboard per-model scores and median positive runtime."""

    model_scores: Mapping[str, float]
    typical_runtime_sec: float | None = None


@dataclass(frozen=True, slots=True)
class TaskMetricRow:
    """One materialized `task_search_metrics` row."""

    task_id: UUID
    digest: str
    audience: MetricAudience
    source: MetricSource
    model_count: int
    strongest_score: float | None
    weakest_score: float | None
    mean_score: float | None
    difficulty_band: str | None
    typical_runtime_sec: float | None

    @property
    def key(self) -> tuple[UUID, MetricAudience]:
        """Primary key `(task_id, audience)`."""
        return (self.task_id, self.audience)

    def data_tuple(self) -> tuple[Any, ...]:
        """Comparable tuple of all non-key, non-timestamp data columns."""
        return tuple(getattr(self, col) for col in _TASK_DATA_COLUMNS)

    def to_values(self) -> dict[str, Any]:
        """Column mapping for PostgreSQL upsert statements."""
        return asdict(self)


@dataclass(frozen=True, slots=True)
class BenchmarkMetricRow:
    """One materialized `benchmark_search_metrics` row."""

    dataset_id: UUID
    audience: MetricAudience
    source: MetricSource
    model_count: int
    strongest_score: float | None
    weakest_score: float | None
    mean_score: float | None
    difficulty_band: str | None
    typical_runtime_sec: float | None
    scored_task_count: int
    total_task_count: int

    @property
    def key(self) -> tuple[UUID, MetricAudience]:
        """Primary key `(dataset_id, audience)`."""
        return (self.dataset_id, self.audience)

    def data_tuple(self) -> tuple[Any, ...]:
        """Comparable tuple of all non-key, non-timestamp data columns."""
        return tuple(getattr(self, col) for col in _BENCHMARK_DATA_COLUMNS)

    def to_values(self) -> dict[str, Any]:
        """Column mapping for PostgreSQL upsert statements."""
        return asdict(self)


@dataclass(frozen=True, slots=True)
class TaskMetricComputation:
    """Computed task metric row paired with per-model scores for benchmark rollup."""

    row: TaskMetricRow
    model_scores: Mapping[str, float]
    used_internal_scores: bool
    used_public_scores: bool
    runtime_source: Literal["internal_ge", "public_leaderboard"] | None


@dataclass(slots=True)
class AudienceRollupCounts:
    """Change and coverage counts for one metric surface and audience."""

    total: int = 0
    inserted: int = 0
    updated: int = 0
    unchanged: int = 0
    deleted: int = 0
    scored: int = 0
    runtime_only: int = 0

    def as_json(self) -> dict[str, int]:
        """Serialize counts into a deterministic JSON dictionary."""
        return asdict(self)


@dataclass(slots=True)
class SearchMetricsRollupReport:
    """Summary of one dry-run or applied search metrics rollup pass."""

    applied: bool
    benchmark: str | None = None
    task_metrics: dict[MetricAudience, AudienceRollupCounts] = field(
        default_factory=lambda: {a: AudienceRollupCounts() for a in METRIC_AUDIENCES}
    )
    benchmark_metrics: dict[MetricAudience, AudienceRollupCounts] = field(
        default_factory=lambda: {a: AudienceRollupCounts() for a in METRIC_AUDIENCES}
    )

    def as_json(self) -> dict[str, Any]:
        """Serialize the report for `ge-ingest search-metrics rollup` output."""
        return {
            "applied": self.applied,
            "benchmark": self.benchmark,
            "benchmark_metrics": {
                a: self.benchmark_metrics[a].as_json() for a in METRIC_AUDIENCES
            },
            "task_metrics": {
                a: self.task_metrics[a].as_json() for a in METRIC_AUDIENCES
            },
        }


@dataclass(frozen=True, slots=True)
class SearchMetricsRollupPlan:
    """Planned metric diffs computed from one consistent read snapshot."""

    report: SearchMetricsRollupReport
    task_upserts: tuple[TaskMetricRow, ...]
    stale_tasks: tuple[tuple[UUID, MetricAudience], ...]
    benchmark_upserts: tuple[BenchmarkMetricRow, ...]
    stale_benchmarks: tuple[tuple[UUID, MetricAudience], ...]

    @property
    def has_changes(self) -> bool:
        """Whether applying this plan writes any task or benchmark metric row."""
        return bool(
            self.task_upserts
            or self.stale_tasks
            or self.benchmark_upserts
            or self.stale_benchmarks
        )


def audience_run_keys(audience: MetricAudience) -> tuple[str, ...]:
    """Return the stored `run_list_keys` permitted for *audience*."""
    if audience == "public":
        return tuple(audience_keys(None))
    if audience == "signed_in":
        return tuple(account_run_keys())
    raise ValueError(f"unsupported metric audience: {audience!r}")


def normalize_model_key(raw: str | None) -> str | None:
    """Canonicalize a model identifier to its trimmed, casefolded bare model name."""
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if not cleaned:
        return None
    bare = cleaned.rsplit("/", 1)[-1].strip()
    return (bare or cleaned).casefold()


def resolve_trial_model_key(
    *,
    resolved_model_name: str | None,
    model_name: str | None,
    eval_config_model_name: str | None,
    model_provider: str | None = None,
) -> str | None:
    """Resolve one internal GE trial's model through `normalize_model_key`."""
    _ = model_provider
    for candidate in (resolved_model_name, model_name, eval_config_model_name):
        if (normalized := normalize_model_key(candidate)) is not None:
            return normalized
    return None


def _valid_score(value: object) -> float | None:
    """Return *value* as a finite float in `[0, 1]`, or `None` when out of range."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) and 0.0 <= number <= 1.0 else None


def _positive_finite(value: object) -> float | None:
    """Return *value* as a positive finite float, or `None` otherwise."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) and number > 0.0 else None


def _score_summary(scores: Sequence[float]) -> tuple[float, float, float]:
    """Return `(strongest, weakest, clamped_mean)` guarding IEEE-754 float drift."""
    strongest, weakest = max(scores), min(scores)
    return strongest, weakest, min(strongest, max(weakest, float(mean(scores))))


def _resolve_source(used_internal: bool, used_public: bool) -> MetricSource:
    """Map internal and public contributor flags to the closed `source` vocabulary."""
    if used_internal and used_public:
        return "blended"
    return "internal_ge" if used_internal else "public_leaderboard"


def classify_difficulty_band(
    mean_score: float | None,
    model_count: int,
    *,
    coverage_ratio: float | None = None,
) -> str | None:
    """Assign an empirical difficulty band only when model and task coverage suffice."""
    if mean_score is None or model_count < MIN_DIFFICULTY_MODEL_COUNT:
        return None
    if (
        coverage_ratio is not None
        and coverage_ratio < MIN_BENCHMARK_DIFFICULTY_COVERAGE
    ):
        return None
    if mean_score >= DIFFICULTY_EASY_MIN_MEAN:
        return "easy"
    return "medium" if mean_score >= DIFFICULTY_MEDIUM_MIN_MEAN else "hard"


def select_active_snapshots(
    snapshots: Sequence[SnapshotEvidence],
) -> tuple[SnapshotEvidence, ...]:
    """Keep the newest revision per source key by `(imported_at, source_revision)`."""
    newest: dict[tuple[str, ...], SnapshotEvidence] = {}
    for snap in snapshots:
        current = newest.get(snap.source_key)
        if current is None or (snap.imported_at, snap.source_revision) > (
            current.imported_at,
            current.source_revision,
        ):
            newest[snap.source_key] = snap
    return tuple(newest[key] for key in sorted(newest))


def aggregate_public_snapshots(
    snapshots: Sequence[SnapshotEvidence],
) -> PublicEvidence:
    """Merge active public snapshots by normalized model key and median runtime."""
    active = select_active_snapshots(snapshots)
    if not active:
        return PublicEvidence(model_scores={}, typical_runtime_sec=None)
    scores_by_model: dict[str, list[float]] = defaultdict(list)
    runtimes: list[float] = []
    for snap in active:
        per_snap: dict[str, list[float]] = defaultdict(list)
        for raw_model, raw_score in snap.per_model_scores.items():
            model_key = normalize_model_key(raw_model)
            score = _valid_score(raw_score)
            if model_key is not None and score is not None:
                per_snap[model_key].append(score)
        for model_key, values in per_snap.items():
            scores_by_model[model_key].append(float(mean(values)))
        if (runtime := _positive_finite(snap.typical_runtime_sec)) is not None:
            runtimes.append(runtime)
    merged = {
        k: min(1.0, max(0.0, float(mean(v))))
        for k, v in sorted(scores_by_model.items())
    }
    return PublicEvidence(merged, spread(runtimes)[0] if runtimes else None)


def compute_task_metric(
    task_id: UUID,
    digest: str,
    audience: MetricAudience,
    *,
    internal_scores: Mapping[str, float],
    internal_runtime_sec: float | None,
    public_evidence: PublicEvidence,
) -> TaskMetricComputation | None:
    """Blend internal GE and public snapshot evidence into one task metric row."""
    clean_internal = {
        k: s
        for raw_k, raw_s in internal_scores.items()
        if (k := normalize_model_key(raw_k)) is not None
        and (s := _valid_score(raw_s)) is not None
    }
    merged_scores = dict(clean_internal)
    used_public_scores = False
    for raw_k, raw_s in public_evidence.model_scores.items():
        k, s = normalize_model_key(raw_k), _valid_score(raw_s)
        if k is not None and s is not None and k not in merged_scores:
            merged_scores[k] = s
            used_public_scores = True
    used_internal_scores = bool(clean_internal)

    runtime_source: Literal["internal_ge", "public_leaderboard"] | None = None
    typical_runtime_sec: float | None = None
    if (rt := _positive_finite(internal_runtime_sec)) is not None:
        typical_runtime_sec, runtime_source = rt, "internal_ge"
    elif (rt := _positive_finite(public_evidence.typical_runtime_sec)) is not None:
        typical_runtime_sec, runtime_source = rt, "public_leaderboard"

    used_internal = used_internal_scores or runtime_source == "internal_ge"
    used_public = used_public_scores or runtime_source == "public_leaderboard"
    if not used_internal and not used_public:
        return None
    source = _resolve_source(used_internal, used_public)

    if not merged_scores:
        row = TaskMetricRow(
            task_id,
            digest,
            audience,
            source,
            0,
            None,
            None,
            None,
            None,
            typical_runtime_sec,
        )
        return TaskMetricComputation(row, {}, False, False, runtime_source)

    strongest, weakest, mean_score = _score_summary(list(merged_scores.values()))
    row = TaskMetricRow(
        task_id,
        digest,
        audience,
        source,
        len(merged_scores),
        strongest,
        weakest,
        mean_score,
        classify_difficulty_band(mean_score, len(merged_scores)),
        typical_runtime_sec,
    )
    return TaskMetricComputation(
        row, merged_scores, used_internal_scores, used_public_scores, runtime_source
    )


def compute_benchmark_metric(
    dataset_id: UUID,
    audience: MetricAudience,
    *,
    total_task_count: int,
    member_computations: Sequence[TaskMetricComputation],
    benchmark_public_evidence: PublicEvidence,
) -> BenchmarkMetricRow | None:
    """Roll up member task metrics and total benchmark snapshots for one audience."""
    scored_members = [item for item in member_computations if item.model_scores]
    scored_task_count = len(scored_members)
    coverage_ratio = (
        scored_task_count / total_task_count if total_task_count > 0 else 0.0
    )

    by_model: dict[str, list[float]] = defaultdict(list)
    for item in scored_members:
        for model_key, score in item.model_scores.items():
            by_model[model_key].append(score)
    member_scores = {
        k: min(1.0, max(0.0, float(mean(v)))) for k, v in sorted(by_model.items())
    }
    member_used_int = any(item.used_internal_scores for item in scored_members)
    member_used_pub = any(item.used_public_scores for item in scored_members)

    member_runtimes = [
        item.row.typical_runtime_sec
        for item in member_computations
        if item.row.typical_runtime_sec is not None
    ]
    used_int_rt = used_pub_rt = False
    typical_runtime_sec: float | None = None
    if member_runtimes:
        typical_runtime_sec = spread(member_runtimes)[0]
        used_int_rt = any(
            i.runtime_source == "internal_ge" for i in member_computations
        )
        used_pub_rt = any(
            i.runtime_source == "public_leaderboard" for i in member_computations
        )
    elif rt := _positive_finite(benchmark_public_evidence.typical_runtime_sec):
        typical_runtime_sec, used_pub_rt = rt, True

    snap_scores = dict(benchmark_public_evidence.model_scores)
    if scored_task_count == 0 and not snap_scores:
        if typical_runtime_sec is None:
            return None
        return BenchmarkMetricRow(
            dataset_id,
            audience,
            _resolve_source(used_int_rt, used_pub_rt),
            0,
            None,
            None,
            None,
            None,
            typical_runtime_sec,
            0,
            total_task_count,
        )

    full_snapshot_basis = False
    if scored_task_count == 0 or (
        snap_scores and coverage_ratio < MIN_BENCHMARK_DIFFICULTY_COVERAGE
    ):
        merged_scores = snap_scores
        used_int_scores, used_pub_scores, full_snapshot_basis = False, True, True
    elif not snap_scores:
        merged_scores = member_scores
        used_int_scores, used_pub_scores = member_used_int, member_used_pub
    else:
        merged_scores = dict(member_scores)
        added = False
        for k, s in snap_scores.items():
            if k not in merged_scores:
                merged_scores[k] = s
                added = True
        used_int_scores = member_used_int
        used_pub_scores = member_used_pub or added

    strongest, weakest, mean_score = _score_summary(list(merged_scores.values()))
    band = classify_difficulty_band(
        mean_score,
        len(merged_scores),
        coverage_ratio=None if full_snapshot_basis else coverage_ratio,
    )
    return BenchmarkMetricRow(
        dataset_id,
        audience,
        _resolve_source(used_int_scores or used_int_rt, used_pub_scores or used_pub_rt),
        len(merged_scores),
        strongest,
        weakest,
        mean_score,
        band,
        typical_runtime_sec,
        scored_task_count,
        total_task_count,
    )


def _internal_ge_score_predicates(
    allowed_keys: Sequence[str],
    root_trial: Any,
    outcome_trial: Any,
    root_job: Any,
) -> tuple[sa.ColumnElement[bool], ...]:
    """Shared audience, score-validity, purge, retry, and control-agent filters."""
    return (
        TrialOutcome.authoritative.is_(True),
        TrialOutcome.outcome_class == "scored",
        TrialOutcome.score_reward.is_not(None),
        TrialOutcome.score_reward >= 0.0,
        TrialOutcome.score_reward <= 1.0,
        JobSubmission.purged_at.is_(None),
        ~sa.exists(root_job.job_id).where(
            root_job.job_id == root_trial.job_id,
            root_job.purged_at.is_not(None),
        ),
        root_trial.owner_only.is_(False),
        outcome_trial.owner_only.is_(False),
        root_trial.agent_name.notin_(_CONTROL_AGENTS),
        ~replaced_by_retry(),
        sa.exists().where(
            RunListKey.job_id == TrialOutcome.job_id,
            RunListKey.key.in_(allowed_keys),
        ),
    )


def build_internal_ge_scores_query(
    task_ids: Sequence[UUID] | None, audience: MetricAudience
) -> sa.Select[Any]:
    """Select audience-scoped internal GE scored trials via `pinned_version_of`."""
    allowed_keys = list(audience_run_keys(audience))
    pinned = aliased(Task, name="pinned_task")
    root_trial = aliased(Trial, name="root_trial")
    outcome_trial = aliased(Trial, name="outcome_trial")
    root_job = aliased(JobSubmission, name="root_job")
    predicates = _internal_ge_score_predicates(
        allowed_keys, root_trial, outcome_trial, root_job
    )
    if task_ids is None:
        scored_trials = (
            sa.select(
                root_trial.task_id,
                TrialOutcome.root_trial_id,
                root_trial.model_provider,
                root_trial.resolved_model_name,
                root_trial.model_name,
                root_trial.evaluation_config["model_name"].astext.label(
                    "eval_config_model_name"
                ),
                TrialOutcome.score_reward,
            )
            .select_from(TrialOutcome)
            .join(root_trial, root_trial.trial_id == TrialOutcome.root_trial_id)
            .join(outcome_trial, outcome_trial.trial_id == TrialOutcome.trial_id)
            .join(JobSubmission, JobSubmission.job_id == TrialOutcome.job_id)
            .where(*predicates)
            .distinct()
            .cte("scored_trials")
            .prefix_with("MATERIALIZED")
        )
        ran_all = run_family("ran_all")
        ran = (
            sa.select(
                ran_all.c.task_id,
                ran_all.c.org,
                ran_all.c.name,
                ran_all.c.version,
            )
            .where(ran_all.c.task_id.in_(sa.select(scored_trials.c.task_id)))
            .subquery("ran")
        )
        return (
            sa.select(
                pinned.task_id,
                scored_trials.c.root_trial_id,
                scored_trials.c.model_provider,
                scored_trials.c.resolved_model_name,
                scored_trials.c.model_name,
                scored_trials.c.eval_config_model_name,
                scored_trials.c.score_reward,
            )
            .select_from(scored_trials)
            .join(ran, ran.c.task_id == scored_trials.c.task_id)
            .join(pinned, pinned_version_of(ran.c, pinned))
            .distinct()
        )
    ran = run_family("ran")
    return (
        sa.select(
            pinned.task_id,
            TrialOutcome.root_trial_id,
            root_trial.model_provider,
            root_trial.resolved_model_name,
            root_trial.model_name,
            root_trial.evaluation_config["model_name"].astext.label(
                "eval_config_model_name"
            ),
            TrialOutcome.score_reward,
        )
        .select_from(pinned)
        .join(ran, pinned_version_of(ran.c, pinned))
        .join(root_trial, root_trial.task_id == ran.c.task_id)
        .join(TrialOutcome, TrialOutcome.root_trial_id == root_trial.trial_id)
        .join(outcome_trial, outcome_trial.trial_id == TrialOutcome.trial_id)
        .join(JobSubmission, JobSubmission.job_id == TrialOutcome.job_id)
        .where(
            pinned.task_id == sa.any_(uuid_array(sorted(set(task_ids)))),
            *predicates,
        )
        .distinct()
    )


def _build_upsert(
    model: type[Any],
    pk_cols: tuple[str, str],
    data_cols: tuple[str, ...],
    rows: Sequence[TaskMetricRow | BenchmarkMetricRow],
) -> Insert:
    """Build an idempotent PostgreSQL upsert skipping unchanged rows."""
    stmt = pg_insert(model).values([row.to_values() for row in rows])
    excluded = stmt.excluded
    return stmt.on_conflict_do_update(
        index_elements=list(pk_cols),
        set_={**{c: excluded[c] for c in data_cols}, "updated_at": sa.func.now()},
        where=sa.tuple_(*(getattr(model, c) for c in data_cols)).is_distinct_from(
            sa.tuple_(*(excluded[c] for c in data_cols))
        ),
    )


def build_task_metrics_upsert(rows: Sequence[TaskMetricRow]) -> Insert:
    """Build an idempotent `task_search_metrics` upsert guarding no-op updates."""
    return _build_upsert(
        TaskSearchMetric, ("task_id", "audience"), _TASK_DATA_COLUMNS, rows
    )


def build_benchmark_metrics_upsert(rows: Sequence[BenchmarkMetricRow]) -> Insert:
    """Build an idempotent `benchmark_search_metrics` upsert guarding no-op updates."""
    return _build_upsert(
        BenchmarkSearchMetric, ("dataset_id", "audience"), _BENCHMARK_DATA_COLUMNS, rows
    )


def build_task_metrics_delete(
    keys: Sequence[tuple[UUID, MetricAudience]],
) -> sa.Delete:
    """Build a scoped delete for stale `(task_id, audience)` rows."""
    return sa.delete(TaskSearchMetric).where(
        sa.tuple_(TaskSearchMetric.task_id, TaskSearchMetric.audience).in_(list(keys))
    )


def build_benchmark_metrics_delete(
    keys: Sequence[tuple[UUID, MetricAudience]],
) -> sa.Delete:
    """Build a scoped delete for stale `(dataset_id, audience)` rows."""
    return sa.delete(BenchmarkSearchMetric).where(
        sa.tuple_(BenchmarkSearchMetric.dataset_id, BenchmarkSearchMetric.audience).in_(
            list(keys)
        )
    )


def standalone_versions() -> sa.Select[tuple[UUID, str]]:
    """Active versions outside every current pin, including private forks."""
    pinned = (
        sa.exists()
        .where(
            member_task_join(),
            CanonicalDatasetTask.dataset_id.in_(current_publication_ids()),
        )
        .correlate(Task)
    )
    return sa.select(Task.task_id, Task.digest).where(
        Task.superseded_by_task_id.is_(None), ~pinned
    )


async def _load_scope(
    session: AsyncSession, *, benchmark: str | None
) -> tuple[list[UUID], dict[UUID, list[tuple[UUID, str]]], dict[UUID, str]]:
    """Load current publications, exact member lists, and candidate task digests."""
    pub_query = (
        sa.select(CanonicalDatasetPublication.dataset_id)
        .where(CanonicalDatasetPublication.is_current.is_(True))
        .order_by(
            CanonicalDatasetPublication.name.asc(),
            CanonicalDatasetPublication.dataset_id.asc(),
        )
    )
    if benchmark is not None:
        pub_query = pub_query.where(CanonicalDatasetPublication.name == benchmark)
    dataset_ids = list((await session.scalars(pub_query)).all())
    if benchmark is not None and not dataset_ids:
        raise RollupBenchmarkNotFoundError(
            f"no current canonical publication named {benchmark!r}"
        )

    members_by_dataset: dict[UUID, list[tuple[UUID, str]]] = {
        dataset_id: [] for dataset_id in dataset_ids
    }
    task_digests: dict[UUID, str] = {}
    if dataset_ids:
        member_rows = (
            await session.execute(
                sa.select(CanonicalDatasetTask.dataset_id, Task.task_id, Task.digest)
                .select_from(CanonicalDatasetTask)
                .join(Task, member_task_join())
                .where(
                    CanonicalDatasetTask.dataset_id == sa.any_(uuid_array(dataset_ids))
                )
                .order_by(
                    CanonicalDatasetTask.dataset_id.asc(),
                    CanonicalDatasetTask.ordinal.asc(),
                )
            )
        ).all()
        for dataset_id, task_id, digest in member_rows:
            members_by_dataset[dataset_id].append((task_id, digest))
            task_digests[task_id] = digest

    if benchmark is None:
        # A fork with no trials of its own can inherit its family's run times.
        for task_id, digest in await session.execute(standalone_versions()):
            task_digests[task_id] = digest

        snap_tasks = (
            await session.execute(
                sa.select(
                    TaskPublicScoreSnapshot.task_id, TaskPublicScoreSnapshot.digest
                ).distinct()
            )
        ).all()
        for task_id, digest in snap_tasks:
            task_digests[task_id] = digest

        root_job = aliased(JobSubmission, name="cand_root_job")
        trial_tasks = (
            await session.execute(
                sa.select(Task.task_id, Task.digest)
                .join(Trial, Trial.task_id == Task.task_id)
                .join(TrialOutcome, TrialOutcome.root_trial_id == Trial.trial_id)
                .join(JobSubmission, JobSubmission.job_id == TrialOutcome.job_id)
                .where(
                    TrialOutcome.authoritative.is_(True),
                    TrialOutcome.outcome_class != "void",
                    sa.or_(
                        TrialOutcome.outcome_class == "scored",
                        trial_agent_worked(),
                    ),
                    JobSubmission.purged_at.is_(None),
                    ~sa.exists(root_job.job_id).where(
                        root_job.job_id == Trial.job_id,
                        root_job.purged_at.is_not(None),
                    ),
                    Trial.owner_only.is_(False),
                    ~replaced_by_retry(),
                    sa.exists().where(
                        RunListKey.job_id == TrialOutcome.job_id,
                        RunListKey.key.in_(list(audience_run_keys("signed_in"))),
                    ),
                )
                .distinct()
            )
        ).all()
        for task_id, digest in trial_tasks:
            task_digests[task_id] = digest
    return dataset_ids, members_by_dataset, task_digests


async def _load_task_public_snapshots(
    session: AsyncSession,
    task_ids: Sequence[UUID],
    *,
    full_catalog: bool = False,
) -> dict[tuple[UUID, str], PublicEvidence]:
    """Load and merge `task_public_score_snapshots` for *task_ids*."""
    if not task_ids:
        return {}
    allowed_ids = set(task_ids)
    base_stmt = sa.select(
        TaskPublicScoreSnapshot.task_id,
        TaskPublicScoreSnapshot.digest,
        TaskPublicScoreSnapshot.benchmark,
        TaskPublicScoreSnapshot.source_adapter,
        TaskPublicScoreSnapshot.source_url,
        TaskPublicScoreSnapshot.source_revision,
        TaskPublicScoreSnapshot.imported_at,
        TaskPublicScoreSnapshot.per_model_scores,
        TaskPublicScoreSnapshot.typical_runtime_sec,
    )
    grouped: dict[tuple[UUID, str], list[SnapshotEvidence]] = defaultdict(list)
    if full_catalog:
        row_batches = [(await session.execute(base_stmt)).all()]
    else:
        row_batches = [
            (
                await session.execute(
                    base_stmt.where(
                        TaskPublicScoreSnapshot.task_id
                        == sa.any_(uuid_array(list(chunk)))
                    )
                )
            ).all()
            for chunk in batched(sorted(allowed_ids), QUERY_TASK_BATCH_SIZE)
        ]
    for rows in row_batches:
        for row in rows:
            if row.task_id not in allowed_ids:
                continue
            grouped[(row.task_id, row.digest)].append(
                SnapshotEvidence(
                    (row.benchmark, row.source_adapter, row.source_url),
                    row.imported_at,
                    row.source_revision,
                    row.per_model_scores,
                    row.typical_runtime_sec,
                )
            )
    return {key: aggregate_public_snapshots(items) for key, items in grouped.items()}


async def _load_benchmark_public_snapshots(
    session: AsyncSession, dataset_ids: Sequence[UUID]
) -> dict[UUID, PublicEvidence]:
    """Load and merge total (`split_name = ''`) benchmark public snapshots."""
    if not dataset_ids:
        return {}
    rows = (
        await session.execute(
            sa.select(
                BenchmarkPublicScoreSnapshot.dataset_id,
                BenchmarkPublicScoreSnapshot.source_adapter,
                BenchmarkPublicScoreSnapshot.source_url,
                BenchmarkPublicScoreSnapshot.source_revision,
                BenchmarkPublicScoreSnapshot.imported_at,
                BenchmarkPublicScoreSnapshot.per_model_scores,
                BenchmarkPublicScoreSnapshot.typical_runtime_sec,
            ).where(
                BenchmarkPublicScoreSnapshot.dataset_id
                == sa.any_(uuid_array(sorted(set(dataset_ids)))),
                BenchmarkPublicScoreSnapshot.split_name == "",
            )
        )
    ).all()
    grouped: dict[UUID, list[SnapshotEvidence]] = defaultdict(list)
    for row in rows:
        grouped[row.dataset_id].append(
            SnapshotEvidence(
                (row.source_adapter, row.source_url),
                row.imported_at,
                row.source_revision,
                row.per_model_scores,
                row.typical_runtime_sec,
            )
        )
    return {ds: aggregate_public_snapshots(items) for ds, items in grouped.items()}


async def _load_internal_scores(
    session: AsyncSession,
    task_ids: Sequence[UUID],
    audience: MetricAudience,
    *,
    full_catalog: bool = False,
) -> dict[UUID, dict[str, float]]:
    """Aggregate audience-visible internal GE scored trials per `(task_id, model)`."""
    if not task_ids:
        return {}
    allowed_ids = set(task_ids)
    by_task_model: dict[UUID, dict[str, list[float]]] = defaultdict(
        lambda: defaultdict(list)
    )
    if full_catalog:
        row_batches = [
            (
                await session.execute(build_internal_ge_scores_query(None, audience))
            ).all()
        ]
    else:
        row_batches = [
            (
                await session.execute(
                    build_internal_ge_scores_query(list(chunk), audience)
                )
            ).all()
            for chunk in batched(sorted(allowed_ids), QUERY_TASK_BATCH_SIZE)
        ]
    for rows in row_batches:
        for row in rows:
            if row.task_id not in allowed_ids:
                continue
            model_key = resolve_trial_model_key(
                resolved_model_name=row.resolved_model_name,
                model_name=row.model_name,
                eval_config_model_name=row.eval_config_model_name,
                model_provider=row.model_provider,
            )
            if (
                model_key is not None
                and (s := _valid_score(row.score_reward)) is not None
            ):
                by_task_model[row.task_id][model_key].append(s)
    return {
        tid: {k: min(1.0, max(0.0, float(mean(v)))) for k, v in sorted(models.items())}
        for tid, models in by_task_model.items()
    }


async def _load_internal_runtimes(
    session: AsyncSession,
    task_ids: Sequence[UUID],
    audience: MetricAudience,
    *,
    full_catalog: bool = False,
) -> dict[UUID, RunTimes]:
    """Load audience-scoped observed runtimes in one bulk pass or scoped batches."""
    if not task_ids:
        return {}
    keys = audience_run_keys(audience)
    if full_catalog:
        return await bulk_task_run_times(session, task_ids, run_keys=keys)
    merged: dict[UUID, RunTimes] = {}
    for chunk in batched(sorted(set(task_ids)), QUERY_TASK_BATCH_SIZE):
        merged.update(await task_run_times(session, list(chunk), run_keys=keys))
    return merged


async def _load_existing_metrics(
    session: AsyncSession,
    model: type[Any],
    id_col_name: str,
    data_cols: tuple[str, ...],
    scoped_ids: Sequence[UUID] | None,
) -> dict[tuple[UUID, MetricAudience], tuple[Any, ...]]:
    """Read existing metric data tuples for *model* within *scoped_ids*."""
    id_col = getattr(model, id_col_name)
    stmt = sa.select(
        id_col, model.audience, *(getattr(model, col) for col in data_cols)
    )
    if scoped_ids is not None:
        if not scoped_ids:
            return {}
        stmt = stmt.where(id_col == sa.any_(uuid_array(sorted(set(scoped_ids)))))
    rows = (await session.execute(stmt)).all()
    return {(row[0], row[1]): tuple(row[2:]) for row in rows}


def _tally_diff[RowT: (TaskMetricRow, BenchmarkMetricRow)](
    computed: Iterable[RowT],
    existing: Mapping[tuple[UUID, MetricAudience], tuple[Any, ...]],
    counts_by_audience: Mapping[MetricAudience, AudienceRollupCounts],
) -> tuple[list[RowT], list[tuple[UUID, MetricAudience]]]:
    """Compare computed rows against existing rows and return upserts and stale keys."""
    computed_by_key: dict[tuple[UUID, MetricAudience], RowT] = {}
    to_upsert: list[RowT] = []
    for row in computed:
        computed_by_key[row.key] = row
        counts = counts_by_audience[row.audience]
        counts.total += 1
        if row.model_count >= 1:
            counts.scored += 1
        else:
            counts.runtime_only += 1
        previous = existing.get(row.key)
        if previous is None:
            counts.inserted += 1
            to_upsert.append(row)
        elif previous != row.data_tuple():
            counts.updated += 1
            to_upsert.append(row)
        else:
            counts.unchanged += 1

    stale_keys = [key for key in sorted(existing) if key not in computed_by_key]
    for _, audience in stale_keys:
        counts_by_audience[audience].deleted += 1
    return to_upsert, stale_keys


async def plan_search_metrics_rollup(
    session: AsyncSession, *, benchmark: str | None = None
) -> SearchMetricsRollupPlan:
    """Read catalog evidence and compute metric diffs without writing rows."""
    t0 = time.monotonic()
    full_catalog = benchmark is None
    report = SearchMetricsRollupReport(applied=False, benchmark=benchmark)
    dataset_ids, members_by_dataset, task_digests = await _load_scope(
        session, benchmark=benchmark
    )
    scope_s = time.monotonic() - t0
    ordered_task_ids = sorted(task_digests)
    empty_public = PublicEvidence(model_scores={}, typical_runtime_sec=None)

    t_pub = time.monotonic()
    task_public = await _load_task_public_snapshots(
        session, ordered_task_ids, full_catalog=full_catalog
    )
    benchmark_public = await _load_benchmark_public_snapshots(session, dataset_ids)
    public_snap_s = time.monotonic() - t_pub

    task_rows: list[TaskMetricRow] = []
    benchmark_rows: list[BenchmarkMetricRow] = []
    scores_s = 0.0
    runtimes_s = 0.0
    for audience in METRIC_AUDIENCES:
        t_scores = time.monotonic()
        internal_scores = await _load_internal_scores(
            session, ordered_task_ids, audience, full_catalog=full_catalog
        )
        scores_s += time.monotonic() - t_scores
        t_runtimes = time.monotonic()
        internal_runtimes = await _load_internal_runtimes(
            session, ordered_task_ids, audience, full_catalog=full_catalog
        )
        runtimes_s += time.monotonic() - t_runtimes
        computed_tasks: dict[tuple[UUID, str], TaskMetricComputation] = {}
        for task_id in ordered_task_ids:
            digest = task_digests[task_id]
            rt = internal_runtimes.get(task_id)
            rt_sec = rt.median_seconds if rt is not None and rt.runs > 0 else None
            comp = compute_task_metric(
                task_id,
                digest,
                audience,
                internal_scores=internal_scores.get(task_id, {}),
                internal_runtime_sec=rt_sec,
                public_evidence=task_public.get((task_id, digest), empty_public),
            )
            if comp is not None:
                computed_tasks[(task_id, digest)] = comp
                task_rows.append(comp.row)

        for dataset_id in dataset_ids:
            members = members_by_dataset[dataset_id]
            bench_row = compute_benchmark_metric(
                dataset_id,
                audience,
                total_task_count=len(members),
                member_computations=[
                    computed_tasks[m] for m in members if m in computed_tasks
                ],
                benchmark_public_evidence=benchmark_public.get(
                    dataset_id, empty_public
                ),
            )
            if bench_row is not None:
                benchmark_rows.append(bench_row)

    t_existing = time.monotonic()
    existing_tasks = await _load_existing_metrics(
        session,
        TaskSearchMetric,
        "task_id",
        _TASK_DATA_COLUMNS,
        ordered_task_ids if benchmark is not None else None,
    )
    existing_benchmarks = await _load_existing_metrics(
        session,
        BenchmarkSearchMetric,
        "dataset_id",
        _BENCHMARK_DATA_COLUMNS,
        dataset_ids if benchmark is not None else None,
    )
    existing_s = time.monotonic() - t_existing
    task_upserts, stale_tasks = _tally_diff(
        task_rows, existing_tasks, report.task_metrics
    )
    benchmark_upserts, stale_benchmarks = _tally_diff(
        benchmark_rows, existing_benchmarks, report.benchmark_metrics
    )
    logger.info(
        "Search metrics rollup plan: scope=%.3fs snapshots=%.3fs scores=%.3fs "
        "runtimes=%.3fs existing=%.3fs total=%.3fs datasets=%d tasks=%d "
        "diffs=(task_upserts=%d stale_tasks=%d bench_upserts=%d stale_bench=%d)",
        scope_s,
        public_snap_s,
        scores_s,
        runtimes_s,
        existing_s,
        time.monotonic() - t0,
        len(dataset_ids),
        len(ordered_task_ids),
        len(task_upserts),
        len(stale_tasks),
        len(benchmark_upserts),
        len(stale_benchmarks),
    )
    return SearchMetricsRollupPlan(
        report=report,
        task_upserts=tuple(task_upserts),
        stale_tasks=tuple(stale_tasks),
        benchmark_upserts=tuple(benchmark_upserts),
        stale_benchmarks=tuple(stale_benchmarks),
    )


async def apply_search_metrics_rollup(
    session: AsyncSession, plan: SearchMetricsRollupPlan
) -> SearchMetricsRollupReport:
    """Apply planned task and benchmark metric upserts and deletes in batches."""
    for task_batch in batched(plan.task_upserts, UPSERT_BATCH_SIZE):
        await session.execute(build_task_metrics_upsert(list(task_batch)))
    for stale_task_batch in batched(plan.stale_tasks, UPSERT_BATCH_SIZE):
        await session.execute(build_task_metrics_delete(list(stale_task_batch)))
    for bench_batch in batched(plan.benchmark_upserts, UPSERT_BATCH_SIZE):
        await session.execute(build_benchmark_metrics_upsert(list(bench_batch)))
    for stale_bench_batch in batched(plan.stale_benchmarks, UPSERT_BATCH_SIZE):
        await session.execute(build_benchmark_metrics_delete(list(stale_bench_batch)))
    return replace(plan.report, applied=True)


async def rollup_search_metrics(
    session: AsyncSession, *, apply: bool = False, benchmark: str | None = None
) -> SearchMetricsRollupReport:
    """Recompute audience-separated task and benchmark search metrics idempotently."""
    if apply:
        # Serialize CLI `--apply` with `build_zero_search`'s decoupled plan/apply.
        lock = sa.func.hashtext(ROLLUP_ADVISORY_LOCK_KEY)
        await session.execute(sa.select(sa.func.pg_advisory_xact_lock(lock)))
    plan = await plan_search_metrics_rollup(session, benchmark=benchmark)
    if not apply:
        return plan.report
    return await apply_search_metrics_rollup(session, plan)
