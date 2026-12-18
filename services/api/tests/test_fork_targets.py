"""A one-step fork can join a private benchmark or stand alone."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest
from custom_benchmarks_unit_support import (
    CAPABILITY,
    DOMAINS,
    OWNER,
    Result,
    benchmark,
    task,
)
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import CustomBenchmark, Task
from ge_api.routers.forks import create_forks
from ge_api.schemas import ForkRequest
from ge_api.services import forks
from ge_api.services.custom_benchmarks import BenchmarkFields
from ge_core.models.review import ReviewState
from ge_core.ports.identity import Principal, Role


def _session(parents: list[Task], *targets: CustomBenchmark) -> MagicMock:
    """Return sources, vacant names, locked parents and runnable IDs, with successive
    reads of the target before and after its lock."""
    session = MagicMock(spec=AsyncSession)
    session.scalars.side_effect = [
        parents,
        *([] for _ in parents),
        parents,
        [parent.task_id for parent in parents],
        [],  # A new benchmark starts with no owned versions.
    ]
    session.scalar.side_effect = targets
    locks = [(targets[0].benchmark_id, True)] if targets else []
    session.execute.side_effect = [Result(), Result(locks), Result()]
    return session


@pytest.mark.parametrize("role", [Role.ADMIN, Role.DEV, Role.CONTRIBUTOR])
@pytest.mark.parametrize("published_during_request", [False, True])
async def test_published_target_refuses_before_copying(
    monkeypatch: pytest.MonkeyPatch, role: Role, published_during_request: bool
) -> None:
    """Publication at the locked read rules out the entire request for every writer."""
    owner = Principal(user_id=OWNER.user_id, role=role)
    public = benchmark(visibility="public", published_by="admin-1")
    initial = (
        benchmark(benchmark_id=public.benchmark_id)
        if published_during_request
        else public
    )
    parents = [task("ledger", state=ReviewState.ACCEPTED)]
    if published_during_request:
        parents.append(task("summary", state=ReviewState.ACCEPTED))
    session = _session(parents, initial, public)
    copy = AsyncMock(
        side_effect=AssertionError("started copying into a published benchmark")
    )
    append = AsyncMock()
    monkeypatch.setattr(forks, "fork_task", copy)
    monkeypatch.setattr(forks, "append_forks", append)
    request = ForkRequest(
        task_ids=[parent.task_id for parent in parents],
        benchmark_id=public.benchmark_id,
    )

    with pytest.raises(HTTPException) as exc:
        await create_forks(request, owner, session, Mock())

    assert exc.value.status_code == 409
    assert "published" in exc.value.detail
    copy.assert_not_awaited()
    append.assert_not_awaited()
    session.commit.assert_not_awaited()


@pytest.mark.parametrize("target", ["existing", "new", "none"])
async def test_forks_keep_request_order_with_or_without_a_private_target(
    monkeypatch: pytest.MonkeyPatch, target: str
) -> None:
    """Copy in name order, then return and append in request order where requested."""
    parents = [task("summary"), task("ledger")]
    held = benchmark()
    session = _session(parents, *([held, held] if target == "existing" else []))
    fields = BenchmarkFields("Books", "", (DOMAINS[0],), (CAPABILITY,), (), ())
    copies = [
        task(parent.name + "-fork", org=OWNER.user_id, forked_from_digest=parent.digest)
        for parent in parents
    ]
    copy = AsyncMock(
        side_effect=[SimpleNamespace(task=row) for row in reversed(copies)]
    )
    append = AsyncMock()
    monkeypatch.setattr(forks, "fork_task", copy)
    monkeypatch.setattr(forks, "append_forks", append)

    batch = await forks.fork_for_user(
        session,
        Mock(),
        OWNER,
        [parent.task_id for parent in parents],
        benchmark_id=held.benchmark_id if target == "existing" else None,
        new_benchmark=fields if target == "new" else None,
    )

    assert batch.forks == copies
    if target == "none":
        assert batch.benchmark is None
        append.assert_not_awaited()
    else:
        assert batch.benchmark is not None
        assert batch.benchmark.visibility == "private"
        assert batch.benchmark.name == ("Books" if target == "new" else held.name)
        append.assert_awaited_once_with(session, batch.benchmark, copies)
