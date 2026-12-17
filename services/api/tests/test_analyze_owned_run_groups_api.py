"""HTTP tests for the viewer's compact Analyze ownership projection."""

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI

from ge_api.db.tables import CustomBenchmark, RunGroup
from ge_api.deps import get_current_user, get_session
from ge_api.routers import custom_benchmarks
from ge_api.services.benchmark_access import benchmark_access
from ge_core.ports.identity import Principal, Role

VIEWER = Principal(user_id="fixture-viewer", role=Role.CONTRIBUTOR)


def _app(session: SimpleNamespace) -> FastAPI:
    """Mount the real route with mocked auth and database dependencies."""
    app = FastAPI()
    app.include_router(custom_benchmarks.router)
    app.dependency_overrides[get_current_user] = lambda: VIEWER
    app.dependency_overrides[get_session] = lambda: session
    return app


@pytest.mark.asyncio
@pytest.mark.parametrize("readable", [True, False])
async def test_owned_run_groups_projects_only_the_viewer_and_source(
    readable: bool,
) -> None:
    """Refusing benchmark access skips the ownership read entirely."""
    benchmark_id, group_id = uuid4(), uuid4()
    session = SimpleNamespace(
        scalar=AsyncMock(
            return_value=SimpleNamespace(benchmark_id=benchmark_id)
            if readable
            else None
        ),
        scalars=AsyncMock(return_value=[group_id]),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_app(session)), base_url="http://test"
    ) as client:
        answer = await client.get(
            f"/custom-benchmarks/{benchmark_id}/analyze/owned-run-groups"
        )

    session.scalar.assert_awaited_once()
    (access,) = session.scalar.await_args.args
    assert access.whereclause.compare(
        (CustomBenchmark.benchmark_id == benchmark_id)
        & benchmark_access(VIEWER, edit=False)
    )
    if not readable:
        assert answer.status_code == 404
        session.scalars.assert_not_awaited()
        return

    assert answer.status_code == 200
    assert answer.json() == [str(group_id)]
    session.scalars.assert_awaited_once()
    (statement,) = session.scalars.await_args.args
    assert list(statement.selected_columns) == [RunGroup.__table__.c.group_id]
    assert statement.whereclause.compare(
        (RunGroup.custom_benchmark_id == benchmark_id)
        & (RunGroup.submitted_by == VIEWER.user_id)
    )
