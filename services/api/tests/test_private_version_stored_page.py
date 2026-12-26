"""Private regrade task versions gate stored group pages on REST and Zero (STA-1554)."""

from __future__ import annotations

import copy
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from ge_api.db.tables import AnalyzeGroupStats, CustomBenchmark, RunGroup, Task
from ge_api.schemas import LeaderboardComparisonGroup, LeaderboardGroupTaskChoice
from ge_api.services import (
    analyze_stats,
    leaderboard_totals,
    reader_changes,
    stored_leaderboard,
)
from ge_api.services import reader_group_pages as reader_pages
from ge_api.services.analyze_rebuild import RebuildPass
from ge_api.services.group_owners import GroupOwner
from ge_api.services.leaderboard_evidence_parts import split_evidence
from ge_api.services.leaderboard_groups import stored_definition
from ge_api.services.stored_leaderboard import page_id_for
from ge_core.ports.identity import Principal, Role

BENCHMARK_ID, GROUP_ID, BOARD_ID = UUID(int=101), UUID(int=102), UUID(int=103)
TASK_IN_V1, TASK_IN_V2 = UUID(int=111), UUID(int=112)
TASK_OUT_V2 = UUID(int=114)
TRIAL_IN_V1, TRIAL_IN_V2 = UUID(int=121), UUID(int=122)
RUN_A, RUN_B = UUID(int=131), UUID(int=132)
INSIDE, OUTSIDE = ("acme", "inside"), ("acme", "outside")
FAMILY, VERSION = "Task family not selected", "Task version outside range"
RUN, EMPTY = "Run group not selected", "Runs without eligible graded attempts"


def _definition(runs: list[UUID] | None = None, *, v_to: int = 2) -> dict[str, Any]:
    """Build a saved group comparing the inside family with run/version bounds."""
    group = LeaderboardComparisonGroup(
        group_id=GROUP_ID,
        name="Standard",
        task_ids=[TASK_IN_V1],
        run_group_ids=runs,
        task_version_from=1,
        task_version_to=v_to,
        harness_versions={"codex": ["1.0.0"]},
    )
    task = LeaderboardGroupTaskChoice(
        task_id=TASK_IN_V1, org=INSIDE[0], task_name=INSIDE[1], versions=[1]
    )
    return stored_definition(group, [task])


def _page_dict(
    exclusions: dict[str, int], trial_id: UUID = TRIAL_IN_V1
) -> dict[str, Any]:
    """Build a minimal scored leaderboard page with inline evidence and exclusions."""
    return {
        "items": [
            {
                "configuration_id": "c1",
                "completed_rounds": 1,
                "next_round_covered_tasks": 0,
                "evidence": [{"trial_id": str(trial_id), "score": 0.6}],
            }
        ],
        "incomplete": [],
        "exclusions": exclusions,
        "task_keys": [str(TASK_IN_V1)],
    }


def _stored_row(
    exclusions: dict[str, int],
    *,
    named: list[UUID] | None = None,
    tasks: list[UUID] | None = None,
    trials: list[UUID] | None = None,
) -> tuple[AnalyzeGroupStats, dict[str, Any]]:
    """Build a stored group row and its split evidence parts."""
    named_runs = [RUN_A] if named is None else named
    task_ids = [TASK_IN_V1] if tasks is None else tasks
    trial_ids = [TRIAL_IN_V1] if trials is None else trials
    page_id = page_id_for(
        BENCHMARK_ID, GROUP_ID, "p1", trial_ids, [RUN_A], named_runs, task_ids
    )
    page = _page_dict(exclusions, trial_ids[0])
    parts = {part.part: part for part in split_evidence(page, page_id)}
    row = AnalyzeGroupStats(
        benchmark_id=BENCHMARK_ID,
        group_id=GROUP_ID,
        board_id=BOARD_ID,
        partition_id="p1",
        page=page,
        page_id=page_id,
        page_trial_ids=trial_ids,
        trial_ids=trial_ids,
        run_group_ids=[RUN_A],
        named_run_group_ids=named_runs,
        task_ids=task_ids,
    )
    return row, parts


