"""Offline unit tests for audience-separated search metrics rollup."""

from __future__ import annotations

import json
from collections.abc import Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from sqlalchemy.dialects import postgresql

from ge_api import cli
from ge_api.services import search_metrics_rollup as rollup
from ge_api.services.run_visibility import account_run_keys, audience_keys
from ge_api.services.search_metrics_rollup import (
    BenchmarkMetricRow,
    PublicEvidence,
    RollupBenchmarkNotFoundError,
    SearchMetricsRollupReport,
    SnapshotEvidence,
    TaskMetricRow,
    aggregate_public_snapshots,
    apply_search_metrics_rollup,
    audience_run_keys,
    build_benchmark_metrics_delete,
    build_benchmark_metrics_upsert,
    build_internal_ge_scores_query,
    build_task_metrics_delete,
    build_task_metrics_upsert,
    classify_difficulty_band,
    compute_benchmark_metric,
    compute_task_metric,
    normalize_model_key,
    plan_search_metrics_rollup,
    resolve_trial_model_key,
    rollup_search_metrics,
    select_active_snapshots,
)
from ge_api.services.task_run_times import RunTimes

_DIGEST_A = "sha256:" + "a" * 64
_DIGEST_B = "sha256:" + "b" * 64
_NOW = datetime(2026, 12, 29, 12, 0, tzinfo=UTC)


def _compile_pg(stmt: object) -> str:
    """Compile a SQLAlchemy statement with PostgreSQL literal binds."""
    return str(
        stmt.compile(  # type: ignore[attr-defined]
            dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
        )
    )


class _Result:
    """Minimal SQLAlchemy result fake supporting iteration, `.all()`, `.scalars()`."""

    def __init__(self, rows: Sequence[Any] = ()) -> None:
        """Materialize *rows* for repeated test access."""
        self._rows = list(rows)

    def __iter__(self) -> Any:
        """Iterate directly over materialized rows."""
        return iter(self._rows)

    def all(self) -> list[Any]:
        """Return all materialized rows."""
        return self._rows

    def scalars(self) -> SimpleNamespace:
        """Return a scalar accessor over materialized rows."""
        return SimpleNamespace(all=lambda: self._rows)


def _result(rows: Sequence[Any] = ()) -> _Result:
    """Build a minimal SQLAlchemy result fake supporting iteration and `.all()`."""
    return _Result(rows)


def test_public_audience_excludes_signed_in_only_and_private_trials() -> None:
    """Public rollup keys must match anonymous audience keys, never signed-in keys."""
    assert list(audience_run_keys("public")) == audience_keys(None)
    assert list(audience_run_keys("signed_in")) == account_run_keys()
    assert "audience:signed_in" not in audience_run_keys("public")
    assert "bench:open" not in audience_run_keys("public")
    with pytest.raises(ValueError, match="unsupported metric audience"):
        audience_run_keys("evidence")  # type: ignore[arg-type]


def test_internal_ge_scores_query_enforces_audience_and_validity_predicates() -> None:
    """Compiled internal GE SQL scopes keys, range, purges, retries and controls."""
    task_id = uuid4()
    pub_sql = _compile_pg(build_internal_ge_scores_query([task_id], "public"))
    si_sql = _compile_pg(build_internal_ge_scores_query([task_id], "signed_in"))
    bulk_pub_sql = _compile_pg(build_internal_ge_scores_query(None, "public"))
    bulk_si_sql = _compile_pg(build_internal_ge_scores_query(None, "signed_in"))

    for sql in (pub_sql, bulk_pub_sql):
        assert "'audience:public'" in sql
        assert "'audience:signed_in'" not in sql
        assert "'bench:open'" not in sql
    for sql in (si_sql, bulk_si_sql):
        for expected_key in (
            "'audience:public'",
            "'audience:signed_in'",
            "'bench:open'",
        ):
            assert expected_key in sql

    for sql in (pub_sql, si_sql, bulk_pub_sql, bulk_si_sql):
        assert "trial_outcomes.authoritative IS true" in sql
        assert "trial_outcomes.outcome_class = 'scored'" in sql
        assert "trial_outcomes.score_reward >= 0.0" in sql
        assert "trial_outcomes.score_reward <= 1.0" in sql
        assert "job_submissions.purged_at IS NULL" in sql
        assert "root_job.purged_at IS NOT NULL" in sql
        assert "root_trial.owner_only IS false" in sql
        assert "outcome_trial.owner_only IS false" in sql
        assert "root_trial.agent_name NOT IN ('nop', 'oracle')" in sql
        assert "pinned_task.version >= ran.version" in sql
        assert "task_run_returns" in sql

    assert "pinned_task.task_id = ANY" in si_sql
    assert "pinned_task.task_id = ANY" not in bulk_si_sql
    assert "scored_trials AS MATERIALIZED" in bulk_si_sql


