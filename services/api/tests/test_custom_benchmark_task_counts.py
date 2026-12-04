"""Batched custom benchmark member counts and readiness endpoint (no database, <1s)."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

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
        email=f"{user_id}@example.test",
        role=role,
        display_name=user_id,
    )


def _fake_task(name: str, *, org: str = "acme") -> SimpleNamespace:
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
    execute_result.all.return_value = [
        (SimpleNamespace(ordinal=0), page_task, True),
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
        patch.object(service_mod, "load_owned", AsyncMock()),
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
            session, principal, benchmark_id, [page_task.task_id]
        )

    assert list(facts.keys()) == [page_task.task_id]
    assert facts[page_task.task_id] == (4, 9, True, page_task)
    assert unrunnable == [blocked_offpage.task_id]
    # Off-page tasks stay out of graded_counts; readiness checks all visible members.
    graded_tasks = list(mock_graded.call_args.args[2])
    assert graded_tasks == [page_task]
    assert list(mock_ready.call_args.args[1]) == [page_task, blocked_offpage]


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
    fake_read = SimpleNamespace(
        run_readiness=readiness,
        source_benchmark="Terminal-Bench",
        fork_origin=origin,
    )

    with (
        patch.object(
            router_mod,
            "member_counts",
            AsyncMock(return_value=({task.task_id: (3, 7, False, task)}, [blocked_id])),
        ),
        patch.object(router_mod, "task_reads", AsyncMock(return_value=[fake_read])),
    ):
        response = await router_mod.list_benchmark_task_counts(
            benchmark_id=benchmark_id,
            principal=principal,
            session=session,
            body=CustomBenchmarkTaskCountsRequest(task_ids=[task.task_id]),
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