async def _viewer_allowed(
    monkeypatch: pytest.MonkeyPatch,
    row: AnalyzeGroupStats,
    *,
    visible_tasks: set[UUID],
    readable_trials: set[UUID] | None = None,
    visible_runs: list[UUID] | None = None,
) -> bool:
    """Evaluate `viewer_may_read_stored_page` against explicit task, trial, run sets."""
    trials = (
        set(row.page_trial_ids or row.trial_ids)
        if readable_trials is None
        else readable_trials
    )
    runs = list(row.named_run_group_ids or ()) if visible_runs is None else visible_runs

    async def check_trials(
        _session: Any, _principal: Any, asked: frozenset[UUID]
    ) -> None:
        """Raise 404 when any asked trial falls outside *trials*."""
        if not asked <= trials:
            from fastapi import HTTPException

            raise HTTPException(404, "Trials unavailable")

    async def check_tasks(
        _session: Any,
        _principal: Any,
        task_ids: Any,
        *,
        benchmark_id: UUID | None = None,
    ) -> bool:
        """Return whether every task id in *task_ids* is inside *visible_tasks*."""
        return set(task_ids) <= visible_tasks

    monkeypatch.setattr(stored_leaderboard, "authorize_trial_set", check_trials)
    monkeypatch.setattr(
        stored_leaderboard, "viewer_sees_no_extra_run", AsyncMock(return_value=True)
    )
    monkeypatch.setattr(stored_leaderboard, "viewer_sees_every_task", check_tasks)
    monkeypatch.setattr(
        stored_leaderboard, "visible_run_scope", lambda *_: (sa.true(),)
    )
    coverage = stored_leaderboard.coverage_of(row)
    assert coverage is not None
    return await stored_leaderboard.viewer_may_read_stored_page(
        SimpleNamespace(scalars=AsyncMock(return_value=runs)),
        Principal(user_id="reader", role=Role.CONTRIBUTOR),
        CustomBenchmark(benchmark_id=BENCHMARK_ID, owner_id="owner"),
        coverage,
        include_history=True,
    )