def test_model_key_normalization_and_provider_qualification() -> None:
    """Canonicalize internal and public model keys to one bare model identifier."""
    assert (
        resolve_trial_model_key(
            resolved_model_name="Claude-Sonnet-4-5",
            model_name="fallback",
            eval_config_model_name="cfg",
            model_provider="Anthropic",
        )
        == "claude-sonnet-4-5"
    )
    assert (
        resolve_trial_model_key(
            resolved_model_name="openai/gpt-5",
            model_name="ignored",
            eval_config_model_name=None,
            model_provider="openai",
        )
        == "gpt-5"
    )
    assert (
        resolve_trial_model_key(
            resolved_model_name="   ",
            model_name=None,
            eval_config_model_name="openrouter/google/gemini-2.5-pro",
            model_provider="google",
        )
        == "gemini-2.5-pro"
    )
    assert (
        resolve_trial_model_key(
            resolved_model_name=None,
            model_name="  ",
            eval_config_model_name="",
            model_provider="openai",
        )
        is None
    )
    assert normalize_model_key("  OpenAI/GPT-5  ") == "gpt-5"
    assert normalize_model_key("GPT-5") == "gpt-5"
    assert normalize_model_key("   ") is None
    assert normalize_model_key(None) is None


def test_blending_prefixed_internal_and_bare_public_model_does_not_double_count() -> (
    None
):
    """Provider-prefixed internal GE and bare public snapshot align as one model."""
    tid = uuid4()
    internal_key = resolve_trial_model_key(
        resolved_model_name="gpt-5",
        model_name="gpt-5",
        eval_config_model_name=None,
        model_provider="openai",
    )
    assert internal_key == "gpt-5"
    comp = compute_task_metric(
        tid,
        _DIGEST_A,
        "signed_in",
        internal_scores={internal_key: 0.8},
        internal_runtime_sec=25.0,
        public_evidence=PublicEvidence(
            model_scores={"GPT-5": 0.9}, typical_runtime_sec=40.0
        ),
    )
    assert comp is not None
    assert comp.row.model_count == 1
    assert comp.row.difficulty_band is None
    assert comp.row.source == "internal_ge"
    assert comp.row.mean_score == pytest.approx(0.8)


def test_public_snapshot_selection_keeps_newest_and_merges_distinct() -> None:
    """Take newest revision per source key, then average distinct active sources."""
    older = SnapshotEvidence(
        source_key=("bench", "hf_github_per_task", "https://example.org/a.csv"),
        imported_at=_NOW - timedelta(hours=2),
        source_revision="rev1",
        per_model_scores={"Model-A": 0.2, "Model-B": 0.4},
        typical_runtime_sec=100.0,
    )
    newer_same_source = SnapshotEvidence(
        source_key=("bench", "hf_github_per_task", "https://example.org/a.csv"),
        imported_at=_NOW,
        source_revision="rev2",
        per_model_scores={"Model-A": 0.8},
        typical_runtime_sec=40.0,
    )
    tie_time_higher_rev = SnapshotEvidence(
        source_key=("bench", "hf_github_per_task", "https://example.org/a.csv"),
        imported_at=_NOW,
        source_revision="rev3",
        per_model_scores={"Model-A": 0.9},
        typical_runtime_sec=60.0,
    )
    second_source = SnapshotEvidence(
        source_key=("bench", "harbor_parity", "https://example.org/b.json"),
        imported_at=_NOW - timedelta(hours=1),
        source_revision="rev1",
        per_model_scores={"model-a": 0.5, "Model-C": 0.25, "bad": 1.5},
        typical_runtime_sec=120.0,
    )

    active = select_active_snapshots(
        [older, newer_same_source, tie_time_higher_rev, second_source]
    )
    assert [s.source_revision for s in active] == ["rev1", "rev3"]

    merged = aggregate_public_snapshots(
        [older, newer_same_source, tie_time_higher_rev, second_source]
    )
    assert merged.model_scores == {
        "model-a": pytest.approx(0.7),
        "model-c": pytest.approx(0.25),
    }
    assert merged.typical_runtime_sec == pytest.approx(90.0)


