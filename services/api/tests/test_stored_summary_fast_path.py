"""Unit tests for the combined stored coverage check in `stored_groups_summary`."""

from __future__ import annotations

from collections.abc import Collection
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from custom_benchmarks_unit_support import OWNER, benchmark
from fastapi import HTTPException

from ge_api.db.tables import AnalyzeGroupStats, CustomBenchmark
from ge_api.schemas import LeaderboardComparisonGroup
from ge_api.services import stored_leaderboard
from ge_api.services.stored_leaderboard import StoredCoverage
from ge_core.ports.identity import Principal, Role

READER = Principal(user_id="reader", role=Role.CONTRIBUTOR)
TASK = uuid4()


def _group(group_id: UUID) -> LeaderboardComparisonGroup:
    """One saved comparison group over a single task."""
    return LeaderboardComparisonGroup(
        group_id=group_id, name=str(group_id), task_ids=[TASK]
    )


def _row(
    bench: CustomBenchmark,
    group_id: UUID,
    *,
    trial_ids: list[UUID],
    page_trial_ids: list[UUID] | None,
    run_group_ids: list[UUID],
    named_run_group_ids: list[UUID] | None,
    task_ids: list[UUID] | None,
) -> AnalyzeGroupStats:
    """One stored default row for `stored_groups_summary`."""
    return AnalyzeGroupStats(
        benchmark_id=bench.benchmark_id,
        group_id=group_id,
        partition_id="",
        is_default=True,
        board_id=uuid4(),
        trial_ids=trial_ids,
        run_group_ids=run_group_ids,
        named_run_group_ids=named_run_group_ids,
        task_ids=task_ids,
        page_trial_ids=page_trial_ids,
        page_id=uuid4(),
        group_summary=_group(group_id).model_dump(mode="json"),
    )


def _install_rows(
    monkeypatch: pytest.MonkeyPatch,
    group_ids: list[UUID],
    rows: list[AnalyzeGroupStats],
) -> Any:
    """Wire `benchmark_owner`, `marks_of`, and a session returning *rows*."""
    definitions = [_group(gid).model_dump(mode="json") for gid in group_ids]
    listing = SimpleNamespace(definitions=AsyncMock(return_value=definitions))
    monkeypatch.setattr(stored_leaderboard, "benchmark_owner", lambda _b: listing)
    monkeypatch.setattr(stored_leaderboard, "marks_of", AsyncMock(return_value={}))
    from ge_api.services import leaderboard_groups

    monkeypatch.setattr(
        leaderboard_groups,
        "visible_benchmark_group_tasks",
        AsyncMock(return_value=[]),
    )
    return SimpleNamespace(
        execute=AsyncMock(return_value=SimpleNamespace(all=lambda: list(rows)))
    )