async def _run_full_build(
    monkeypatch: pytest.MonkeyPatch,
    *,
    regraded: set[UUID],
    covered_trials: list[UUID] | None = None,
    trial_tasks: list[UUID] | None = None,
    exclusions: dict[str, int] | None = None,
    run_group_ids: list[UUID] | None = None,
    v_to: int = 2,
    legacy: bool = False,
) -> AnalyzeGroupStats:
    """Run `_refresh_group` with mocked evidence and return the stored partition row."""
    trials = [TRIAL_IN_V1] if covered_trials is None else covered_trials
    t_tasks = [TASK_IN_V1] if trial_tasks is None else trial_tasks
    group = LeaderboardComparisonGroup(
        group_id=GROUP_ID,
        name="Standard",
        legacy=legacy,
        task_ids=[] if legacy else [TASK_IN_V1],
        run_group_ids=run_group_ids,
        task_version_from=1,
        task_version_to=v_to,
        harness_versions={} if legacy else {"codex": ["1.0.0"]},
    )
    page = SimpleNamespace(
        partition_id="p1",
        partitions=[SimpleNamespace(run_group_ids=[RUN_A])],
        unresolved_group_ids=[],
        revision=None,
        items=[],
        incomplete=[],
        task_keys=[str(TASK_IN_V1)],
        admitted_runs=None,
        scores_updating=False,
        scores_stale=False,
        model_dump_json=lambda **_: json.dumps(
            _page_dict(exclusions or {FAMILY: 1, EMPTY: 0}, trials[0])
        ),
    )
    kept, _ = _stored_row({}, named=[RUN_A], tasks=[TASK_IN_V1], trials=trials)
    stored: dict[str, Any] = {}

    async def scalars(statement: Any) -> list[UUID]:
        """Serve run scope, trial tasks and regraded task queries."""
        sql = str(statement.compile(dialect=postgresql.dialect()))
        if "ran_task_id" in sql or "trials.task_id != group_evidence.task_id" in sql:
            return sorted(regraded)
        if "FROM trials" in sql:
            return list(t_tasks)
        return [RUN_A, RUN_B]

    async def board(_session: Any, row: Any, t_ids: Any, r_ids: Any, *_: Any) -> None:
        """Capture the stored row from `_store_board`."""
        row.trial_ids, row.run_group_ids = t_ids, r_ids
        stored["row"] = row

    benchmark = CustomBenchmark(benchmark_id=BENCHMARK_ID, owner_id="owner")
    defined = SimpleNamespace(
        one=lambda: [getattr(benchmark, c) for c in analyze_stats._DEFINITION]
    )
    session = SimpleNamespace(
        execute=AsyncMock(side_effect=[[], defined]), scalars=scalars, flush=AsyncMock()
    )
    for name, value in {
        "benchmark_owner": lambda _: SimpleNamespace(
            definitions=AsyncMock(return_value=[])
        ),
        "saved_groups": lambda _: [group],
        "is_live_public": lambda _: False,
        "visible_run_scope": lambda *_: (RunGroup.submitted_by == "owner",),
        "group_entry": lambda *_: {},
        "_group_pages": AsyncMock(return_value=[page]),
        "_compared_task_ids": AsyncMock(return_value=[TASK_IN_V1]),
        "_listed_task_ids": AsyncMock(return_value=[TASK_IN_V1]),
        "read_saved_groups": AsyncMock(),
        "_document": AsyncMock(return_value=(trials, [RUN_A], {"group": {}}, None)),
        "_share_benchmark": AsyncMock(return_value=True),
        "_stored_partitions": AsyncMock(return_value={"p1": kept}),
        "built_boards": AsyncMock(return_value=set()),
        "scores_state": AsyncMock(return_value=(False, False)),
        "marks_of": AsyncMock(return_value={}),
        "store_evidence": AsyncMock(),
        "_store_board": board,
    }.items():
        monkeypatch.setattr(analyze_stats, name, value)
    monkeypatch.setattr(
        leaderboard_totals, "folded_evidence", AsyncMock(return_value=object())
    )
    monkeypatch.setattr(
        leaderboard_totals,
        "stored_owners",
        AsyncMock(return_value={("benchmark", BENCHMARK_ID, "")}),
    )
    owner = Principal(user_id="owner", role=Role.CONTRIBUTOR)
    computed = await analyze_stats._refresh_group(session, benchmark, owner, group)
    await computed.store(session)
    return stored["row"]


class _Result:
    """Minimal SQLAlchemy result double with `.all()`, `.tuples()` and iteration."""

    def __init__(self, rows: list[Any]) -> None:
        """Hold *rows* to expose through SQLAlchemy-style accessors."""
        self._rows = rows

    def all(self) -> list[Any]:
        """Return all rows as a list."""
        return self._rows

    def tuples(self) -> list[Any]:
        """Return all rows as a list of tuples."""
        return self._rows

    def __iter__(self):
        """Iterate over the held rows."""
        return iter(self._rows)