def test_task_metric_source_attribution_blending_and_runtime_only_rows() -> None:
    """Verify internal_ge, public_leaderboard, blended, runtime-only, float guard."""
    tid = uuid4()
    empty_pub = PublicEvidence(model_scores={}, typical_runtime_sec=None)

    # Empty evidence emits no row.
    assert (
        compute_task_metric(
            tid,
            _DIGEST_A,
            "public",
            internal_scores={},
            internal_runtime_sec=None,
            public_evidence=empty_pub,
        )
        is None
    )

    # Zero or non-finite runtime emits no runtime-only row.
    assert (
        compute_task_metric(
            tid,
            _DIGEST_A,
            "public",
            internal_scores={},
            internal_runtime_sec=0.0,
            public_evidence=PublicEvidence(
                model_scores={}, typical_runtime_sec=float("inf")
            ),
        )
        is None
    )

    # Runtime-only row satisfies P2 evidence constraint.
    rt_only = compute_task_metric(
        tid,
        _DIGEST_A,
        "public",
        internal_scores={},
        internal_runtime_sec=45.5,
        public_evidence=empty_pub,
    )
    assert rt_only is not None
    assert rt_only.row.source == "internal_ge"
    assert rt_only.row.model_count == 0
    assert rt_only.row.strongest_score is None
    assert rt_only.row.weakest_score is None
    assert rt_only.row.mean_score is None
    assert rt_only.row.difficulty_band is None
    assert rt_only.row.typical_runtime_sec == pytest.approx(45.5)

    # Public-only with 1 model -> difficulty_band stays None.
    pub_single = compute_task_metric(
        tid,
        _DIGEST_A,
        "public",
        internal_scores={},
        internal_runtime_sec=None,
        public_evidence=PublicEvidence(
            model_scores={"m1": 0.9}, typical_runtime_sec=30.0
        ),
    )
    assert pub_single is not None
    assert pub_single.row.source == "public_leaderboard"
    assert pub_single.row.model_count == 1
    assert pub_single.row.difficulty_band is None
    assert pub_single.row.typical_runtime_sec == pytest.approx(30.0)

    # Blended: internal takes precedence on m1 and runtime; public adds m2.
    blended = compute_task_metric(
        tid,
        _DIGEST_A,
        "signed_in",
        internal_scores={"m1": 0.8},
        internal_runtime_sec=20.0,
        public_evidence=PublicEvidence(
            model_scores={"m1": 0.2, "m2": 0.6}, typical_runtime_sec=99.0
        ),
    )
    assert blended is not None
    assert blended.row.source == "blended"
    assert blended.row.model_count == 2
    assert blended.row.strongest_score == pytest.approx(0.8)
    assert blended.row.weakest_score == pytest.approx(0.6)
    assert blended.row.mean_score == pytest.approx(0.7)
    assert blended.row.difficulty_band == "easy"
    assert blended.row.typical_runtime_sec == pytest.approx(20.0)

    # Internal overrides the sole public model and provides runtime -> internal_ge only.
    overridden = compute_task_metric(
        tid,
        _DIGEST_A,
        "public",
        internal_scores={"m1": 0.1, "m2": 0.1, "m3": 0.1},
        internal_runtime_sec=12.0,
        public_evidence=PublicEvidence(
            model_scores={"m1": 0.5}, typical_runtime_sec=80.0
        ),
    )
    assert overridden is not None
    assert overridden.row.source == "internal_ge"
    assert overridden.row.weakest_score == overridden.row.strongest_score == 0.1
    assert overridden.row.mean_score is not None
    assert (
        overridden.row.weakest_score
        <= overridden.row.mean_score
        <= overridden.row.strongest_score
    )

    # Internal scores + public fallback runtime -> blended.
    rt_fallback = compute_task_metric(
        tid,
        _DIGEST_A,
        "public",
        internal_scores={"m1": 0.4, "m2": 0.5},
        internal_runtime_sec=None,
        public_evidence=PublicEvidence(model_scores={}, typical_runtime_sec=55.0),
    )
    assert rt_fallback is not None
    assert rt_fallback.row.source == "blended"
    assert rt_fallback.row.typical_runtime_sec == pytest.approx(55.0)
    assert rt_fallback.row.difficulty_band == "medium"


