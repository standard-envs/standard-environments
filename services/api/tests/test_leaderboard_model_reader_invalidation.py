"""Benchmark reader grants invalidate shared model metadata across real commits."""

import httpx
import pytest
import sqlalchemy as sa
from fastapi import FastAPI, Request
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_custom_benchmark_rounds_api import OWNER, STRANGER, _benchmark, _group
from test_leaderboard_model_refresh import _settings

from ge_api.db.tables import LeaderboardModelSettings, User
from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare
from ge_api.deps import get_current_user
from ge_api.routers import leaderboard_model_groups as routes
from ge_api.services import analyze_rebuild
from ge_api.services.identity import DatabasePrincipalRepository
from ge_api.services.sync_reads import SyncResource, readable_resources
from ge_core.ports.identity import Role


@pytest.mark.parametrize("change", ["insert", "update", "delete"])
async def test_noncreator_benchmark_grant_invalidates_shared_model_metadata(
    isolated_engine, change
):
    """Any reader grant changes metadata signals without disturbing another owner."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    async with factory() as seed:
        seed.add_all(
            User(user_id=user, role=Role.CONTRIBUTOR) for user in (OWNER, STRANGER)
        )
        await seed.flush()
        benchmark, tasks = await _benchmark(seed, 1)
        await _group(seed, benchmark, tasks)
        other, other_tasks = await _benchmark(seed, 1)
        await _group(seed, other, other_tasks)
        if change != "insert":
            seed.add(
                CustomBenchmarkShare(
                    benchmark_id=benchmark.benchmark_id,
                    user_id=STRANGER,
                    granted_by=OWNER,
                    can_edit=False,
                )
            )
        settings, _ = await _settings(seed, benchmark, tasks)
        control, _ = await _settings(seed, other, other_tasks)
        await seed.commit()
    await analyze_rebuild.rebuild_all_marked(factory)
    async with factory() as before:
        prepared = await before.get(LeaderboardModelSettings, settings.id)
        untouched = await before.get(LeaderboardModelSettings, control.id)
        assert not prepared.dirty and not untouched.dirty
        previous = prepared.updated_at
        snapshot = (
            untouched.updated_at,
            untouched.aggregate_page,
            untouched.aggregate_fingerprint,
        )
    async with factory() as writer:
        if change == "insert":
            writer.add(
                CustomBenchmarkShare(
                    benchmark_id=benchmark.benchmark_id,
                    user_id=STRANGER,
                    granted_by=OWNER,
                    can_edit=False,
                )
            )
        elif change == "update":
            await writer.execute(
                sa.update(CustomBenchmarkShare)
                .where(
                    CustomBenchmarkShare.benchmark_id == benchmark.benchmark_id,
                    CustomBenchmarkShare.user_id == STRANGER,
                )
                .values(can_edit=True)
            )
        else:
            await writer.execute(
                sa.delete(CustomBenchmarkShare).where(
                    CustomBenchmarkShare.benchmark_id == benchmark.benchmark_id,
                    CustomBenchmarkShare.user_id == STRANGER,
                )
            )
        await writer.commit()
    async with factory() as check:
        prepared = await check.get(LeaderboardModelSettings, settings.id)
        untouched = await check.get(LeaderboardModelSettings, control.id)
        assert prepared.created_by == OWNER
        assert prepared.dirty and prepared.aggregate_page is None
        assert prepared.updated_at > previous
        assert not untouched.dirty
        assert (
            untouched.updated_at,
            untouched.aggregate_page,
            untouched.aggregate_fingerprint,
        ) == snapshot
        principal = await DatabasePrincipalRepository.read_principal(check, STRANGER)
        resource = SyncResource(kind="model_group_settings", id=settings.id)
        assert await readable_resources(check, principal, [resource]) == (
            [] if change == "delete" else [resource]
        )
    app = FastAPI()
    app.include_router(routes.router)
    app.state.sessionmaker = factory
    principals = DatabasePrincipalRepository(factory)

    async def current_user(request: Request):
        """Resolve the authenticated reader against committed account state."""
        return await principals.principal_for(request.headers["X-Dev-User"])

    app.dependency_overrides[get_current_user] = current_user
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get(
            f"/custom-benchmarks/{benchmark.benchmark_id}/leaderboard/model-groups/settings",
            headers={"X-Dev-User": STRANGER},
        )
        assert response.status_code == (404 if change == "delete" else 200), (
            response.text
        )
        if change != "delete":
            assert response.json()["editable"] is (change == "update")
        denied = await client.get(
            f"/custom-benchmarks/{other.benchmark_id}/leaderboard/model-groups/settings",
            headers={"X-Dev-User": STRANGER},
        )
        assert denied.status_code == 404, denied.text