class RecountDatabase:
    """In-memory session double for `_recount_groups` with counts and regrade tasks."""

    def __init__(
        self,
        row: AnalyzeGroupStats,
        parts: dict[str, Any],
        counts: list[tuple[Any, ...]],
        trial_task_map: dict[UUID, UUID] | None = None,
    ) -> None:
        """Store the page row, evidence parts, outside counts and trial task mapping."""
        self.rows, self.parts, self.counts = [row], parts, counts
        self.trial_task_map = trial_task_map or {TRIAL_IN_V1: TASK_IN_V1}
        self.keyed: list[tuple[UUID, list[UUID], list[UUID]]] = []
        self.locked = False
        self.flush = AsyncMock()
        self.trial_queries = 0

    @asynccontextmanager
    async def __call__(self):
        """Yield this double as an async session."""
        yield self

    @asynccontextmanager
    async def begin(self):
        """Begin a write block with the lock initially unheld."""
        self.locked = False
        yield

    async def execute(self, statement: Any) -> Any:
        """Answer count, evidence, stored-page, task and trial-task statements."""
        sql = str(statement.compile(dialect=postgresql.dialect()))
        rows: list[Any] = []
        if "leaderboard_task_totals" in sql or "group_evidence" in sql:
            rows = list(self.counts)
        elif "analyze_board_parts.digest" in sql:
            rows = [(p.part, p.digest, p.content) for p in self.parts.values()]
        elif "exclusions" in sql:
            rows = [
                SimpleNamespace(
                    group_id=r.group_id,
                    board_id=r.board_id,
                    page_id=r.page_id,
                    exclusions=copy.deepcopy(r.page["exclusions"]),
                    task_keys=list(r.page.get("task_keys") or ()),
                    named_run_group_ids=r.named_run_group_ids,
                    run_group_ids=r.run_group_ids,
                    task_ids=r.task_ids,
                    trial_ids=r.trial_ids,
                    page_trial_ids=r.page_trial_ids,
                )
                for r in self.rows
            ]
        elif "analyze_group_stats" in sql:
            rows = [
                SimpleNamespace(group_id=r.group_id, board_id=r.board_id)
                for r in self.rows
            ]
        elif "FROM trials" in sql:
            self.trial_queries += 1
            rows = list(self.trial_task_map.items())
        elif "FROM tasks" in sql:
            rows = [
                (Task(task_id=TASK_IN_V1, org=INSIDE[0], name=INSIDE[1], version=1),)
            ]
        return _Result(rows)

    async def scalars(self, _statement: Any) -> list[Any]:
        """Return stored rows only once the group lock is held."""
        assert self.locked, "read stored rows before locking their group"
        return list(self.rows)

    async def get(self, _table: Any, _key: UUID) -> CustomBenchmark:
        """Return the unpublished benchmark owned by `owner`."""
        return CustomBenchmark(
            benchmark_id=BENCHMARK_ID, owner_id="owner", visibility="private"
        )


def _wire_recount(
    monkeypatch: pytest.MonkeyPatch,
    database: RecountDatabase,
    *,
    runs: list[UUID] | None = None,
) -> None:
    """Patch non-recount steps so `rebuild_benchmark` runs only `_recount_groups`."""

    async def keys(_session: Any, stored: Any) -> None:
        """Record the page id, named runs and task ids written for Zero keys."""
        database.keyed.append(
            (stored.page_id, list(stored.named_run_group_ids), list(stored.task_ids))
        )

    async def lock(_session: Any, *locked: UUID) -> None:
        """Mark the group lock held for this benchmark and group."""
        database.locked = list(locked) == [BENCHMARK_ID, GROUP_ID]

    async def evidence(_session: Any, _board: UUID, found: Any) -> None:
        """Replace stored evidence parts in memory."""
        database.parts = {part.part: part for part in found}

    for name, value in {
        "reading": lambda sessions: sessions,
        "marks_of": AsyncMock(return_value={}),
        "_store_keys": keys,
        "store_evidence": evidence,
        "_lock_group": lock,
        "_rebuild_step": AsyncMock(return_value=RebuildPass()),
        "benchmark_leaderboard": AsyncMock(side_effect=AssertionError("scored")),
        "benchmark_member_families": AsyncMock(return_value=frozenset({INSIDE})),
        "visible_run_scope": lambda *_: (RunGroup.submitted_by == "owner",),
        "scores_state": AsyncMock(return_value=(False, False)),
    }.items():
        monkeypatch.setattr(analyze_stats, name, value)
    for name in (
        "rebuild_model_group_settings",
        "_store_benchmark_rounds",
        "store_reader_model_pages",
    ):
        monkeypatch.setattr(analyze_stats, name, AsyncMock(return_value=RebuildPass()))
    for module, name in (
        (reader_changes, "store_reader_debt"),
        (reader_pages, "store_reader_group_pages"),
    ):
        monkeypatch.setattr(module, name, AsyncMock(return_value=RebuildPass()))
    monkeypatch.setattr(
        analyze_stats.DatabasePrincipalRepository,
        "read_principal",
        AsyncMock(return_value=Principal(user_id="owner", role=Role.CONTRIBUTOR)),
    )
    monkeypatch.setattr(
        GroupOwner, "definitions", AsyncMock(return_value=[_definition(runs)])
    )
    monkeypatch.setattr(
        leaderboard_totals,
        "stored_owners",
        AsyncMock(return_value={("benchmark", BENCHMARK_ID, "")}),
    )