@pytest.mark.parametrize(
    ("mean_score", "model_count", "coverage", "expected"),
    [
        (None, 2, None, None),
        (0.5, 0, None, None),
        (0.5, 1, None, None),
        (0.70, 2, None, "easy"),
        (0.6999, 2, None, "medium"),
        (0.35, 2, None, "medium"),
        (0.3499, 2, None, "hard"),
        (0.0, 3, None, "hard"),
        (1.0, 2, 0.49, None),
        (1.0, 2, 0.50, "easy"),
    ],
)
def test_difficulty_band_thresholds_and_coverage_gates(
    mean_score: float | None,
    model_count: int,
    coverage: float | None,
    expected: str | None,
) -> None:
    """Empirical difficulty bands enforce model-count and coverage gates strictly."""
    assert (
        classify_difficulty_band(mean_score, model_count, coverage_ratio=coverage)
        == expected
    )


def test_benchmark_metric_coverage_and_total_snapshot_precedence() -> None:
    """Verify member aggregation, low-coverage total fallback, and runtime-only rows."""
    ds_id = uuid4()
    t1, t2, t3 = uuid4(), uuid4(), uuid4()
    empty_pub = PublicEvidence(model_scores={}, typical_runtime_sec=None)

    c1 = compute_task_metric(
        t1,
        _DIGEST_A,
        "public",
        internal_scores={"m1": 0.8, "m2": 0.2},
        internal_runtime_sec=30.0,
        public_evidence=empty_pub,
    )
    c2 = compute_task_metric(
        t2,
        _DIGEST_B,
        "public",
        internal_scores={"m1": 0.6, "m2": 0.4},
        internal_runtime_sec=50.0,
        public_evidence=empty_pub,
    )
    assert c1 is not None and c2 is not None

    # Member-only with 2/3 >= 0.5 coverage.
    member_only = compute_benchmark_metric(
        ds_id,
        "public",
        total_task_count=3,
        member_computations=[c1, c2],
        benchmark_public_evidence=empty_pub,
    )
    assert member_only is not None
    assert member_only.source == "internal_ge"
    assert member_only.scored_task_count == 2
    assert member_only.total_task_count == 3
    assert member_only.model_count == 2
    assert member_only.strongest_score == pytest.approx(0.7)
    assert member_only.weakest_score == pytest.approx(0.3)
    assert member_only.mean_score == pytest.approx(0.5)
    assert member_only.difficulty_band == "medium"
    assert member_only.typical_runtime_sec == pytest.approx(40.0)

    # Low coverage (1/3 < 0.5) without total snapshot -> difficulty_band is None.
    sparse_no_snap = compute_benchmark_metric(
        ds_id,
        "public",
        total_task_count=3,
        member_computations=[c1],
        benchmark_public_evidence=empty_pub,
    )
    assert sparse_no_snap is not None
    assert sparse_no_snap.scored_task_count == 1
    assert sparse_no_snap.difficulty_band is None

    # Low coverage (1/3 < 0.5) WITH total snapshot -> total snapshot drives scores,
    # while internal member runtime contributes so source is blended.
    total_snap = PublicEvidence(
        model_scores={"m1": 0.3, "m2": 0.2, "m3": 0.1},
        typical_runtime_sec=120.0,
    )
    sparse_with_snap = compute_benchmark_metric(
        ds_id,
        "public",
        total_task_count=3,
        member_computations=[c1],
        benchmark_public_evidence=total_snap,
    )
    assert sparse_with_snap is not None
    assert sparse_with_snap.source == "blended"
    assert sparse_with_snap.scored_task_count == 1
    assert sparse_with_snap.model_count == 3
    assert sparse_with_snap.mean_score == pytest.approx(0.2)
    assert sparse_with_snap.difficulty_band == "hard"
    assert sparse_with_snap.typical_runtime_sec == pytest.approx(30.0)

    # High coverage (2/3 >= 0.5) WITH total snapshot blends member + extra snap model.
    high_with_snap = compute_benchmark_metric(
        ds_id,
        "public",
        total_task_count=3,
        member_computations=[c1, c2],
        benchmark_public_evidence=total_snap,
    )
    assert high_with_snap is not None
    assert high_with_snap.source == "blended"
    assert high_with_snap.model_count == 3
    assert high_with_snap.strongest_score == pytest.approx(0.7)
    assert high_with_snap.weakest_score == pytest.approx(0.1)

    # Zero scored tasks + total snapshot -> public_leaderboard with scored_task_count=0.
    snap_only = compute_benchmark_metric(
        ds_id,
        "public",
        total_task_count=0,
        member_computations=[],
        benchmark_public_evidence=total_snap,
    )
    assert snap_only is not None
    assert snap_only.source == "public_leaderboard"
    assert snap_only.scored_task_count == 0
    assert snap_only.total_task_count == 0
    assert snap_only.model_count == 3
    assert snap_only.difficulty_band == "hard"
    assert snap_only.typical_runtime_sec == pytest.approx(120.0)

    # Runtime-only benchmark row (no scores anywhere).
    rt_member = compute_task_metric(
        t3,
        _DIGEST_A,
        "public",
        internal_scores={},
        internal_runtime_sec=75.0,
        public_evidence=empty_pub,
    )
    assert rt_member is not None
    bench_rt_only = compute_benchmark_metric(
        ds_id,
        "public",
        total_task_count=1,
        member_computations=[rt_member],
        benchmark_public_evidence=empty_pub,
    )
    assert bench_rt_only is not None
    assert bench_rt_only.model_count == 0
    assert bench_rt_only.scored_task_count == 0
    assert bench_rt_only.difficulty_band is None
    assert bench_rt_only.typical_runtime_sec == pytest.approx(75.0)
    assert bench_rt_only.source == "internal_ge"


