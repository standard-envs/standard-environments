"""Committed benchmark lifecycle and run privacy changes invalidate warm model pages."""

from datetime import UTC, datetime

import httpx
import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_custom_benchmark_rounds_api import OWNER, STRANGER, _benchmark, _group, _trial
from test_leaderboard_model_reader_scope import _app
from test_leaderboard_model_refresh import _settings

from ge_api.db.tables import CustomBenchmark, LeaderboardModelSettings, RunGroup, User
from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare
from ge_api.services import analyze_rebuild, custom_benchmarks
from ge_api.services.identity import DatabasePrincipalRepository
from ge_api.services.sync_reads import SyncResource, readable_resources
from ge_core.ports.identity import Role


async def _seed(session):
    """Prepare one shared benchmark with two distinct scored executions."""
    session.add_all(
        User(user_id=user, role=Role.CONTRIBUTOR) for user in (OWNER, STRANGER)
    )
    await session.flush()
    benchmark, tasks = await _benchmark(session, 1)
    session.add(
        CustomBenchmarkShare(
            benchmark_id=benchmark.benchmark_id,
            user_id=STRANGER,
            granted_by=OWNER,
            can_edit=True,
        )
    )
    public = await _group(session, benchmark, tasks)
    _, public_trial = await _trial(session, public, tasks[0], reward=0.2)
    changing = await _group(session, benchmark, tasks)
    _, changing_trial = await _trial(session, changing, tasks[0], reward=0.8)
    settings, _ = await _settings(session, benchmark, tasks)
    return benchmark, settings, changing, public_trial, changing_trial


async def _metadata(factory, settings_id):
    """Read committed freshness without retaining another transaction's identity map."""
    async with factory() as session:
        row = await session.get(LeaderboardModelSettings, settings_id)
        assert row is not None
        return row


async def _rebuild(factory, requested, benchmark_id):
    """Execute the owner requested by the actual successful commit bridge."""
    assert requested == [("benchmark", benchmark_id)]
    assert not await analyze_rebuild.rebuild_owner(factory, *requested[0])
    assert await analyze_rebuild.rebuild_all_marked(factory) == 0


async def _page(client, url, user, expected_trials, score):
    """Check exact evidence, pooling and deduplication for an authenticated reader."""
    response = await client.get(url, headers={"X-Dev-User": user})
    assert response.status_code == 200, response.text
    row = response.json()["items"][0]
    ids = [item["trial_id"] for item in row["evidence"]]
    assert set(ids) == {str(trial) for trial in expected_trials}
    assert len(ids) == len(expected_trials)
    assert row["completed_rounds"] == len(expected_trials)
    assert row["mean_score"] == pytest.approx(score)