async def test_full_build_records_outside_private_regrade_task_in_coverage(monkeypatch):
    """Outside private v2 enters `task_ids`, so a reader without v2 falls back."""
    row = await _run_full_build(
        monkeypatch, regraded={TASK_OUT_V2}, exclusions={FAMILY: 33, EMPTY: 0}
    )

    assert TASK_OUT_V2 in row.task_ids
    assert not await _viewer_allowed(monkeypatch, row, visible_tasks={TASK_IN_V1})
    assert await _viewer_allowed(
        monkeypatch, row, visible_tasks={TASK_IN_V1, TASK_OUT_V2}
    )


async def test_full_build_own_task_private_v2_admitted_refuses_reader_rows(monkeypatch):
    """Admitted own-task private v2 refuses reader so v2 scores never leak."""
    row = await _run_full_build(
        monkeypatch,
        regraded={TASK_IN_V2},
        covered_trials=[TRIAL_IN_V1, TRIAL_IN_V2],
        trial_tasks=[TASK_IN_V1, TASK_IN_V2],
        exclusions={EMPTY: 0},
    )

    assert TASK_IN_V2 in row.task_ids and TRIAL_IN_V2 in row.page_trial_ids
    assert not await _viewer_allowed(
        monkeypatch, row, visible_tasks={TASK_IN_V1}, readable_trials={TRIAL_IN_V1}
    )
    assert await _viewer_allowed(
        monkeypatch,
        row,
        visible_tasks={TASK_IN_V1, TASK_IN_V2},
        readable_trials={TRIAL_IN_V1, TRIAL_IN_V2},
    )


async def test_full_build_own_task_private_v2_excluded_refuses_reader_count(
    monkeypatch,
):
    """Own-task private v2 excluded by version range still enters `task_ids`."""
    row = await _run_full_build(
        monkeypatch,
        regraded={TASK_IN_V2},
        covered_trials=[TRIAL_IN_V1],
        trial_tasks=[TASK_IN_V1],
        exclusions={VERSION: 1, EMPTY: 0},
        v_to=1,
    )

    assert TASK_IN_V2 in row.task_ids
    assert not await _viewer_allowed(monkeypatch, row, visible_tasks={TASK_IN_V1})
    assert await _viewer_allowed(
        monkeypatch, row, visible_tasks={TASK_IN_V1, TASK_IN_V2}
    )


async def test_full_build_unselected_run_private_v2_refuses_reader(monkeypatch):
    """Private v2 in an unselected run enters `task_ids` to gate reader counts."""
    row = await _run_full_build(
        monkeypatch,
        regraded={TASK_OUT_V2},
        exclusions={RUN: 3, EMPTY: 0},
        run_group_ids=[RUN_A],
    )

    assert TASK_OUT_V2 in row.task_ids
    assert not await _viewer_allowed(monkeypatch, row, visible_tasks={TASK_IN_V1})


async def test_legacy_group_build_ignores_outside_regrade_tasks(monkeypatch):
    """Legacy groups have no exclusions or partitions so outside regrades stay out."""
    row = await _run_full_build(monkeypatch, regraded={TASK_OUT_V2}, legacy=True)

    assert TASK_OUT_V2 not in row.task_ids
    assert row.task_ids == [TASK_IN_V1]