def test_compiled_upsert_and_delete_sql_guard_noop_updates() -> None:
    """Upsert statements use PostgreSQL ON CONFLICT + IS DISTINCT FROM on data cols."""
    task_row = TaskMetricRow(
        task_id=uuid4(),
        digest=_DIGEST_A,
        audience="public",
        source="internal_ge",
        model_count=2,
        strongest_score=0.8,
        weakest_score=0.4,
        mean_score=0.6,
        difficulty_band="medium",
        typical_runtime_sec=42.0,
    )
    bench_row = BenchmarkMetricRow(
        dataset_id=uuid4(),
        audience="signed_in",
        source="blended",
        model_count=2,
        strongest_score=0.8,
        weakest_score=0.4,
        mean_score=0.6,
        difficulty_band="medium",
        typical_runtime_sec=42.0,
        scored_task_count=1,
        total_task_count=2,
    )

    task_sql = _compile_pg(build_task_metrics_upsert([task_row]))
    assert "INSERT INTO task_search_metrics" in task_sql
    assert "ON CONFLICT (task_id, audience) DO UPDATE SET" in task_sql
    assert "updated_at = now()" in task_sql
    assert "IS DISTINCT FROM" in task_sql
    assert "excluded.typical_runtime_sec" in task_sql

    bench_sql = _compile_pg(build_benchmark_metrics_upsert([bench_row]))
    assert "INSERT INTO benchmark_search_metrics" in bench_sql
    assert "ON CONFLICT (dataset_id, audience) DO UPDATE SET" in bench_sql
    assert "updated_at = now()" in bench_sql
    assert "IS DISTINCT FROM" in bench_sql
    assert "excluded.scored_task_count" in bench_sql

    del_task_sql = _compile_pg(
        build_task_metrics_delete([(task_row.task_id, "public")])
    )
    assert "DELETE FROM task_search_metrics" in del_task_sql
    assert (
        "(task_search_metrics.task_id, task_search_metrics.audience) IN" in del_task_sql
    )

    del_bench_sql = _compile_pg(
        build_benchmark_metrics_delete([(bench_row.dataset_id, "signed_in")])
    )
    assert "DELETE FROM benchmark_search_metrics" in del_bench_sql
    assert (
        "(benchmark_search_metrics.dataset_id, benchmark_search_metrics.audience) IN"
        in del_bench_sql
    )


