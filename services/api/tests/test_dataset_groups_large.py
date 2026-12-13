"""Large-dataset leaderboard group and Analyze board queries avoid tuple-IN."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import CustomBenchmark, Task
from ge_api.services import analyze_stats, dataset_groups
from ge_core.ports.identity import Principal, Role

PG = postgresql.dialect()
DATASET_ID = UUID("e28919b9-1603-41b5-9225-a8dbdfe1ed36")
BENCHMARK_ID = UUID("5253b9ff-890b-4784-934c-c3a4437184ce")
GROUP_ID = UUID("00000000-0000-0000-0000-000000000010")
CONTRIBUTOR = Principal(user_id="contrib-1", role=Role.CONTRIBUTOR)


def _compile(stmt: Any) -> tuple[str, dict[str, Any]]:
    """Compile *stmt* for PostgreSQL with expanding binds rendered."""
    compiled = stmt.compile(dialect=PG, compile_kwargs={"render_postcompile": True})
    return str(compiled), dict(compiled.params)


def _session(**kwargs: Any) -> AsyncSession:
    """Build a mock AsyncSession namespace for database-free unit tests."""
    return cast(AsyncSession, SimpleNamespace(**kwargs))


def _task(org: str, name: str, version: int = 1, task_id: UUID | None = None) -> Task:
    """Build an unsaved Task instance matching the columns group reads access."""
    return SimpleNamespace(
        task_id=task_id or uuid4(),
        org=org,
        name=name,
        version=version,
    )  # type: ignore[return-value]


@pytest.mark.asyncio
async def test_read_dataset_groups_binds_large_family_set_without_tuple_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """22k dataset members bind once via jsonb_to_recordset instead of tuple IN."""
    members = [_task("supergpqa", f"task-{i}", version=2) for i in range(22_000)]
    captured: list[sa.Executable] = []

    async def fake_execute(stmt: sa.Executable) -> list[tuple[str, str, int]]:
        captured.append(stmt)
        return [
            ("supergpqa", "task-0", 1),
            ("supergpqa", "task-0", 2),
            ("supergpqa", "task-0", 3),
        ]

    session = _session(execute=fake_execute)
    monkeypatch.setattr(dataset_groups, "_members", AsyncMock(return_value=members))
    monkeypatch.setattr(
        dataset_groups,
        "observed_harness_choices",
        AsyncMock(return_value=({}, {})),
    )
    monkeypatch.setattr(dataset_groups, "_rows", AsyncMock(return_value=[]))

    result = await dataset_groups.read_dataset_groups(session, DATASET_ID, CONTRIBUTOR)

    assert len(captured) == 1
    sql, params = _compile(captured[0])
    assert "(tasks.org, tasks.name) IN (" not in sql
    assert "jsonb_to_recordset(" in sql
    assert "tasks.org = selected_families.org" in sql
    assert "tasks.name = selected_families.name" in sql
    assert "tasks.contributor_id =" in sql
    assert len(params) < 50
    bound_families = next(v for v in params.values() if isinstance(v, list))
    assert len(bound_families) == 22_000
    assert bound_families[0] == {"org": "supergpqa", "name": "task-0", "alias": ""}
    assert result.tasks[0].versions == [1, 2]
    assert result.tasks[1].versions == [2]
    assert result.task_versions == [1, 2]


@pytest.mark.asyncio
async def test_read_dataset_groups_empty_and_special_character_families(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Empty datasets skip version lookup; quotes, backslashes and unicode bind safe."""
    empty_session = _session(execute=AsyncMock())
    monkeypatch.setattr(dataset_groups, "_members", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        dataset_groups,
        "observed_harness_choices",
        AsyncMock(return_value=({}, {})),
    )
    monkeypatch.setattr(dataset_groups, "_rows", AsyncMock(return_value=[]))

    empty = await dataset_groups.read_dataset_groups(
        empty_session, DATASET_ID, CONTRIBUTOR
    )
    assert empty.tasks == []
    assert empty.task_versions == []
    cast(AsyncMock, empty_session.execute).assert_not_awaited()

    tricky = _task("o'rg\\a;b", 't"ask\\β;DROP', version=3)
    captured: list[sa.Executable] = []

    async def fake_execute(stmt: sa.Executable) -> list[tuple[str, str, int]]:
        captured.append(stmt)
        return [
            (tricky.org, tricky.name, 1),
            (tricky.org, tricky.name, 3),
            (tricky.org, tricky.name, 4),
        ]

    session = _session(execute=fake_execute)
    monkeypatch.setattr(dataset_groups, "_members", AsyncMock(return_value=[tricky]))

    result = await dataset_groups.read_dataset_groups(session, DATASET_ID, CONTRIBUTOR)
    sql, params = _compile(captured[0])
    assert "(tasks.org, tasks.name) IN (" not in sql
    bound_families = next(v for v in params.values() if isinstance(v, list))
    assert bound_families == [{"org": tricky.org, "name": tricky.name, "alias": ""}]
    assert result.tasks[0].versions == [1, 3]