async def test_recount_adds_outside_private_regrade_even_when_count_stays_equal(
    monkeypatch,
):
    """Regrading an outside task to private v2 updates `task_ids`, `page_id`, keys."""
    row, parts = _stored_row({FAMILY: 1, EMPTY: 0}, named=[RUN_A], tasks=[TASK_IN_V1])
    old_page_id = row.page_id
    database = RecountDatabase(
        row, parts, [(RUN_A, *INSIDE, 1, None), (RUN_A, *OUTSIDE, 1, [TASK_OUT_V2])]
    )
    _wire_recount(monkeypatch, database)

    assert (
        await analyze_stats.rebuild_benchmark(database, BENCHMARK_ID) == RebuildPass()
    )

    assert row.task_ids == sorted([TASK_IN_V1, TASK_OUT_V2])
    assert row.page_id != old_page_id
    assert database.keyed == [(row.page_id, [RUN_A], sorted([TASK_IN_V1, TASK_OUT_V2]))]
    assert not await _viewer_allowed(monkeypatch, row, visible_tasks={TASK_IN_V1})
    assert await _viewer_allowed(
        monkeypatch, row, visible_tasks={TASK_IN_V1, TASK_OUT_V2}
    )


async def test_recount_removes_deleted_outside_regrade_and_restores_reader_access(
    monkeypatch,
):
    """Deleting an outside private v2 drops it from `task_ids`, keeping own tasks."""
    row, parts = _stored_row(
        {FAMILY: 1, EMPTY: 0},
        named=[RUN_A],
        tasks=sorted([TASK_IN_V1, TASK_OUT_V2]),
    )
    old_page_id = row.page_id
    database = RecountDatabase(row, parts, [(RUN_A, *INSIDE, 1, None)])
    _wire_recount(monkeypatch, database)

    assert (
        await analyze_stats.rebuild_benchmark(database, BENCHMARK_ID) == RebuildPass()
    )

    assert row.task_ids == [TASK_IN_V1]
    assert row.page_id != old_page_id
    assert row.page_id == page_id_for(
        BENCHMARK_ID, GROUP_ID, "p1", [TRIAL_IN_V1], [RUN_A], [RUN_A], [TASK_IN_V1]
    )
    assert database.trial_queries == 1
    assert database.keyed == [(row.page_id, [RUN_A], [TASK_IN_V1])]
    assert await _viewer_allowed(monkeypatch, row, visible_tasks={TASK_IN_V1})


def test_attempt_counts_with_regrades_filters_strictly_to_non_slot_versions():
    """Stored regrade aggregation unnests slot and ran task ids with `!=` filter."""
    totals = sa.select(leaderboard_totals.LeaderboardTaskTotals).subquery("folded")
    stmt = leaderboard_totals.attempt_counts(totals, include_regrades=True)
    sql = str(stmt.compile(dialect=postgresql.dialect()))

    assert list(stmt.selected_columns.keys()) == [
        "round_pool",
        "org",
        "name",
        "attempts",
        "regraded_task_ids",
    ]
    assert (
        "unnest(folded.task_orgs, folded.family_names,"
        " folded.task_ids, folded.ran_task_ids)" in sql
    )
    assert "attempt.ran_task_id != attempt.slot_task_id" in sql


async def test_live_owner_attempts_with_regrades_filters_strictly_to_non_slot_versions(
    monkeypatch,
):
    """Live fallback joins `trials` and aggregates task ids differing from slot."""
    monkeypatch.setattr(
        leaderboard_totals, "stored_owners", AsyncMock(return_value=set())
    )
    monkeypatch.setattr(
        leaderboard_totals,
        "owner_scope",
        AsyncMock(return_value=leaderboard_totals.community_scope(BENCHMARK_ID)),
    )
    stmt = await leaderboard_totals.owner_attempts(
        AsyncMock(), ("benchmark", BENCHMARK_ID, ""), include_regrades=True
    )
    assert stmt is not None
    sql = str(stmt.compile(dialect=postgresql.dialect()))

    assert list(stmt.selected_columns.keys()) == [
        "round_pool",
        "org",
        "name",
        "attempts",
        "regraded_task_ids",
    ]
    assert "trials.task_id != group_evidence.task_id" in sql