async def test_rollup_search_metrics_isolates_audiences_and_guards_dry_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Signed-in-only trials alter signed_in rows only; dry-run writes nothing."""
    ds_id = uuid4()
    t1 = uuid4()
    stale_tid = uuid4()
    seen_run_keys: list[tuple[str, ...]] = []

    async def fake_run_times(
        _session: Any,
        _task_ids: Sequence[UUID],
        *,
        run_keys: Sequence[str] | None = None,
    ) -> dict[UUID, RunTimes]:
        keys = tuple(run_keys or ())
        seen_run_keys.append(keys)
        if "audience:signed_in" in keys:
            return {t1: RunTimes(runs=2, median_seconds=25.0, p90_seconds=30.0)}
        return {}

    monkeypatch.setattr(rollup, "task_run_times", fake_run_times)

    # Sequence of DB reads for scoped --benchmark dry-run, then apply:
    # 1. scalars(pub_query) -> [ds_id]
    # 2. execute(member_rows) -> [(ds_id, t1, _DIGEST_A)]
    # 3. execute(task_public_snapshots) -> []
    # 4. execute(bench_public_snapshots) -> []
    # 5. execute(internal_scores public) -> []
    # 6. execute(internal_scores signed_in) -> two models on t1 (0.8, 0.4)
    # 7. execute(existing_task_metrics) -> [(stale_tid, "public", ...)]
    # 8. execute(existing_benchmark_metrics) -> []
    signed_in_score_rows = [
        SimpleNamespace(
            task_id=t1,
            root_trial_id=uuid4(),
            model_provider="openai",
            resolved_model_name="gpt-5",
            model_name="gpt-5",
            eval_config_model_name=None,
            score_reward=0.8,
        ),
        SimpleNamespace(
            task_id=t1,
            root_trial_id=uuid4(),
            model_provider="anthropic",
            resolved_model_name="claude-sonnet",
            model_name="claude-sonnet",
            eval_config_model_name=None,
            score_reward=0.4,
        ),
    ]

    def _make_session() -> tuple[Any, list[str], list[str]]:
        writes: list[str] = []
        locks: list[str] = []
        responses = iter(
            [
                _result([(ds_id, t1, _DIGEST_A)]),
                _result([]),
                _result([]),
                _result([]),
                _result(signed_in_score_rows),
                _result(
                    [
                        (
                            stale_tid,
                            "public",
                            _DIGEST_B,
                            "internal_ge",
                            1,
                            0.5,
                            0.5,
                            0.5,
                            None,
                            10.0,
                        )
                    ]
                ),
                _result([]),
            ]
        )

        async def execute(stmt: Any) -> Any:
            sql = _compile_pg(stmt)
            if "pg_advisory_xact_lock" in sql:
                locks.append(sql)
                return _result([])
            if sql.startswith(("INSERT", "DELETE", "UPDATE")):
                writes.append(sql)
                return _result([])
            return next(responses)

        session = SimpleNamespace(
            scalars=AsyncMock(return_value=_result([ds_id])),
            execute=AsyncMock(side_effect=execute),
        )
        return session, writes, locks

    dry_session, dry_writes, dry_locks = _make_session()
    dry_report = await rollup_search_metrics(
        dry_session, apply=False, benchmark="demo-bench"
    )
    assert dry_writes == []
    assert dry_locks == []
    assert dry_report.applied is False
    assert dry_report.benchmark == "demo-bench"
    assert dry_report.task_metrics["public"].total == 0
    assert dry_report.task_metrics["public"].deleted == 1
    assert dry_report.task_metrics["signed_in"].inserted == 1
    assert dry_report.task_metrics["signed_in"].scored == 1
    assert dry_report.benchmark_metrics["public"].total == 0
    assert dry_report.benchmark_metrics["signed_in"].inserted == 1
    assert seen_run_keys == [
        tuple(audience_keys(None)),
        tuple(account_run_keys()),
    ]

    apply_session, apply_writes, apply_locks = _make_session()
    apply_report = await rollup_search_metrics(
        apply_session, apply=True, benchmark="demo-bench"
    )
    assert apply_report.applied is True
    assert len(apply_locks) == 1
    assert "hashtext('zero-search-build')" in apply_locks[0]
    assert len(apply_writes) == 3
    assert apply_writes[0].startswith("INSERT INTO task_search_metrics")
    assert apply_writes[1].startswith("DELETE FROM task_search_metrics")
    assert apply_writes[2].startswith("INSERT INTO benchmark_search_metrics")


async def test_rollup_search_metrics_rejects_unknown_benchmark() -> None:
    """Scoping to an unknown benchmark raises RollupBenchmarkNotFoundError."""
    session = SimpleNamespace(scalars=AsyncMock(return_value=_result([])))
    with pytest.raises(RollupBenchmarkNotFoundError, match="missing-bench"):
        await rollup_search_metrics(
            session,  # type: ignore[arg-type]
            apply=False,
            benchmark="missing-bench",
        )


async def test_plan_and_apply_full_catalog_uses_single_bulk_queries_and_filters(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Full rollup runs single bulk queries, filters in Python, and splits writes."""
    ds_id = uuid4()
    t1 = uuid4()
    out_of_scope = uuid4()
    bulk_calls: list[tuple[list[UUID], tuple[str, ...]]] = []

    async def fake_bulk_run_times(
        _session: Any,
        task_ids: Sequence[UUID] | None = None,
        *,
        run_keys: Sequence[str] | None = None,
    ) -> dict[UUID, RunTimes]:
        keys = tuple(run_keys or ())
        bulk_calls.append((list(task_ids or ()), keys))
        if "audience:signed_in" in keys:
            return {t1: RunTimes(runs=2, median_seconds=18.0, p90_seconds=22.0)}
        return {}

    monkeypatch.setattr(rollup, "bulk_task_run_times", fake_bulk_run_times)
    monkeypatch.setattr(
        rollup,
        "task_run_times",
        AsyncMock(side_effect=AssertionError("full rollup must not call batched path")),
    )

    executed_sql: list[str] = []
    responses = iter(
        [
            _result([(ds_id, t1, _DIGEST_A)]),  # member_rows
            _result([]),  # standalone_versions
            _result([]),  # snap_tasks
            _result([]),  # trial_tasks
            _result(
                [
                    SimpleNamespace(
                        task_id=out_of_scope,
                        digest=_DIGEST_B,
                        benchmark="other",
                        source_adapter="a",
                        source_url="https://example.org/x.csv",
                        source_revision="r1",
                        imported_at=_NOW,
                        per_model_scores={"m1": 0.9},
                        typical_runtime_sec=10.0,
                    )
                ]
            ),  # full task_public_score_snapshots
            _result([]),  # benchmark_public_score_snapshots
            _result([]),  # bulk internal scores (public)
            _result(
                [
                    SimpleNamespace(
                        task_id=t1,
                        root_trial_id=uuid4(),
                        model_provider="openai",
                        resolved_model_name="gpt-5",
                        model_name="gpt-5",
                        eval_config_model_name=None,
                        score_reward=0.75,
                    ),
                    SimpleNamespace(
                        task_id=out_of_scope,
                        root_trial_id=uuid4(),
                        model_provider="openai",
                        resolved_model_name="gpt-5",
                        model_name="gpt-5",
                        eval_config_model_name=None,
                        score_reward=0.5,
                    ),
                ]
            ),  # bulk internal scores (signed_in)
            _result([]),  # existing task metrics
            _result([]),  # existing benchmark metrics
        ]
    )

    async def read_execute(stmt: Any) -> Any:
        sql = _compile_pg(stmt)
        executed_sql.append(sql)
        assert not sql.startswith(("INSERT", "DELETE", "UPDATE"))
        return next(responses)

    read_session = SimpleNamespace(
        scalars=AsyncMock(return_value=_result([ds_id])),
        execute=AsyncMock(side_effect=read_execute),
    )
    plan = await plan_search_metrics_rollup(read_session, benchmark=None)  # type: ignore[arg-type]

    assert plan.has_changes is True
    assert plan.report.applied is False
    assert [row.task_id for row in plan.task_upserts] == [t1]
    assert [row.dataset_id for row in plan.benchmark_upserts] == [ds_id]
    assert bulk_calls == [
        ([t1], tuple(audience_keys(None))),
        ([t1], tuple(account_run_keys())),
    ]
    # Full-catalog snapshot & score queries avoid ANY(uuid[]) filtering.
    snap_sql = executed_sql[4]
    assert "task_public_score_snapshots" in snap_sql
    assert "task_public_score_snapshots.task_id = ANY" not in snap_sql
    assert "scored_trials AS MATERIALIZED" in executed_sql[6]
    assert "scored_trials AS MATERIALIZED" in executed_sql[7]

    writes: list[str] = []

    async def write_execute(stmt: Any) -> Any:
        writes.append(_compile_pg(stmt))
        return _result([])

    write_session = SimpleNamespace(execute=AsyncMock(side_effect=write_execute))
    applied_report = await apply_search_metrics_rollup(
        write_session,  # type: ignore[arg-type]
        plan,
    )
    assert applied_report.applied is True
    assert plan.report.applied is False
    assert len(writes) == 2
    assert writes[0].startswith("INSERT INTO task_search_metrics")
    assert writes[1].startswith("INSERT INTO benchmark_search_metrics")


