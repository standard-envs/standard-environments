"""Mocked unit tests for decision branches in task_qa_analyze and task_qa_issues."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any, cast
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.analysis_targets import AnalysisStatus
from ge_api.db.tables import Analysis, CustomBenchmark, ImprovementIssue
from ge_api.leaderboard_budget import MAX_READ_ROWS, LeaderboardCapacityExceeded
from ge_api.leaderboard_model_schemas import LeaderboardModelPage, LeaderboardModelRow
from ge_api.schemas import (
    BenchmarkLeaderboardEvidence,
    BenchmarkLeaderboardPage,
    BenchmarkLeaderboardRow,
    DatasetLeaderboardConfigurationRead,
    IssueVerdictRead,
)
from ge_api.services import task_qa_analyze, task_qa_issues
from ge_api.services.analyses import AnalysisFacts
from ge_api.services.custom_benchmark_leaderboard import BenchmarkRevisionNotFound
from ge_api.services.custom_benchmarks import CustomBenchmarkNotFound
from ge_api.services.improvement_issues import IssueMissing, IssueView
from ge_api.services.task_qa_analyze import (
    ResolvedRows,
    _model_rows,
    _standard_rows,
    analyze_context,
    freeze_analyze_context,
    retain_analyze_snapshot,
)
from ge_api.services.task_qa_issues import issue_start
from ge_api.task_qa_schemas import QA_TITLE_CHARS, QaAnalyzeSelection
from ge_core.ports.identity import Principal, Role


def _principal(user_id: str = "user-1") -> Principal:
    """Build a contributor principal for Task QA decision tests."""
    return Principal(user_id=user_id, role=Role.CONTRIBUTOR)


def _config(model_name: str = "gpt-5") -> DatasetLeaderboardConfigurationRead:
    """Build a real leaderboard configuration carrying extra non-snapshot fields."""
    return DatasetLeaderboardConfigurationRead(
        digest="sha256:" + "a" * 64,
        model_provider="openai",
        model_name=model_name,
        model_quantization="fp8",
        harness="harbor",
        harness_version="1.2.3",
        reasoning_effort="high",
        effective_reasoning_effort="high",
        judges=[],
    )


def _evidence(
    *,
    score: float,
    included: bool = True,
    group_id: UUID | None = None,
    job_id: UUID | None = None,
    task_id: UUID | None = None,
    trial_id: UUID | None = None,
    task_name: str = "task-a",
) -> BenchmarkLeaderboardEvidence:
    """Build one canonical leaderboard evidence attempt."""
    return BenchmarkLeaderboardEvidence(
        task_id=task_id or uuid4(),
        task_name=task_name,
        trial_id=trial_id or uuid4(),
        job_id=job_id or uuid4(),
        group_id=group_id or uuid4(),
        round_number=1,
        task_digest="b" * 64,
        score=score,
        included=included,
    )


def _row(
    configuration_id: str,
    evidence: list[BenchmarkLeaderboardEvidence],
    *,
    model_name: str = "gpt-5",
) -> BenchmarkLeaderboardRow:
    """Build a standard leaderboard row."""
    return BenchmarkLeaderboardRow(
        configuration_id=configuration_id,
        configuration=_config(model_name),
        mean_score=0.5 if evidence else None,
        completed_rounds=1 if evidence else 0,
        task_count=1,
        covered_tasks=1 if evidence else 0,
        next_round_covered_tasks=0,
        pass_at_k={},
        evidence=evidence,
    )


def _model_row(
    model_group_id: UUID,
    model_group_name: str,
    evidence: list[BenchmarkLeaderboardEvidence],
) -> LeaderboardModelRow:
    """Build a model-group leaderboard row."""
    return LeaderboardModelRow(
        configuration_id=f"cfg-{model_group_id}",
        configuration=_config(),
        mean_score=0.5 if evidence else None,
        completed_rounds=1 if evidence else 0,
        task_count=1,
        covered_tasks=1 if evidence else 0,
        next_round_covered_tasks=0,
        pass_at_k={},
        evidence=evidence,
        model_group_id=model_group_id,
        model_group_name=model_group_name,
    )


def _trial_digest(*trial_ids: UUID) -> str:
    """Compute the canonical SHA-256 evidence digest over sorted trial UUID strings."""
    encoded = json.dumps(sorted(map(str, trial_ids)), separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


def _selection(
    *,
    grouping: str = "standard",
    group_id: UUID | None = None,
    partition_id: str | None = None,
    revision: str = "rev-1",
    candidate_ids: list[str],
    trial_ids: list[UUID] | None = None,
    evidence_digest: str | None = None,
    analysis_ids: list[UUID] | None = None,
) -> QaAnalyzeSelection:
    """Build a validated Analyze selection."""
    return QaAnalyzeSelection.model_validate(
        {
            "grouping": grouping,
            "group_id": group_id or (uuid4() if grouping == "standard" else None),
            "partition_id": partition_id,
            "revision": revision,
            "candidate_ids": candidate_ids,
            "evidence_digest": evidence_digest or _trial_digest(*(trial_ids or [])),
            "analysis_ids": analysis_ids or [],
        }
    )


def _benchmark(benchmark_id: UUID | None = None) -> CustomBenchmark:
    """Build a real CustomBenchmark row."""
    return CustomBenchmark(
        benchmark_id=benchmark_id or uuid4(),
        owner_id="user-1",
        name="Private Bench",
    )


def _stub_analyze_source(
    monkeypatch: pytest.MonkeyPatch,
    *,
    grouping: str,
    resolved: ResolvedRows | Exception,
    benchmark: CustomBenchmark | Exception | None = None,
) -> None:
    """Wire load_owned and the grouping row source without patching analyze logic."""
    bench = benchmark if benchmark is not None else _benchmark()

    async def fake_load_owned(*_args: Any, **_kwargs: Any) -> CustomBenchmark:
        """Return the benchmark or raise the configured lookup error."""
        if isinstance(bench, Exception):
            raise bench
        return bench

    async def fake_source(*_args: Any, **_kwargs: Any) -> ResolvedRows:
        """Return the resolved rows or raise the configured read error."""
        if isinstance(resolved, Exception):
            raise resolved
        return resolved

    monkeypatch.setattr(task_qa_analyze, "load_owned", fake_load_owned)
    monkeypatch.setitem(task_qa_analyze.ROW_SOURCES, grouping, fake_source)


async def test_analyze_context_averages_only_included_scores(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only included evidence contributes to mean_score and scored_attempts."""
    g1, j1, j2, t1, t2 = (uuid4() for _ in range(5))
    ev_in = _evidence(score=0.8, included=True, group_id=g1, job_id=j1, task_id=t1)
    ev_out = _evidence(score=0.0, included=False, group_id=g1, job_id=j2, task_id=t2)
    row = _row("cfg-1", [ev_in, ev_out])
    analysis_id = uuid4()
    selection = _selection(
        candidate_ids=["row:cfg-1"],
        trial_ids=[ev_in.trial_id, ev_out.trial_id],
        analysis_ids=[analysis_id],
    )
    _stub_analyze_source(
        monkeypatch,
        grouping="standard",
        resolved=ResolvedRows("rev-1", None, "Saved Group", {"row:cfg-1": row}),
    )
    db = cast(AsyncSession, Mock())

    result = await analyze_context(db, _principal(), uuid4(), selection)

    [snap_row] = result["analyze_snapshot"]["rows"]
    assert result["analyze_snapshot"]["group_name"] == "Saved Group"
    assert snap_row["mean_score"] == 0.8
    assert snap_row["scored_attempts"] == 1
    assert set(snap_row["configuration"]) == {
        "model_name",
        "model_provider",
        "reasoning_effort",
        "effective_reasoning_effort",
        "harness",
        "harness_version",
    }
    assert result["task_ids"] == sorted([str(t1), str(t2)])
    assert result["group_ids"] == [str(g1)]
    assert result["selected_jobs"] == {str(g1): sorted([str(j1), str(j2)])}
    assert result["trial_ids"] == sorted([str(ev_in.trial_id), str(ev_out.trial_id)])
    assert result["analysis_ids"] == [str(analysis_id)]