async def test_recount_keeps_covered_trial_task_while_dropping_removed_regrade(
    monkeypatch,
):
    """Recount drops gone outside regrades but retains tasks of covered trials."""
    task_in_v0 = UUID(int=110)
    row, parts = _stored_row(
        {FAMILY: 1, EMPTY: 0},
        named=[RUN_A],
        tasks=sorted([task_in_v0, TASK_IN_V1, TASK_OUT_V2]),
    )
    database = RecountDatabase(
        row,
        parts,
        [(RUN_A, *INSIDE, 1, None)],
        trial_task_map={TRIAL_IN_V1: task_in_v0},
    )
    _wire_recount(monkeypatch, database)

    assert (
        await analyze_stats.rebuild_benchmark(database, BENCHMARK_ID) == RebuildPass()
    )

    assert row.task_ids == sorted([task_in_v0, TASK_IN_V1])
    assert database.trial_queries == 1


async def test_recount_skips_trial_lookup_when_no_extra_tasks_present(monkeypatch):
    """Unchanged benchmark groups without extra task ids issue zero trial lookups."""
    row, parts = _stored_row({FAMILY: 1, EMPTY: 0}, named=[RUN_A], tasks=[TASK_IN_V1])
    database = RecountDatabase(
        row, parts, [(RUN_A, *INSIDE, 1, None), (RUN_A, *OUTSIDE, 1, None)]
    )
    _wire_recount(monkeypatch, database)

    assert (
        await analyze_stats.rebuild_benchmark(database, BENCHMARK_ID) == RebuildPass()
    )

    assert database.trial_queries == 0
    assert database.keyed == []


async def test_owner_regrade_tasks_handles_empty_pools_and_live_fallback():
    """Empty pools skip queries; live fallback filters strictly on `!=` slot task."""
    session = SimpleNamespace(scalars=AsyncMock(return_value=[TASK_OUT_V2]))
    assert (
        await leaderboard_totals.owner_regrade_tasks(
            session, ("benchmark", BENCHMARK_ID, ""), [], stored=True
        )
        == set()
    )
    session.scalars.assert_not_awaited()

    found = await leaderboard_totals.owner_regrade_tasks(
        session,
        ("benchmark", BENCHMARK_ID, ""),
        [str(RUN_A)],
        stored=False,
        scope=leaderboard_totals.community_scope(BENCHMARK_ID),
    )
    assert found == {TASK_OUT_V2}
    sql = str(session.scalars.await_args.args[0].compile(dialect=postgresql.dialect()))
    assert "trials.task_id != group_evidence.task_id" in sql


async def test_ask_regrade_coverage_rebuilds_requests_only_missing_benchmarks(
    monkeypatch,
):
    """Startup backfill queries missing regrade ids and asks rebuilds for them."""
    asked: list[Any] = []
    statements: list[str] = []

    @asynccontextmanager
    async def sessions(pending: list[UUID]):
        """Yield a session double returning *pending* benchmark ids."""

        class _Session:
            """Session stub recording compiled SQL and supporting `begin()`."""

            @asynccontextmanager
            async def begin(self):
                """Yield a no-op transaction block."""
                yield

            async def scalars(self, statement: Any) -> list[UUID]:
                """Record compiled SQL and return *pending*."""
                statements.append(str(statement.compile(dialect=postgresql.dialect())))
                return list(pending)

        yield _Session()

    monkeypatch.setattr(
        analyze_stats,
        "request_rebuilds",
        lambda _s, owners, *, cause: asked.append((owners, cause)),
    )

    assert (
        await analyze_stats.ask_regrade_coverage_rebuilds(
            lambda: sessions([BENCHMARK_ID])
        )
        == 1
    )
    assert asked == [([("benchmark", BENCHMARK_ID)], "regrade_coverage")]
    assert "attempt.ran_task_id != attempt.slot_task_id" in statements[0]
    assert "ANY (analyze_group_stats.task_ids)" in statements[0]

    asked.clear()
    assert await analyze_stats.ask_regrade_coverage_rebuilds(lambda: sessions([])) == 0
    assert asked == []