def test_cli_search_metrics_rollup_dry_run_apply_and_errors(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """CLI defaults to dry-run, dispatches --apply/--benchmark, and exits 2 on error."""
    calls: list[tuple[bool, str | None]] = []
    rolled_back: list[bool] = []

    @asynccontextmanager
    async def fake_session_scope():
        fake_session = SimpleNamespace(
            rollback=AsyncMock(side_effect=lambda: rolled_back.append(True))
        )
        yield fake_session

    async def fake_rollup(
        _session: Any, *, apply: bool = False, benchmark: str | None = None
    ) -> SearchMetricsRollupReport:
        calls.append((apply, benchmark))
        if benchmark == "missing":
            raise RollupBenchmarkNotFoundError(
                "no current canonical publication named 'missing'"
            )
        return SearchMetricsRollupReport(applied=apply, benchmark=benchmark)

    monkeypatch.setattr(cli, "session_scope", fake_session_scope)
    monkeypatch.setattr(cli, "rollup_search_metrics", fake_rollup)
    monkeypatch.setattr(cli, "dispose_engine", AsyncMock())
    monkeypatch.setattr(cli, "_run_asked_passes", AsyncMock())

    # Default is dry-run.
    assert cli.main(["search-metrics", "rollup"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["applied"] is False
    assert payload["benchmark"] is None
    assert calls[-1] == (False, None)
    assert len(rolled_back) == 1

    # Explicit --dry-run.
    assert cli.main(["search-metrics", "rollup", "--dry-run"]) == 0
    assert json.loads(capsys.readouterr().out)["applied"] is False
    assert calls[-1] == (False, None)
    assert len(rolled_back) == 2

    # Explicit --apply with --benchmark.
    assert cli.main(["search-metrics", "rollup", "--apply", "--benchmark", "demo"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["applied"] is True
    assert payload["benchmark"] == "demo"
    assert calls[-1] == (True, "demo")
    assert len(rolled_back) == 2

    # Unknown benchmark exits 2 with stderr message.
    assert cli.main(["search-metrics", "rollup", "--benchmark", "missing"]) == 2
    assert "missing" in capsys.readouterr().err

    # Mutually exclusive --apply and --dry-run rejected by parser.
    with pytest.raises(SystemExit) as exc:
        cli.main(["search-metrics", "rollup", "--apply", "--dry-run"])
    assert exc.value.code == 2
