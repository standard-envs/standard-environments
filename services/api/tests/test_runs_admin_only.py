"""`GET /runs` and `/runs/active` give a non-admin no list without a benchmark."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import HTTPException

from ge_api.routers import runs as runs_router
from ge_api.services.run_list_reads import RunFilters
from ge_core.ports.identity import Principal, Role

SETTINGS: Any = SimpleNamespace(max_page_size=100)
SESSION: Any = object()


def _principal(role: Role) -> Principal:
    """A signed-in account of *role*."""
    return Principal(user_id=f"u-{role.value}", role=role)


@pytest.fixture
def reads(monkeypatch) -> dict[str, AsyncMock]:
    """The two row reads and the custom-benchmark proof, mocked to answer nothing."""
    mocks = {
        "read_runs": AsyncMock(return_value=([], 0)),
        "read_runs_page": AsyncMock(return_value=([], 0, None)),
        "load_owned": AsyncMock(return_value=None),
    }
    for name, mock in mocks.items():
        monkeypatch.setattr(runs_router, name, mock)
    return mocks


async def _list(principal: Principal | None, **scope: Any) -> Any:
    """`GET /runs` with the named filters."""
    return await runs_router.list_runs_route(
        principal, SESSION, SETTINGS, RunFilters(**scope)
    )


async def _active(principal: Principal, **scope: Any) -> Any:
    """`GET /runs/active` with the named query parameters."""
    return await runs_router.list_active_runs(principal, SESSION, SETTINGS, **scope)


ROUTES = pytest.mark.parametrize(
    ("call", "dataset", "benchmark", "task"),
    [
        (_list, "dataset_id", "custom_benchmark_id", "task_id"),
        (_active, "dataset", "custom_benchmark", "task_id"),
    ],
    ids=["list", "active"],
)


@ROUTES
@pytest.mark.parametrize("role", [Role.CONTRIBUTOR, Role.LAB])
async def test_a_non_admin_is_refused_a_read_naming_no_benchmark(
    reads, call, dataset, benchmark, task, role
) -> None:
    """With no dataset or custom benchmark, a non-admin gets 403 and no row read."""
    with pytest.raises(HTTPException) as refused:
        await call(_principal(role))
    assert refused.value.status_code == 403
    reads["read_runs"].assert_not_called()
    reads["read_runs_page"].assert_not_called()


@ROUTES
async def test_a_task_alone_is_no_benchmark(
    reads, call, dataset, benchmark, task
) -> None:
    """A task id names no benchmark, so a non-admin is still refused."""
    with pytest.raises(HTTPException) as refused:
        await call(_principal(Role.CONTRIBUTOR), **{task: uuid4()})
    assert refused.value.status_code == 403


@ROUTES
async def test_a_dataset_scoped_read_stays_open_to_a_non_admin(
    reads, call, dataset, benchmark, task
) -> None:
    """A benchmark's Runs tab reads its dataset's runs for any signed-in account."""
    await call(_principal(Role.CONTRIBUTOR), **{dataset: uuid4()})
    assert reads["read_runs"].await_count + reads["read_runs_page"].await_count == 1


@ROUTES
async def test_a_custom_benchmark_read_stays_open_to_its_reader(
    reads, call, dataset, benchmark, task
) -> None:
    """A custom benchmark's Runs tab reads its runs once its owner proof passes."""
    await call(_principal(Role.CONTRIBUTOR), **{benchmark: uuid4()})
    reads["load_owned"].assert_awaited_once()
    assert reads["read_runs"].await_count + reads["read_runs_page"].await_count == 1


@ROUTES
@pytest.mark.parametrize("role", [Role.ADMIN, Role.DEV])
async def test_an_admin_reads_every_run_with_no_scope(
    reads, call, dataset, benchmark, task, role
) -> None:
    """The owner and a dev the owner trusts read the unscoped list."""
    await call(_principal(role))
    assert reads["read_runs"].await_count + reads["read_runs_page"].await_count == 1


async def test_a_visitor_is_asked_to_sign_in_for_an_unscoped_list(reads) -> None:
    """A visitor reading `GET /runs` with no benchmark gets 401, not 403."""
    with pytest.raises(HTTPException) as refused:
        await _list(None)
    assert refused.value.status_code == 401
    reads["read_runs"].assert_not_called()


async def test_a_visitor_still_reads_a_public_benchmark_runs(reads) -> None:
    """A dataset scope stays open to a visitor, as a benchmark's Runs tab reads it."""
    await _list(None, dataset_id=uuid4())
    reads["read_runs"].assert_awaited_once()