async def test_analyze_context_deduplicates_candidates_and_narrows_run_keeping_extras(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Narrowed /run: candidates filter evidence, deduplicate ids, and retain extras."""
    mg_id, g1, g2 = uuid4(), uuid4(), uuid4()
    ev1 = _evidence(score=1.0, included=True, group_id=g1)
    ev2 = _evidence(score=0.0, included=True, group_id=g2)
    base_id = f"group:{mg_id}"
    narrow = f"{base_id}/run:{g1}"
    selection = _selection(
        grouping="models",
        candidate_ids=[narrow, narrow],
        trial_ids=[ev1.trial_id],
    )
    _stub_analyze_source(
        monkeypatch,
        grouping="models",
        resolved=ResolvedRows(
            "rev-1",
            None,
            "Model groups",
            {base_id: _row("cfg-1", [ev1, ev2])},
            extras={base_id: {"model_group": "Frontier"}},
        ),
    )
    db = cast(AsyncSession, Mock())

    result = await analyze_context(db, _principal(), uuid4(), selection)

    assert len(result["analyze_snapshot"]["rows"]) == 1
    [snap_row] = result["analyze_snapshot"]["rows"]
    assert snap_row["id"] == narrow
    assert snap_row["model_group"] == "Frontier"
    assert snap_row["run_ids"] == [str(g1)]
    assert snap_row["trial_ids"] == [str(ev1.trial_id)]
    assert result["trial_ids"] == [str(ev1.trial_id)]


async def test_analyze_context_allows_empty_whole_row_alongside_excluded_attempt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unrun whole row is allowed beside a row with trials; excluded gives None."""
    ev = _evidence(score=0.5, included=False)
    selection = _selection(
        candidate_ids=["row:empty", "row:excluded"],
        trial_ids=[ev.trial_id],
    )
    _stub_analyze_source(
        monkeypatch,
        grouping="standard",
        resolved=ResolvedRows(
            "rev-1",
            None,
            "Group",
            {
                "row:empty": _row("empty", []),
                "row:excluded": _row("excluded", [ev]),
            },
        ),
    )
    db = cast(AsyncSession, Mock())

    result = await analyze_context(db, _principal(), uuid4(), selection)

    empty_row, excluded_row = result["analyze_snapshot"]["rows"]
    assert empty_row["mean_score"] is None
    assert empty_row["scored_attempts"] == 0
    assert empty_row["trial_ids"] == []
    assert excluded_row["mean_score"] is None
    assert excluded_row["scored_attempts"] == 0
    assert result["trial_ids"] == [str(ev.trial_id)]


@pytest.mark.parametrize(
    ("bench_err", "source_err", "status", "detail"),
    [
        (CustomBenchmarkNotFound(), None, 404, "Private benchmark not found"),
        (None, BenchmarkRevisionNotFound(), 409, "Analyze group changed"),
        (
            None,
            LeaderboardCapacityExceeded("too many"),
            503,
            "Could not resolve Analyze evidence",
        ),
    ],
    ids=["missing-benchmark", "missing-revision", "capacity-exceeded"],
)
async def test_analyze_context_translates_read_errors(
    monkeypatch: pytest.MonkeyPatch,
    bench_err: Exception | None,
    source_err: Exception | None,
    status: int,
    detail: str,
) -> None:
    """Domain lookup errors map to their exact HTTP status codes and messages."""
    selection = _selection(candidate_ids=["row:cfg-1"], evidence_digest="0" * 64)
    _stub_analyze_source(
        monkeypatch,
        grouping="standard",
        benchmark=bench_err if bench_err is not None else _benchmark(),
        resolved=source_err
        if source_err is not None
        else ResolvedRows("rev-1", None, "G", {}),
    )
    db = cast(AsyncSession, Mock())

    with pytest.raises(HTTPException) as exc_info:
        await analyze_context(db, _principal(), uuid4(), selection)

    assert exc_info.value.status_code == status
    assert detail in str(exc_info.value.detail)


@pytest.mark.parametrize(
    ("resolved", "sel_partition", "detail"),
    [
        (ResolvedRows("rev-1", None, "G", {}, building=True), None, "still building"),
        (ResolvedRows("rev-2", None, "G", {}), None, "Analyze group changed"),
        (ResolvedRows("rev-1", "p2", "G", {}), "p1", "Analyze group changed"),
    ],
    ids=["building", "revision-mismatch", "partition-mismatch"],
)
async def test_analyze_context_refuses_building_or_stale_group(
    monkeypatch: pytest.MonkeyPatch,
    resolved: ResolvedRows,
    sel_partition: str | None,
    detail: str,
) -> None:
    """Building pages and revision or partition mismatches return 409."""
    selection = _selection(
        candidate_ids=["row:cfg-1"],
        partition_id=sel_partition,
        revision="rev-1",
        evidence_digest="0" * 64,
    )
    _stub_analyze_source(monkeypatch, grouping="standard", resolved=resolved)
    db = cast(AsyncSession, Mock())

    with pytest.raises(HTTPException) as exc_info:
        await analyze_context(db, _principal(), uuid4(), selection)

    assert exc_info.value.status_code == 409
    assert detail in str(exc_info.value.detail)


@pytest.mark.parametrize(
    ("candidate_ids", "rows", "digest_override", "detail"),
    [
        (["row:missing"], {}, "0" * 64, "An Analyze row is unavailable"),
        (
            [f"row:cfg-1/run:{uuid4()}"],
            {"row:cfg-1": _row("cfg-1", [_evidence(score=1.0)])},
            "0" * 64,
            "An Analyze row or run is unavailable",
        ),
        (
            ["row:empty"],
            {"row:empty": _row("empty", [])},
            "0" * 64,
            "no graded attempts yet",
        ),
        (
            ["row:cfg-1"],
            {"row:cfg-1": _row("cfg-1", [_evidence(score=1.0)])},
            "f" * 64,
            "Analyze attempts changed",
        ),
    ],
    ids=["missing-row", "missing-run", "no-trials", "digest-mismatch"],
)
async def test_analyze_context_refuses_unavailable_evidence_or_bad_digest(
    monkeypatch: pytest.MonkeyPatch,
    candidate_ids: list[str],
    rows: dict[str, BenchmarkLeaderboardRow],
    digest_override: str,
    detail: str,
) -> None:
    """Missing rows, empty narrowed runs, zero trials, and digest drift return 409."""
    selection = _selection(
        candidate_ids=candidate_ids,
        evidence_digest=digest_override,
    )
    _stub_analyze_source(
        monkeypatch,
        grouping="standard",
        resolved=ResolvedRows("rev-1", None, "G", rows),
    )
    db = cast(AsyncSession, Mock())

    with pytest.raises(HTTPException) as exc_info:
        await analyze_context(db, _principal(), uuid4(), selection)

    assert exc_info.value.status_code == 409
    assert detail in str(exc_info.value.detail)


@pytest.mark.parametrize(
    ("stored_groups", "expected_name"),
    [
        ("match", "Custom Saved"),
        ("miss", "Leaderboard group"),
    ],
    ids=["matched-group", "fallback-name"],
)
async def test_standard_rows_merges_items_incomplete_and_resolves_group_name(
    monkeypatch: pytest.MonkeyPatch,
    stored_groups: str,
    expected_name: str,
) -> None:
    """_standard_rows keys both items and incomplete by row: and falls back on name."""
    group_id = uuid4()
    bench = _benchmark()
    item_row = _row("c1", [_evidence(score=1.0)])
    inc_collision = _row("c1", [_evidence(score=0.25)])
    inc_row = _row("c2", [_evidence(score=0.0)])
    page = BenchmarkLeaderboardPage(
        items=[item_row],
        total=1,
        limit=100,
        offset=0,
        benchmark_id=bench.benchmark_id,
        group_id=group_id,
        partition_id="part-1",
        revision="rev-9",
        revisions=[],
        incomplete=[inc_collision, inc_row],
        unresolved_group_ids=[],
        building=True,
    )
    saved = (
        [{"group_id": str(group_id), "name": "Custom Saved"}]
        if stored_groups == "match"
        else [{"group_id": str(uuid4()), "name": "Other"}]
    )

    class _Owner:
        """Minimal benchmark owner returning saved group definitions."""

        async def definitions(self, _db: AsyncSession) -> list[dict[str, Any]]:
            """Return configured saved group dicts."""
            return saved

    read_mock = AsyncMock(return_value=page)
    monkeypatch.setattr(task_qa_analyze, "read_leaderboard", read_mock)
    monkeypatch.setattr(task_qa_analyze, "benchmark_owner", lambda _b: _Owner())
    selection = _selection(
        group_id=group_id,
        partition_id="part-1",
        revision="rev-9",
        candidate_ids=["row:c1"],
        evidence_digest="0" * 64,
    )
    db = cast(AsyncSession, Mock())
    principal = _principal()

    resolved = await _standard_rows(db, principal, bench, selection)

    read_mock.assert_awaited_once_with(
        db,
        bench,
        principal,
        revision="rev-9",
        group_id=group_id,
        partition_id="part-1",
        limit=MAX_READ_ROWS,
        offset=0,
        include_usage=False,
    )
    assert resolved.revision == "rev-9"
    assert resolved.partition_id == "part-1"
    assert resolved.group_name == expected_name
    assert set(resolved.rows) == {"row:c1", "row:c2"}
    assert resolved.rows["row:c1"] is inc_collision
    assert resolved.building is True


async def test_model_rows_keys_by_model_group_and_populates_extras(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """_model_rows merges incomplete and items under group: ids with model_group."""
    bench = _benchmark()
    mg1, mg2 = uuid4(), uuid4()
    item_mg1 = _model_row(mg1, "Alpha", [_evidence(score=1.0)])
    inc_mg1 = _model_row(mg1, "Alpha Stale", [])
    page = LeaderboardModelPage(
        items=[item_mg1],
        total=1,
        limit=100,
        offset=0,
        benchmark_id=bench.benchmark_id,
        revision="rev-m",
        revisions=[],
        incomplete=[inc_mg1, _model_row(mg2, "Beta", [])],
        unresolved_group_ids=[],
        building=False,
    )
    ctx_sentinel = object()
    ctx_mock = AsyncMock(return_value=ctx_sentinel)
    page_mock = AsyncMock(return_value=page)
    monkeypatch.setattr(task_qa_analyze, "model_group_context", ctx_mock)
    monkeypatch.setattr(task_qa_analyze, "model_group_page", page_mock)
    selection = _selection(
        grouping="models",
        revision="rev-m",
        candidate_ids=[f"group:{mg1}"],
        evidence_digest="0" * 64,
    )
    db = cast(AsyncSession, Mock())

    resolved = await _model_rows(db, _principal(), bench, selection)

    page_mock.assert_awaited_once_with(
        db, ctx_sentinel, limit=MAX_READ_ROWS, include_usage=False
    )
    assert resolved.revision == "rev-m"
    assert resolved.partition_id is None
    assert resolved.group_name == "Model groups"
    assert set(resolved.rows) == {f"group:{mg1}", f"group:{mg2}"}
    assert resolved.rows[f"group:{mg1}"] is item_mg1
    assert resolved.extras == {
        f"group:{mg1}": {"model_group": "Alpha"},
        f"group:{mg2}": {"model_group": "Beta"},
    }
    assert resolved.building is False


async def test_freeze_analyze_context_skips_when_unselected_or_already_frozen(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No selection or an existing snapshot returns context without resolving."""
    resolve_mock = AsyncMock(
        return_value={
            "task_ids": [],
            "group_ids": [],
            "trial_ids": [],
            "analysis_ids": [],
            "selected_jobs": {},
            "analyze_snapshot": {"group_name": "Recomputed", "rows": []},
        }
    )
    monkeypatch.setattr(task_qa_analyze, "analyze_context", resolve_mock)
    db = cast(AsyncSession, Mock())
    sel = _selection(candidate_ids=["row:c1"], evidence_digest="0" * 64)

    plain: dict[str, Any] = {"task_ids": []}
    already: dict[str, Any] = {
        "task_ids": [],
        "group_ids": [],
        "trial_ids": [],
        "analysis_ids": [],
        "selected_jobs": {},
        "analyze_selection": sel.model_dump(mode="json"),
        "analyze_snapshot": {"group_name": "Frozen", "rows": []},
    }

    assert await freeze_analyze_context(db, _principal(), uuid4(), plain) is plain
    assert await freeze_analyze_context(db, _principal(), uuid4(), already) is already
    resolve_mock.assert_not_awaited()


async def test_freeze_analyze_context_requires_private_benchmark() -> None:
    """Freezing an Analyze selection without a benchmark_id raises 422."""
    db = cast(AsyncSession, Mock())
    ctx = {"analyze_selection": {"revision": "rev-1"}}

    with pytest.raises(HTTPException) as exc_info:
        await freeze_analyze_context(db, _principal(), None, ctx)

    assert exc_info.value.status_code == 422
    assert "private benchmark" in str(exc_info.value.detail)


async def test_freeze_analyze_context_attaches_snapshot_when_sets_match(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Order-insensitive matching evidence gets the resolved analyze_snapshot."""
    g1, j1, j2, t1, t2 = (uuid4() for _ in range(5))
    ev1 = _evidence(score=1.0, group_id=g1, job_id=j1, task_id=t1)
    ev2 = _evidence(score=0.5, group_id=g1, job_id=j2, task_id=t2)
    a1, a2 = uuid4(), uuid4()
    selection = _selection(
        candidate_ids=["row:cfg-1"],
        trial_ids=[ev1.trial_id, ev2.trial_id],
        analysis_ids=[a1, a2],
    )
    _stub_analyze_source(
        monkeypatch,
        grouping="standard",
        resolved=ResolvedRows(
            "rev-1", None, "Group A", {"row:cfg-1": _row("cfg-1", [ev1, ev2])}
        ),
    )
    context = {
        "task_ids": [str(t2), str(t1)],
        "group_ids": [str(g1)],
        "trial_ids": [str(ev2.trial_id), str(ev1.trial_id)],
        "analysis_ids": [str(a2), str(a1)],
        "selected_jobs": {str(g1): [str(j2), str(j1)]},
        "job_ids": [],
        "analyze_selection": selection.model_dump(mode="json"),
    }
    db = cast(AsyncSession, Mock())

    frozen = await freeze_analyze_context(db, _principal(), uuid4(), context)

    assert frozen["analyze_snapshot"]["group_name"] == "Group A"
    assert len(frozen["analyze_snapshot"]["rows"]) == 1


@pytest.mark.parametrize(
    ("bad_field", "expected_detail"),
    [
        ("task_ids", "Evidence must match"),
        ("group_ids", "Evidence must match"),
        ("trial_ids", "Evidence must match"),
        ("analysis_ids", "Evidence must match"),
        ("selected_jobs", "Executions must match"),
        ("job_ids", "Executions must match"),
    ],
)
async def test_freeze_analyze_context_rejects_mismatched_scope_or_jobs(
    monkeypatch: pytest.MonkeyPatch,
    bad_field: str,
    expected_detail: str,
) -> None:
    """Any drifted evidence set or stray job_ids causes freeze to raise 422."""
    g1, j1, t1, a1 = (uuid4() for _ in range(4))
    ev = _evidence(score=1.0, group_id=g1, job_id=j1, task_id=t1)
    selection = _selection(
        candidate_ids=["row:cfg-1"],
        trial_ids=[ev.trial_id],
        analysis_ids=[a1],
    )
    _stub_analyze_source(
        monkeypatch,
        grouping="standard",
        resolved=ResolvedRows(
            "rev-1", None, "Group A", {"row:cfg-1": _row("cfg-1", [ev])}
        ),
    )
    context: dict[str, Any] = {
        "task_ids": [str(t1)],
        "group_ids": [str(g1)],
        "trial_ids": [str(ev.trial_id)],
        "analysis_ids": [str(a1)],
        "selected_jobs": {str(g1): [str(j1)]},
        "job_ids": [],
        "analyze_selection": selection.model_dump(mode="json"),
    }
    if bad_field == "selected_jobs":
        context["selected_jobs"] = {str(g1): [str(uuid4())]}
    elif bad_field == "job_ids":
        context["job_ids"] = [str(j1)]
    else:
        context[bad_field] = [str(uuid4())]
    db = cast(AsyncSession, Mock())

    with pytest.raises(HTTPException) as exc_info:
        await freeze_analyze_context(db, _principal(), uuid4(), context)

    assert exc_info.value.status_code == 422
    assert expected_detail in str(exc_info.value.detail)


def test_retain_analyze_snapshot_matches_legacy_baseline_and_drops_on_drift() -> None:
    """Permission-only updates keep snapshots across legacy selection forms."""
    gid = str(uuid4())
    legacy_selection = {
        "group_id": gid,
        "revision": "rev-1",
        "candidate_ids": ["row:c1"],
        "evidence_digest": "a" * 64,
        "baseline_id": "legacy-base",
    }
    current_selection = {
        "grouping": "standard",
        "group_id": gid,
        "partition_id": None,
        "revision": "rev-1",
        "candidate_ids": ["row:c1"],
        "evidence_digest": "a" * 64,
        "analysis_ids": [],
    }
    snap = {"group_name": "Saved", "rows": []}
    previous = {
        "analyze_selection": legacy_selection,
        "analyze_snapshot": snap,
        "task_ids": ["t1"],
        "group_ids": ["g1"],
        "job_ids": [],
        "trial_ids": ["tr1"],
        "analysis_ids": [],
        "selected_jobs": {"g1": ["j1"]},
    }
    same_evidence = {
        "analyze_selection": current_selection,
        "task_ids": ["t1"],
        "group_ids": ["g1"],
        "job_ids": [],
        "trial_ids": ["tr1"],
        "analysis_ids": [],
        "selected_jobs": {"g1": ["j1"]},
        "editable_paths": ["instruction.md"],
    }

    kept = retain_analyze_snapshot(same_evidence, previous)
    assert kept["analyze_snapshot"] == snap
    assert kept["editable_paths"] == ["instruction.md"]

    drifted = retain_analyze_snapshot({**same_evidence, "trial_ids": ["tr2"]}, previous)
    assert "analyze_snapshot" not in drifted

    no_prior = retain_analyze_snapshot(
        same_evidence, {k: v for k, v in previous.items() if k != "analyze_snapshot"}
    )
    assert "analyze_snapshot" not in no_prior


@dataclass(frozen=True)
class _AttemptRow:
    """Tuple-shaped attempt projection matching task_qa_issues.issue_start."""

    analysis_id: UUID
    group_id: UUID | None
    job_id: UUID
    task_id: UUID | None
    trial_id: UUID | None
    task_name: str


def _issue_view(
    *,
    benchmark_id: UUID,
    origin_analysis_id: UUID,
    tasks: list[str],
    change: str,
    expect: str | None = None,
    verdict_analysis_ids: list[UUID] | None = None,
) -> IssueView:
    """Build a real IssueView with real ImprovementIssue and IssueVerdictRead."""
    suggestion: dict[str, Any] = {"change": change}
    if expect is not None:
        suggestion["expect"] = expect
    issue = ImprovementIssue(
        issue_id=uuid4(),
        custom_benchmark_id=benchmark_id,
        origin_analysis_id=origin_analysis_id,
        suggestion_id="s1",
        suggestion=suggestion,
        tasks=tasks,
    )
    verdicts = tuple(
        IssueVerdictRead(
            analysis_id=aid,
            group_id=None,
            verdict="confirmed",
            evidence="ev",
            configuration=None,
            at=None,
        )
        for aid in (verdict_analysis_ids or [])
    )
    return IssueView(issue=issue, group_id=None, may_dismiss=True, verdicts=verdicts)


async def test_issue_start_raises_404_when_missing_or_benchmark_mismatches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Missing issues and cross-benchmark issues both raise 404."""
    db = cast(
        AsyncSession,
        Mock(
            scalars=AsyncMock(return_value=[]),
            execute=AsyncMock(return_value=Mock(all=Mock(return_value=[]))),
        ),
    )
    monkeypatch.setattr(
        task_qa_issues, "readable_issue", AsyncMock(side_effect=IssueMissing())
    )
    with pytest.raises(HTTPException) as missing_exc:
        await issue_start(db, _principal(), uuid4(), uuid4())
    assert missing_exc.value.status_code == 404

    view = _issue_view(
        benchmark_id=uuid4(),
        origin_analysis_id=uuid4(),
        tasks=[],
        change="tighten prompt",
    )
    monkeypatch.setattr(task_qa_issues, "readable_issue", AsyncMock(return_value=view))
    with pytest.raises(HTTPException) as wrong_bench_exc:
        await issue_start(db, _principal(), uuid4(), view.issue.issue_id)
    assert wrong_bench_exc.value.status_code == 404


async def test_issue_start_filters_tasks_skips_job_target_lookup_and_truncates_title(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Grouped analyses skip analysis_facts, filter to issue.tasks, and cap title."""
    bench_id, a1, a2, g1, j1, j2, t1, t2, tr1, tr2 = (uuid4() for _ in range(10))
    long_change = "x" * (QA_TITLE_CHARS + 30)
    view = _issue_view(
        benchmark_id=bench_id,
        origin_analysis_id=a1,
        tasks=["wanted-task"],
        change=long_change,
        expect="passes",
        verdict_analysis_ids=[a1, a2],
    )
    r1 = Analysis(analysis_id=a1, group_id=g1, status=AnalysisStatus.READY)
    r2 = Analysis(analysis_id=a2, group_id=g1, status=AnalysisStatus.READY)
    attempts = [
        _AttemptRow(a1, g1, j1, t1, tr1, "wanted-task"),
        _AttemptRow(a2, g1, j2, t2, tr2, "other-task"),
    ]
    execute = AsyncMock(return_value=Mock(all=Mock(return_value=attempts)))
    db = cast(
        AsyncSession,
        Mock(scalars=AsyncMock(return_value=[r1, r2]), execute=execute),
    )
    facts_mock = AsyncMock()
    monkeypatch.setattr(task_qa_issues, "readable_issue", AsyncMock(return_value=view))
    monkeypatch.setattr(task_qa_issues, "analysis_facts", facts_mock)

    result = await issue_start(db, _principal(), bench_id, view.issue.issue_id)

    facts_mock.assert_not_awaited()
    assert result["context"]["task_ids"] == [str(t1)]
    assert result["context"]["trial_ids"] == [str(tr1)]
    assert result["context"]["group_ids"] == [str(g1)]
    assert result["context"]["selected_jobs"] == {str(g1): [str(j1)]}
    assert result["context"]["analysis_ids"] == [str(a1)]
    assert result["context"]["issue_id"] == str(view.issue.issue_id)
    assert len(result["title"]) == QA_TITLE_CHARS
    assert result["title"].startswith("Refine: ")
    assert result["objective"] == f"{long_change} Expected: passes"


async def test_issue_start_falls_back_to_all_attempts_when_no_task_matches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unmatched issue.tasks falls back to all attempts and bare objective."""
    bench_id, a1, g1, j1, t1, tr1 = (uuid4() for _ in range(6))
    view = _issue_view(
        benchmark_id=bench_id,
        origin_analysis_id=a1,
        tasks=["absent-task"],
        change="fix instructions",
        expect=None,
    )
    r1 = Analysis(analysis_id=a1, group_id=g1, status=AnalysisStatus.READY)
    attempts = [_AttemptRow(a1, g1, j1, t1, tr1, "actual-task")]
    db = cast(
        AsyncSession,
        Mock(
            scalars=AsyncMock(return_value=[r1]),
            execute=AsyncMock(return_value=Mock(all=Mock(return_value=attempts))),
        ),
    )
    monkeypatch.setattr(task_qa_issues, "readable_issue", AsyncMock(return_value=view))

    result = await issue_start(db, _principal(), bench_id, view.issue.issue_id)

    assert result["context"]["task_ids"] == [str(t1)]
    assert result["context"]["trial_ids"] == [str(tr1)]
    assert result["context"]["analysis_ids"] == [str(a1)]
    assert result["objective"] == "fix instructions"


async def test_issue_start_filters_jobs_targets_by_run_group_membership_and_superset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Jobs-target reports open only when every job they read belongs to a group."""
    bench_id, a_ok, a_partial, g1 = uuid4(), uuid4(), uuid4(), uuid4()
    j1, j2, j_orphan = uuid4(), uuid4(), uuid4()
    t1, t2, t_orphan = uuid4(), uuid4(), uuid4()
    tr1, tr2, tr_orphan = uuid4(), uuid4(), uuid4()
    view = _issue_view(
        benchmark_id=bench_id,
        origin_analysis_id=a_ok,
        tasks=[],
        change="clarify",
        verdict_analysis_ids=[a_partial],
    )
    # Review finding shown invalid: CLAUDE.md Tests rule 5 forbids DB-backed tests and
    # STA-266C forbids SQL text asserts, so the SQL READY filter stays unpinned here.
    r_ok = Analysis(analysis_id=a_ok, group_id=None, status=AnalysisStatus.READY)
    r_partial = Analysis(
        analysis_id=a_partial, group_id=None, status=AnalysisStatus.READY
    )
    attempts = [
        _AttemptRow(a_ok, None, j1, t1, tr1, "t1"),
        _AttemptRow(a_ok, None, j2, t2, tr2, "t2"),
        _AttemptRow(a_partial, None, j_orphan, t_orphan, tr_orphan, "t3"),
    ]
    held_pairs = [(g1, j1), (g1, j2)]
    execute = AsyncMock(side_effect=[Mock(all=Mock(return_value=attempts)), held_pairs])
    db = cast(
        AsyncSession,
        Mock(scalars=AsyncMock(return_value=[r_ok, r_partial]), execute=execute),
    )
    facts = AnalysisFacts(
        job_ids={a_ok: [j1, j2], a_partial: [j2, j_orphan]},
        current_revisions={},
        readable=frozenset({a_ok, a_partial}),
    )
    monkeypatch.setattr(task_qa_issues, "readable_issue", AsyncMock(return_value=view))
    monkeypatch.setattr(task_qa_issues, "analysis_facts", AsyncMock(return_value=facts))

    result = await issue_start(db, _principal(), bench_id, view.issue.issue_id)

    assert result["context"]["group_ids"] == [str(g1)]
    assert result["context"]["selected_jobs"] == {str(g1): sorted([str(j1), str(j2)])}
    assert result["context"]["task_ids"] == sorted([str(t1), str(t2)])
    assert result["context"]["trial_ids"] == sorted([str(tr1), str(tr2)])
    assert result["context"]["analysis_ids"] == [str(a_ok)]
