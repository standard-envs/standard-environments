"""Batched custom benchmark member counts and readiness endpoint (no database, <1s)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException

from ge_api.routers import custom_benchmarks as router_mod
from ge_api.schemas import (
    CustomBenchmarkTaskCountsRequest,
    ForkOriginRead,
    RunAdmission,
    RunReadinessRead,
)
from ge_api.services import custom_benchmarks as service_mod
from ge_core.ports.identity import Principal, Role


def _principal(user_id: str = "user-1", role: Role = Role.CONTRIBUTOR) -> Principal:
    """Return a minimal authenticated principal for unit tests."""
    return Principal(
        user_id=user_id,
        role=role,
        display_name=user_id,
    )


def _fake_task(name: str, *, org: str = "acme") -> Any:
    """Return a lightweight task stand-in with id, org, and name."""
    return SimpleNamespace(task_id=uuid4(), org=org, name=name, digest=f"sha256:{name}")


@pytest.mark.asyncio
async def test_member_counts_service_scopes_graded_counts_and_collects_unrunnable() -> (
    None
):
    """member_counts grades only requested page tasks, keeps exact runnable_to can_run,
    and returns unrunnable_task_ids across all visible members."""
    benchmark_id = uuid4()
    principal = _principal()
    page_task = _fake_task("alpha")
    blocked_offpage = _fake_task("beta")
    session = AsyncMock()
    execute_result = MagicMock()
    page_membership = SimpleNamespace(ordinal=0)
    execute_result.all.return_value = [
        (page_membership, page_task, True),
        (SimpleNamespace(ordinal=1), blocked_offpage, False),
    ]
    session.execute.return_value = execute_result

    readiness_map = {
        page_task.task_id: RunReadinessRead(
            runnable=True, admission=RunAdmission.ACCEPTED
        ),
        blocked_offpage.task_id: RunReadinessRead(
            runnable=False,
            admission=RunAdmission.NO_BUNDLE,
            reason="the version has no stored bundle to run",
        ),
    }

    with (
        patch.object(service_mod, "load_owned", AsyncMock()) as mock_load,
        patch.object(
            service_mod, "run_readiness", AsyncMock(return_value=readiness_map)
        ) as mock_ready,
        patch.object(
            service_mod,
            "graded_counts",
            AsyncMock(return_value={("acme", "alpha"): (4, 9)}),
        ) as mock_graded,
    ):
        facts, unrunnable = await service_mod.member_counts(
            session,
            principal,
            benchmark_id,
            [page_task.task_id],
            include_unrunnable=True,
        )

    mock_load.assert_awaited_once_with(session, principal, benchmark_id, edit=False)
    assert list(facts.keys()) == [page_task.task_id]
    assert facts[page_task.task_id] == service_mod.MemberCountRow(
        task=page_task,
        run_count=4,
        graded_trial_count=9,
        can_run=True,
        run_readiness=readiness_map[page_task.task_id],
    )
    assert unrunnable == [blocked_offpage.task_id]
    # Off-page tasks stay out of graded_counts; readiness checks all visible members.
    graded_tasks = list(mock_graded.call_args.args[2])
    assert graded_tasks == [page_task]
    assert list(mock_ready.call_args.args[1]) == [page_task, blocked_offpage]


@pytest.mark.asyncio
async def test_empty_ids_without_unrunnable_scan_skip_member_reads() -> None:
    """No requested ids and no unrunnable scan only verifies benchmark access."""
    benchmark_id, principal, session = uuid4(), _principal(), AsyncMock()

    with (
        patch.object(service_mod, "load_owned", AsyncMock()) as mock_load,
        patch.object(service_mod, "run_readiness", AsyncMock()) as mock_ready,
    ):
        facts, _ = await service_mod.member_counts(
            session, principal, benchmark_id, [], include_unrunnable=False
        )

    mock_load.assert_awaited_once_with(session, principal, benchmark_id, edit=False)
    assert facts == {}
    session.execute.assert_not_awaited()
    mock_ready.assert_not_awaited()


@pytest.mark.asyncio
async def test_member_counts_with_no_task_ids_returns_benchmark_unrunnable_ids() -> (
    None
):
    """An empty page still returns all benchmark-wide unrunnable ids when requested."""
    benchmark_id, principal = uuid4(), _principal()
    runnable = _fake_task("alpha")
    unrunnable = _fake_task("beta")
    session = AsyncMock()
    execute_result = MagicMock()
    execute_result.all.return_value = [
        (SimpleNamespace(ordinal=0), runnable, True),
        (SimpleNamespace(ordinal=1), unrunnable, False),
    ]

    def execute(statement: Any) -> MagicMock:
        """Apply an empty task-id filter to the fake benchmark rows."""
        result = MagicMock()
        result.all.return_value = (
            [] if "ANY" in str(statement.compile()) else execute_result.all.return_value
        )
        return result

    session.execute.side_effect = execute
    readiness = {
        runnable.task_id: RunReadinessRead(
            runnable=True, admission=RunAdmission.ACCEPTED
        ),
        unrunnable.task_id: RunReadinessRead(
            runnable=False,
            admission=RunAdmission.NO_BUNDLE,
            reason="the version has no stored bundle to run",
        ),
    }

    with (
        patch.object(service_mod, "load_owned", AsyncMock()) as mock_load,
        patch.object(
            service_mod, "run_readiness", AsyncMock(return_value=readiness)
        ) as mock_ready,
        patch.object(service_mod, "graded_counts", AsyncMock(return_value={})),
    ):
        facts, unrunnable_ids = await service_mod.member_counts(
            session, principal, benchmark_id, [], include_unrunnable=True
        )

    mock_load.assert_awaited_once_with(session, principal, benchmark_id, edit=False)
    assert facts == {}
    assert unrunnable_ids == [unrunnable.task_id]
    assert list(mock_ready.call_args.args[1]) == [runnable, unrunnable]
    statement = session.execute.call_args.args[0].compile()
    assert "ANY" not in str(statement)


@pytest.mark.asyncio
async def test_member_counts_page_only_filters_sql_and_skips_unrunnable_scan() -> None:
    """include_unrunnable=False filters member_rows_query to requested task_ids and
    returns unrunnable=None; empty or over-500 task_ids fail schema validation."""
    with pytest.raises(ValueError):
        CustomBenchmarkTaskCountsRequest(task_ids=[])
    with pytest.raises(ValueError):
        CustomBenchmarkTaskCountsRequest(task_ids=[uuid4() for _ in range(501)])

    benchmark_id = uuid4()
    principal = _principal()
    page_task = _fake_task("alpha")
    session = AsyncMock()
    execute_result = MagicMock()
    execute_result.all.return_value = [(SimpleNamespace(ordinal=0), page_task, True)]
    session.execute.return_value = execute_result
    readiness_map = {
        page_task.task_id: RunReadinessRead(
            runnable=True, admission=RunAdmission.ACCEPTED
        )
    }

    with (
        patch.object(service_mod, "load_owned", AsyncMock()) as mock_load,
        patch.object(
            service_mod, "run_readiness", AsyncMock(return_value=readiness_map)
        ) as mock_ready,
        patch.object(
            service_mod,
            "graded_counts",
            AsyncMock(return_value={("acme", "alpha"): (2, 3)}),
        ),
    ):
        facts, unrunnable = await service_mod.member_counts(
            session,
            principal,
            benchmark_id,
            [page_task.task_id],
            include_unrunnable=False,
        )

    mock_load.assert_awaited_once_with(session, principal, benchmark_id, edit=False)
    assert unrunnable is None
    assert list(facts.keys()) == [page_task.task_id]
    assert list(mock_ready.call_args.args[1]) == [page_task]
    compiled = session.execute.call_args.args[0].compile()
    assert "ANY" in str(compiled)
    uuid_arrays = [
        v
        for v in compiled.params.values()
        if isinstance(v, list) and v and all(isinstance(x, UUID) for x in v)
    ]
    assert uuid_arrays == [[page_task.task_id]]
    assert uuid4() not in uuid_arrays[0]


@pytest.mark.asyncio
async def test_member_counts_service_refuses_inaccessible_benchmark() -> None:
    """member_counts enforces load_owned(edit=False) and skips member queries
    on refusal."""
    benchmark_id = uuid4()
    principal = _principal()
    session = AsyncMock()

    with (
        patch.object(
            service_mod,
            "load_owned",
            AsyncMock(side_effect=service_mod.CustomBenchmarkNotFound(benchmark_id)),
        ) as mock_load,
        patch.object(service_mod, "run_readiness", AsyncMock()) as mock_ready,
        patch.object(service_mod, "graded_counts", AsyncMock()) as mock_graded,
        pytest.raises(service_mod.CustomBenchmarkNotFound),
    ):
        await service_mod.member_counts(session, principal, benchmark_id, [uuid4()])

    mock_load.assert_awaited_once_with(session, principal, benchmark_id, edit=False)
    session.execute.assert_not_called()
    mock_ready.assert_not_called()
    mock_graded.assert_not_called()


@pytest.mark.asyncio
async def test_list_benchmark_task_counts_route_serializes_facts_and_404s_missing() -> (
    None
):
    """POST /{benchmark_id}/tasks/counts serializes counts, can_run, readiness,
    source_benchmark, fork_origin, and unrunnable_task_ids, and 404s when missing."""
    benchmark_id = uuid4()
    principal = _principal()
    session = AsyncMock()
    task = _fake_task("alpha")
    blocked_id = uuid4()
    readiness = RunReadinessRead(runnable=True, admission=RunAdmission.ACCEPTED)
    origin = ForkOriginRead(version=1, latest_version=2, can_update=True)

    async def _attach_source(_session: object, reads: list[SimpleNamespace]) -> None:
        """Populate source_benchmark without touching the database."""
        for read in reads:
            read.source_benchmark = "Terminal-Bench"

    async def _attach_origin(
        _session: object, _principal: object, reads: list[SimpleNamespace]
    ) -> None:
        """Populate fork_origin without touching the database."""
        for read in reads:
            read.fork_origin = origin

    fake_read = SimpleNamespace(
        task_id=task.task_id,
        source_benchmark=None,
        fork_origin=None,
    )

    with (
        patch.object(
            router_mod,
            "member_counts",
            AsyncMock(
                return_value=(
                    {
                        task.task_id: service_mod.MemberCountRow(
                            task=task,
                            run_count=3,
                            graded_trial_count=7,
                            can_run=False,
                            run_readiness=readiness,
                        )
                    },
                    [blocked_id],
                )
            ),
        ) as mock_counts,
        patch.object(router_mod.TaskRead, "model_validate", return_value=fake_read),
        patch.object(
            router_mod, "attach_source_benchmark", AsyncMock(side_effect=_attach_source)
        ),
        patch.object(
            router_mod, "attach_fork_origin", AsyncMock(side_effect=_attach_origin)
        ),
        patch.object(router_mod, "task_reads", AsyncMock()) as mock_task_reads,
    ):
        response = await router_mod.list_benchmark_task_counts(
            benchmark_id=benchmark_id,
            principal=principal,
            session=session,
            body=CustomBenchmarkTaskCountsRequest(
                task_ids=[task.task_id], include_unrunnable=True
            ),
        )

    # Reuse readiness from member_counts without re-running task_reads.
    mock_task_reads.assert_not_called()
    mock_counts.assert_awaited_once_with(
        session, principal, benchmark_id, [task.task_id], include_unrunnable=True
    )

    assert len(response.items) == 1
    item = response.items[0]
    assert item.task_id == task.task_id
    assert item.run_count == 3
    assert item.graded_trial_count == 7
    assert item.can_run is False
    assert item.run_readiness == readiness
    assert item.source_benchmark == "Terminal-Bench"
    assert item.fork_origin == origin
    assert response.unrunnable_task_ids == [blocked_id]

    # Default include_unrunnable=False forwards cleanly without global scan.
    with (
        patch.object(
            router_mod,
            "member_counts",
            AsyncMock(return_value=({}, None)),
        ) as mock_page_counts,
        patch.object(router_mod, "attach_source_benchmark", AsyncMock()),
        patch.object(router_mod, "attach_fork_origin", AsyncMock()),
    ):
        page_only = await router_mod.list_benchmark_task_counts(
            benchmark_id=benchmark_id,
            principal=principal,
            session=session,
            body=CustomBenchmarkTaskCountsRequest(task_ids=[task.task_id]),
        )
    mock_page_counts.assert_awaited_once_with(
        session, principal, benchmark_id, [task.task_id], include_unrunnable=False
    )
    assert page_only.unrunnable_task_ids is None

    with (
        patch.object(
            router_mod,
            "member_counts",
            AsyncMock(side_effect=service_mod.CustomBenchmarkNotFound(benchmark_id)),
        ),
        pytest.raises(HTTPException) as exc_info,
    ):
        await router_mod.list_benchmark_task_counts(
            benchmark_id=benchmark_id,
            principal=principal,
            session=session,
            body=CustomBenchmarkTaskCountsRequest(task_ids=[task.task_id]),
        )
    assert exc_info.value.status_code == 404