@pytest.mark.asyncio
async def test_checked_dataset_and_group_bind_large_compared_families_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Dataset and custom-benchmark Analyze board reads avoid tuple-IN expansion."""
    big_families = {(f"org-{i % 5}", f"task-{i}") for i in range(22_000)}
    stored_row = SimpleNamespace(
        board_id=uuid4(),
        trial_ids=[],
        run_group_ids=[],
    )

    # Dataset path (_checked_dataset)
    group_row = SimpleNamespace(definition={"task_ids": []})
    monkeypatch.setattr(
        analyze_stats, "readable_group", AsyncMock(return_value=group_row)
    )
    monkeypatch.setattr(
        analyze_stats,
        "_partition_rows",
        AsyncMock(return_value=([stored_row], False)),
    )
    monkeypatch.setattr(analyze_stats, "authorize_trial_set", AsyncMock())
    monkeypatch.setattr(analyze_stats, "_compared_families", lambda _: big_families)
    ds_session = _session(get=AsyncMock(return_value=None))

    _, _, ds_compared, _ = await analyze_stats._checked_dataset(
        ds_session, CONTRIBUTOR, DATASET_ID, GROUP_ID, None
    )
    ds_sql, ds_params = _compile(ds_compared)
    assert "(tasks.org, tasks.name) IN (" not in ds_sql
    assert "jsonb_to_recordset(" in ds_sql
    assert "tasks.org = selected_families.org" in ds_sql
    assert "tasks.name = selected_families.name" in ds_sql
    assert len(ds_params) == 1
    assert len(next(iter(ds_params.values()))) == 22_000

    # Custom benchmark path (_checked_group)
    benchmark = cast(CustomBenchmark, SimpleNamespace(benchmark_id=BENCHMARK_ID))
    owner = SimpleNamespace(
        definitions=AsyncMock(return_value=[{"group_id": str(GROUP_ID), "name": "G"}])
    )
    monkeypatch.setattr(analyze_stats, "benchmark_owner", lambda _: owner)
    monkeypatch.setattr(
        analyze_stats,
        "saved_groups",
        lambda _: [SimpleNamespace(group_id=GROUP_ID)],
    )
    monkeypatch.setattr(
        analyze_stats,
        "read_groups",
        AsyncMock(return_value={stored_row.board_id: {"default": True}}),
    )
    monkeypatch.setattr(analyze_stats, "viewer_reads_all", AsyncMock(return_value=True))
    monkeypatch.setattr(
        analyze_stats, "_saved_families", AsyncMock(return_value=big_families)
    )
    cb_session = _session(get=AsyncMock(return_value=None))

    _, _, cb_compared, _ = await analyze_stats._checked_group(
        cb_session, CONTRIBUTOR, benchmark, GROUP_ID, None
    )
    cb_sql, cb_params = _compile(cb_compared)
    assert "(tasks.org, tasks.name) IN (" not in cb_sql
    assert "jsonb_to_recordset(" in cb_sql
    assert len(cb_params) == 1
    assert len(next(iter(cb_params.values()))) == 22_000

    # Empty families compile cleanly without error
    monkeypatch.setattr(analyze_stats, "_compared_families", lambda _: set())
    _, _, empty_compared, _ = await analyze_stats._checked_dataset(
        ds_session, CONTRIBUTOR, DATASET_ID, GROUP_ID, None
    )
    empty_sql, empty_params = _compile(empty_compared)
    assert "jsonb_to_recordset(" in empty_sql
    assert list(empty_params.values()) == [[]]


@pytest.mark.asyncio
async def test_analyze_stats_holdings_and_returned_parents_avoid_tuple_in() -> None:
    """_holdings, _dataset_holdings and returned_parents use array unnest for 22k."""
    families = [("org", f"t-{i}") for i in range(22_000)]

    # Empty short-circuits execute nothing
    empty_session = _session(execute=AsyncMock())
    assert await analyze_stats._holdings(empty_session, []) == {}
    assert await analyze_stats._dataset_holdings(empty_session, []) == {}
    assert await analyze_stats.returned_parents(empty_session, []) == {}
    cast(AsyncMock, empty_session.execute).assert_not_awaited()

    # _holdings
    h_captured: list[sa.Executable] = []

    async def h_exec(stmt: sa.Executable) -> list[tuple[UUID, str, str]]:
        h_captured.append(stmt)
        return [(BENCHMARK_ID, "org", "t-0")]

    held = await analyze_stats._holdings(
        _session(execute=h_exec), families, benchmark_id=BENCHMARK_ID
    )
    assert held == {BENCHMARK_ID: {("org", "t-0")}}
    h_sql, h_params = _compile(h_captured[0])
    assert "unnest(" in h_sql
    assert len(h_params) <= 6
    arrays = [v for v in h_params.values() if isinstance(v, list)]
    assert len(arrays) == 4
    assert all(len(a) == 22_000 for a in arrays)

    # _dataset_holdings
    d_captured: list[sa.Executable] = []

    async def d_exec(stmt: sa.Executable) -> list[tuple[UUID, str, str]]:
        d_captured.append(stmt)
        return [(DATASET_ID, "org", "t-1")]

    ds_held = await analyze_stats._dataset_holdings(
        _session(execute=d_exec), families, dataset_id=DATASET_ID
    )
    assert ds_held == {DATASET_ID: {("org", "t-1")}}
    d_sql, d_params = _compile(d_captured[0])
    assert "unnest(" in d_sql
    assert len(d_params) <= 4
    d_arrays = [v for v in d_params.values() if isinstance(v, list)]
    assert len(d_arrays) == 2
    assert list(zip(d_arrays[0], d_arrays[1], strict=True)) == sorted(families)

    # returned_parents
    r_captured: list[sa.Executable] = []

    async def r_exec(stmt: sa.Executable) -> list[tuple[str, str, str, str]]:
        r_captured.append(stmt)
        return [("org", "parent-0", "org", "t-0")]

    parents = await analyze_stats.returned_parents(_session(execute=r_exec), families)
    assert parents == {("org", "t-0"): {("org", "parent-0")}}
    r_sql, r_params = _compile(r_captured[0])
    assert "unnest(" in r_sql
    assert len(r_params) <= 4
    r_arrays = [v for v in r_params.values() if isinstance(v, list)]
    assert len(r_arrays) == 2
    assert list(zip(r_arrays[0], r_arrays[1], strict=True)) == sorted(families)