async def test_stored_groups_summary_checks_combined_coverage_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two stored groups run one `viewer_may_read_stored_page` check over the union."""
    bench = benchmark()
    g0, g1 = uuid4(), uuid4()
    shared_trial, t0, t1 = uuid4(), uuid4(), uuid4()
    shared_run, r0, r1 = uuid4(), uuid4(), uuid4()
    shared_named, n0, n1 = uuid4(), uuid4(), uuid4()
    shared_task, k0, k1 = uuid4(), uuid4(), uuid4()
    rows = [
        _row(
            bench,
            g0,
            trial_ids=[],
            page_trial_ids=[shared_trial, t0],
            run_group_ids=[shared_run, r0],
            named_run_group_ids=[shared_named, n0],
            task_ids=[shared_task, k0],
        ),
        _row(
            bench,
            g1,
            trial_ids=[t1],
            page_trial_ids=[shared_trial, t1],
            run_group_ids=[shared_run, r1],
            named_run_group_ids=[shared_named, n1],
            task_ids=[shared_task, k1],
        ),
    ]
    session = _install_rows(monkeypatch, [g0, g1], rows)
    seen: list[tuple[StoredCoverage, bool]] = []

    async def capture(
        _session: object,
        _principal: Principal,
        _benchmark: CustomBenchmark,
        coverage: StoredCoverage,
        *,
        include_history: bool = False,
    ) -> bool:
        """Record each coverage check."""
        seen.append((coverage, include_history))
        return True

    monkeypatch.setattr(stored_leaderboard, "viewer_may_read_stored_page", capture)

    summary = await stored_leaderboard.stored_groups_summary(session, bench, READER)

    assert summary is not None
    assert [g.group_id for g in summary.groups] == [g0, g1]
    assert summary.opens_group_id == g1
    assert len(seen) == 1
    coverage, include_history = seen[0]
    assert include_history is True
    assert coverage.page_trial_ids is None
    assert set(coverage.trial_ids) == {shared_trial, t0, t1}
    assert len(coverage.trial_ids) == 3
    assert set(coverage.run_group_ids) == {shared_run, r0, r1}
    assert len(coverage.run_group_ids) == 3
    assert set(coverage.named_run_group_ids) == {shared_named, n0, n1}
    assert len(coverage.named_run_group_ids) == 3
    assert set(coverage.task_ids) == {shared_task, k0, k1}
    assert len(coverage.task_ids) == 3


@pytest.mark.parametrize("refuse", ["trial", "run", "named_run", "task"])
async def test_stored_groups_summary_returns_none_when_any_group_is_refused(
    monkeypatch: pytest.MonkeyPatch, refuse: str
) -> None:
    """A hidden trial, run, named run, or task in any group refuses the summary."""
    bench = benchmark()
    g0, g1 = uuid4(), uuid4()
    t0, t1 = uuid4(), uuid4()
    r0, r1 = uuid4(), uuid4()
    n0, n1 = uuid4(), uuid4()
    k0, k1 = uuid4(), uuid4()
    rows = [
        _row(
            bench,
            g0,
            trial_ids=[],
            page_trial_ids=[t0],
            run_group_ids=[r0],
            named_run_group_ids=[n0],
            task_ids=[k0],
        ),
        _row(
            bench,
            g1,
            trial_ids=[t1],
            page_trial_ids=[t1],
            run_group_ids=[r1],
            named_run_group_ids=[n1],
            task_ids=[k1],
        ),
    ]
    session = _install_rows(monkeypatch, [g0, g1], rows)
    hidden = {"trial": t1, "run": r1, "named_run": n1, "task": k1}[refuse]
    trial_calls = 0

    async def authorize(
        _session: object, _principal: Principal, trial_ids: Collection[UUID]
    ) -> None:
        """Refuse when the hidden trial is in the combined trial set."""
        nonlocal trial_calls
        trial_calls += 1
        if hidden in trial_ids:
            raise HTTPException(404, "Trials unavailable")

    async def visible_runs(
        _session: object,
        _principal: Principal,
        _benchmark: CustomBenchmark,
        run_ids: Collection[UUID],
    ) -> set[UUID]:
        """Omit the hidden run id."""
        return set(run_ids) - {hidden}

    async def every_task(
        _session: object,
        _principal: Principal,
        task_ids: Collection[UUID],
        *,
        benchmark_id: UUID | None = None,
    ) -> bool:
        """Reject when the hidden task is present."""
        assert benchmark_id == bench.benchmark_id
        return hidden not in set(task_ids)

    monkeypatch.setattr(stored_leaderboard, "authorize_trial_set", authorize)
    monkeypatch.setattr(stored_leaderboard, "_visible_runs", visible_runs)
    monkeypatch.setattr(
        stored_leaderboard, "viewer_sees_no_extra_run", AsyncMock(return_value=True)
    )
    monkeypatch.setattr(stored_leaderboard, "viewer_sees_every_task", every_task)

    assert (
        await stored_leaderboard.stored_groups_summary(session, bench, READER) is None
    )
    assert trial_calls == 1


async def test_stored_groups_summary_uses_row_trial_ids_when_page_trial_ids_is_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A row without `page_trial_ids` contributes its `trial_ids` before the union."""
    bench = benchmark()
    g0, g1 = uuid4(), uuid4()
    legacy_t0, legacy_t1 = uuid4(), uuid4()
    held_counted, page_t0, page_t1 = uuid4(), uuid4(), uuid4()
    rows = [
        _row(
            bench,
            g0,
            trial_ids=[legacy_t0, legacy_t1],
            page_trial_ids=None,
            run_group_ids=[],
            named_run_group_ids=[],
            task_ids=[TASK],
        ),
        _row(
            bench,
            g1,
            trial_ids=[held_counted],
            page_trial_ids=[page_t0, page_t1],
            run_group_ids=[],
            named_run_group_ids=[],
            task_ids=[TASK],
        ),
    ]
    session = _install_rows(monkeypatch, [g0, g1], rows)
    checked: list[StoredCoverage] = []

    async def capture(
        _session: object,
        _principal: Principal,
        _benchmark: CustomBenchmark,
        coverage: StoredCoverage,
        *,
        include_history: bool = False,
    ) -> bool:
        """Record the combined coverage passed to the single check."""
        assert include_history is True
        checked.append(coverage)
        return True

    monkeypatch.setattr(stored_leaderboard, "viewer_may_read_stored_page", capture)
    monkeypatch.setattr(
        stored_leaderboard,
        "boards_viewer_reads",
        AsyncMock(return_value=set()),
    )

    summary = await stored_leaderboard.stored_groups_summary(session, bench, OWNER)

    assert summary is not None
    assert len(checked) == 1
    assert checked[0].page_trial_ids is None
    assert set(checked[0].trial_ids) == {legacy_t0, legacy_t1, page_t0, page_t1}
    assert held_counted not in checked[0].trial_ids