@pytest.mark.parametrize("change", ["archive", "deletion"])
async def test_committed_benchmark_lifecycle_invalidates_warm_model_metadata(
    isolated_engine, monkeypatch, change
):
    """Lifecycle fences signal mounted editors and enforce current REST/Zero policy."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    async with factory() as seed:
        benchmark, settings, _, public, changing = await _seed(seed)
        await seed.commit()
    await analyze_rebuild.rebuild_all_marked(factory)
    before = await _metadata(factory, settings.id)
    assert not before.dirty and before.aggregate_page is not None
    requested: list[analyze_rebuild.Owner] = []
    monkeypatch.setattr(analyze_rebuild, "start_rebuilds", requested.extend)
    url = f"/custom-benchmarks/{benchmark.benchmark_id}/leaderboard/model-groups"
    transport = httpx.ASGITransport(app=_app(factory), raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        warm = await client.get(f"{url}/settings", headers={"X-Dev-User": STRANGER})
        assert warm.status_code == 200, warm.text
        assert warm.json()["editable"] and not warm.json()["archived"]
        await _page(client, url, STRANGER, [public.trial_id, changing.trial_id], 0.5)
        async with factory() as writer:
            owner = await DatabasePrincipalRepository.read_principal(writer, OWNER)
            assert owner is not None
            if change == "archive":
                await custom_benchmarks.archive_custom_benchmark(
                    writer, owner, benchmark.benchmark_id
                )
            else:
                admitted = await custom_benchmarks.load_owned(
                    writer, owner, benchmark.benchmark_id, edit=True, for_update=True
                )
                custom_benchmarks.require_live(admitted)
                admitted.deletion_started_at = datetime.now(UTC)
            await writer.commit()
        invalidated = await _metadata(factory, settings.id)
        assert invalidated.dirty and invalidated.aggregate_page is None
        assert invalidated.updated_at > before.updated_at
        await _rebuild(factory, requested, benchmark.benchmark_id)
        rebuilt = await _metadata(factory, settings.id)
        assert not rebuilt.dirty and rebuilt.aggregate_page is not None
        assert rebuilt.computed_at > before.computed_at
        for user in (OWNER, STRANGER):
            current = await client.get(f"{url}/settings", headers={"X-Dev-User": user})
            assert current.status_code == 200, current.text
            data = current.json()
            assert data["archived"] is (change == "archive")
            assert data["editable"]
            body = {key: data[key] for key in ("version", "task_ids", "groups")}
            save = await client.put(
                f"{url}/settings", headers={"X-Dev-User": user}, json=body
            )
            assert save.status_code == 409, save.text
            assert ("archived" if change == "archive" else "deletion has started") in (
                save.json()["detail"]
            )
            await _page(client, url, user, [public.trial_id, changing.trial_id], 0.5)
            async with factory() as check:
                principal = await DatabasePrincipalRepository.read_principal(
                    check, user
                )
                assert principal is not None
                resource = SyncResource(kind="model_group_settings", id=settings.id)
                assert await readable_resources(check, principal, [resource]) == (
                    [resource] if change == "archive" else []
                )
        if change == "deletion":
            async with factory() as writer:
                await writer.execute(
                    sa.delete(RunGroup).where(
                        RunGroup.custom_benchmark_id == benchmark.benchmark_id
                    )
                )
                await writer.execute(
                    sa.delete(CustomBenchmark).where(
                        CustomBenchmark.benchmark_id == benchmark.benchmark_id
                    )
                )
                await writer.commit()
            async with factory() as check:
                assert await check.get(LeaderboardModelSettings, settings.id) is None
            for user in (OWNER, STRANGER):
                for suffix in ("", "/settings"):
                    deleted = await client.get(
                        url + suffix, headers={"X-Dev-User": user}
                    )
                    assert deleted.status_code == 404, deleted.text


async def test_committed_run_privacy_flip_clears_and_rebuilds_shared_model_evidence(
    isolated_engine, monkeypatch
):
    """Hiding and revealing a warmed run scopes readers and preserves owner evidence."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    async with factory() as seed:
        benchmark, settings, changing, public, private = await _seed(seed)
        await seed.commit()
    await analyze_rebuild.rebuild_all_marked(factory)
    requested: list[analyze_rebuild.Owner] = []
    monkeypatch.setattr(analyze_rebuild, "start_rebuilds", requested.extend)
    url = f"/custom-benchmarks/{benchmark.benchmark_id}/leaderboard/model-groups"
    transport = httpx.ASGITransport(app=_app(factory), raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        await _page(client, url, STRANGER, [public.trial_id, private.trial_id], 0.5)
        for hidden in (True, False):
            before = await _metadata(factory, settings.id)
            assert not before.dirty and before.aggregate_page is not None
            requested.clear()
            async with factory() as writer:
                owner = await DatabasePrincipalRepository.read_principal(writer, OWNER)
                assert owner is not None
                await custom_benchmarks.load_owned(
                    writer, owner, benchmark.benchmark_id, edit=True, for_update=True
                )
                await writer.execute(
                    sa.update(RunGroup)
                    .where(RunGroup.group_id == changing.group_id)
                    .values(owner_only=hidden)
                )
                await writer.commit()
            invalidated = await _metadata(factory, settings.id)
            assert invalidated.dirty and invalidated.aggregate_page is None
            assert invalidated.updated_at > before.updated_at
            await _rebuild(factory, requested, benchmark.benchmark_id)
            rebuilt = await _metadata(factory, settings.id)
            assert not rebuilt.dirty and rebuilt.aggregate_page is not None
            assert rebuilt.computed_at > before.computed_at
            assert rebuilt.aggregate_page["items"][0]["mean_score"] == pytest.approx(
                0.5
            )
            await _page(client, url, OWNER, [public.trial_id, private.trial_id], 0.5)
            await _page(
                client,
                url,
                STRANGER,
                [public.trial_id] if hidden else [public.trial_id, private.trial_id],
                0.2 if hidden else 0.5,
            )
