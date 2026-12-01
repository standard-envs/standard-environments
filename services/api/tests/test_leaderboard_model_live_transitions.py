"""Committed benchmark lifecycle and run privacy changes reach the next read."""

from datetime import UTC, datetime

import httpx
import pytest
import sqlalchemy as sa
from custom_benchmark_rounds_api_support import (
    OWNER,
    STRANGER,
    _benchmark,
    _group,
    _trial,
)
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_leaderboard_model_reader_scope import _app
from test_leaderboard_model_refresh import _settings

from ge_api.db.tables import CustomBenchmark, LeaderboardModelSettings, RunGroup, User
from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare
from ge_api.services import analyze_rebuild, custom_benchmarks
from ge_api.services.identity import DatabasePrincipalRepository
from ge_api.services.sync_reads import ModelPageSelection, readable_pages
from ge_api.testing import stored_setup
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
    # The tasks and trials commit first, so their queued scores project before the mark.
    await session.commit()
    settings, _ = await _settings(session, benchmark, tasks)
    return benchmark, settings, changing, public_trial, changing_trial


async def _metadata(factory, settings_id):
    """Read committed freshness without retaining another transaction's identity map."""
    async with factory() as session:
        row = await session.get(LeaderboardModelSettings, settings_id)
        assert row is not None
        return row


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
async def test_committed_benchmark_lifecycle_applies_on_the_next_read(
    isolated_engine, change
):
    """Lifecycle fences enforce current REST and Zero policy with no invalidation."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    async with factory() as seed:
        benchmark, settings, _, public, changing = await _seed(seed)
        await seed.commit()
    await analyze_rebuild.rebuild_all_marked(factory)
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
                stored = await stored_setup(check, settings)
                selection = ModelPageSelection(
                    settings_id=settings.id, owner="benchmark"
                )
                assert await readable_pages(check, principal, [selection]) == (
                    [{**selection.key(), "page_id": str(stored.page_id)}]
                    if change == "archive"
                    else []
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


async def test_committed_run_privacy_flip_scopes_the_next_read(isolated_engine):
    """Hiding and revealing a run moves each reader's evidence with no trigger."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    async with factory() as seed:
        benchmark, _, changing, public, private = await _seed(seed)
        await seed.commit()
    await analyze_rebuild.rebuild_all_marked(factory)
    url = f"/custom-benchmarks/{benchmark.benchmark_id}/leaderboard/model-groups"
    transport = httpx.ASGITransport(app=_app(factory), raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        await _page(client, url, STRANGER, [public.trial_id, private.trial_id], 0.5)
        for hidden in (True, False):
            async with factory() as writer:
                await writer.execute(
                    sa.update(RunGroup)
                    .where(RunGroup.group_id == changing.group_id)
                    .values(owner_only=hidden)
                )
                await writer.commit()
            await _page(client, url, OWNER, [public.trial_id, private.trial_id], 0.5)
            await _page(
                client,
                url,
                STRANGER,
                [public.trial_id] if hidden else [public.trial_id, private.trial_id],
                0.2 if hidden else 0.5,
            )