@pytest.mark.parametrize("missing", ["row", "task_ids", "named_run_group_ids"])
async def test_stored_groups_summary_returns_none_before_auth_on_missing_coverage(
    monkeypatch: pytest.MonkeyPatch, missing: str
) -> None:
    """Missing stored row or incomplete coverage returns None without calling auth."""
    bench = benchmark()
    g0, g1 = uuid4(), uuid4()
    first = _row(
        bench,
        g0,
        trial_ids=[uuid4()],
        page_trial_ids=[uuid4()],
        run_group_ids=[],
        named_run_group_ids=[],
        task_ids=[TASK],
    )
    rows: list[AnalyzeGroupStats] = [first]
    if missing != "row":
        rows.append(
            _row(
                bench,
                g1,
                trial_ids=[uuid4()],
                page_trial_ids=[uuid4()],
                run_group_ids=[],
                named_run_group_ids=None if missing == "named_run_group_ids" else [],
                task_ids=None if missing == "task_ids" else [TASK],
            )
        )
    session = _install_rows(monkeypatch, [g0, g1], rows)
    auth = AsyncMock(return_value=True)
    monkeypatch.setattr(stored_leaderboard, "viewer_may_read_stored_page", auth)

    assert (
        await stored_leaderboard.stored_groups_summary(session, bench, READER) is None
    )
    auth.assert_not_awaited()


async def test_stored_summary_includes_visible_run_versions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The reader's retained v1 contributes a team mode beside the ordinary v2."""
    from custom_benchmarks_unit_support import task

    from ge_api.services import leaderboard_groups, leaderboard_workflows

    held, group_id = benchmark(), uuid4()
    current = task("compare", version=2, tags=[])
    earlier = task("compare", version=1, tags=["team-harness"])
    row = _row(
        held,
        group_id,
        trial_ids=[],
        page_trial_ids=[],
        run_group_ids=[],
        named_run_group_ids=[],
        task_ids=[current.task_id],
    )
    session = _install_rows(monkeypatch, [group_id], [row])
    monkeypatch.setattr(
        stored_leaderboard, "viewer_may_read_stored_page", AsyncMock(return_value=True)
    )
    monkeypatch.setattr(
        leaderboard_workflows,
        "load_task_workflow_flags",
        AsyncMock(return_value=[current]),
    )
    monkeypatch.setattr(
        leaderboard_groups,
        "visible_benchmark_group_tasks",
        AsyncMock(return_value=[earlier, current]),
    )
    summary = await stored_leaderboard.stored_groups_summary(session, held, READER)
    assert summary is not None and summary.workflows is not None
    assert summary.workflows.modes == ["single", "team", "mixed"]


@pytest.mark.parametrize("path", ["editor", "summary", "stored"])
@pytest.mark.parametrize("access", ["readable", "private", "hidden_family"])
async def test_summary_tracks_saved_task_modes(
    monkeypatch: pytest.MonkeyPatch, path: str, access: str
) -> None:
    """The viewer must see both the saved version and its family to see its tags."""
    import sqlalchemy as sa
    from custom_benchmarks_unit_support import task

    from ge_api.services import leaderboard_groups as groups

    held, group_id = benchmark(), uuid4()
    current = task("compare", version=2, tags=[], visibility="benchmark")
    saved = task(
        "hidden_family" if access == "hidden_family" else "compare",
        version=1,
        task_id=TASK,
        visibility="private" if access == "private" else "benchmark",
        tags=["team-harness", "multi-step"],
    )
    row = _row(
        held,
        group_id,
        trial_ids=[],
        page_trial_ids=[],
        run_group_ids=[],
        named_run_group_ids=[],
        task_ids=[current.task_id],
    )
    visible_reader = groups.visible_benchmark_group_tasks
    session = _install_rows(monkeypatch, [group_id], [row])
    monkeypatch.setattr(
        stored_leaderboard, "viewer_may_read_stored_page", AsyncMock(return_value=True)
    )
    monkeypatch.setattr(groups, "benchmark_owner", stored_leaderboard.benchmark_owner)
    monkeypatch.setattr(groups, "_group_inputs", AsyncMock(return_value=([], [])))
    monkeypatch.setattr(groups, "visible_benchmark_group_tasks", visible_reader)

    async def fetch(_session: Any, query: sa.Select[Any]) -> list[tuple[Any, ...]]:
        """Simulate a saved alias with no authorized run and a public current member."""
        from sqlalchemy.dialects import postgresql

        sql = query.compile(dialect=postgresql.dialect())
        saved_requested = [TASK] in (sql.params or {}).values()
        if "run_group_tasks" not in str(sql):
            assert saved_requested
            return [(saved, access != "private")]
        assert query.whereclause is not None
        access_sql = str(groups._group_task_access(held, READER))
        assert any(
            access_sql in str(clause) for clause in query.whereclause.get_children()
        )
        if len(query.column_descriptions) == 1:
            return [(current,)]
        rows = [(current, True)]
        if saved_requested and access != "private":
            rows.append((saved, False))
        return rows

    monkeypatch.setattr(groups, "fetch_rows", fetch)
    monkeypatch.setattr(
        groups,
        "benchmark_member_families",
        AsyncMock(return_value={(current.org, current.name), (saved.org, saved.name)}),
    )
    if path == "stored":
        result = await stored_leaderboard.stored_groups_summary(session, held, READER)
    else:
        session.execute.return_value = SimpleNamespace(all=lambda: [])
        evidence = sa.select(sa.literal("pool").label("round_pool")).cte()
        monkeypatch.setattr(groups, "benchmark_evidence", lambda *_: evidence)
        monkeypatch.setattr(
            groups, "observed_harness_choices", AsyncMock(return_value=({}, {}))
        )
        monkeypatch.setattr(
            groups,
            "read_settings",
            AsyncMock(return_value=SimpleNamespace(version="v")),
        )
        if path == "summary":
            result = await groups.read_groups(session, held, READER, summary_only=True)
        else:
            result = await groups.read_groups(session, held, READER)
    assert result is not None and result.workflows is not None
    assert result.workflows.modes == (
        ["single", "team", "multi_step", "mixed"]
        if access == "readable"
        else ["single"]
    )
