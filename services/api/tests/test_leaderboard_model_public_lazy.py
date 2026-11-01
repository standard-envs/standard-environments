"""Public evidence must not automatically prepare every personal model setup."""

import asyncio
import json
from time import perf_counter
from uuid import uuid4

import httpx
import pytest
import sqlalchemy as sa
from leaderboard_model_api_support import model_group_app
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_analyze_board_public import _round
from test_custom_benchmark_rounds_api import ADMIN, OWNER
from test_dataset_reads_api import _run, _score
from test_leaderboard_model_first_save import _blocked_by
from test_leaderboard_model_membership import _dataset
from test_leaderboard_model_reader_scope import _app
from test_leaderboard_model_trial_scope import _save_audience

from ge_api import leaderboard_admission
from ge_api.db.tables import LeaderboardModelSettings, User
from ge_api.leaderboard_model_schemas import LeaderboardModelSettingsWrite
from ge_api.routers import leaderboard_model_groups as routes
from ge_api.services import analyze_rebuild, leaderboard_model_refresh
from ge_api.services import leaderboard_model_groups as groups
from ge_core.ports.identity import Role
from ge_core.ports.runner import RunStatus


async def _rows(factory, ids):
    """Read committed metadata and cache state outside preceding identity maps."""
    async with factory() as session:
        return {
            row.id: row
            for row in await session.scalars(
                sa.select(LeaderboardModelSettings).where(
                    LeaderboardModelSettings.id.in_(ids.values())
                )
            )
        }


async def _warm(client, url, people):
    """Warm every setup through its authorized GET before the measured commit."""
    for user in people:
        response = await client.get(
            url,
            params={"kind": "public" if user == ADMIN else "custom"},
            headers={"X-Dev-User": user},
        )
        assert response.status_code == 200, response.text


@pytest.mark.parametrize("personal_count", [1, 16])
async def test_public_commits_prepare_only_shared_model_pages(
    isolated_engine, monkeypatch, personal_count
):
    """Public changes retain all invalidations with constant automatic preparation."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    creators = [OWNER, *(f"lazy-owner-{index}" for index in range(personal_count - 1))]
    people = [ADMIN, *creators]
    async with factory() as session:
        session.add_all(
            User(user_id=user, role=Role.ADMIN if user == ADMIN else Role.CONTRIBUTOR)
            for user in people
        )
        await session.flush()
        dataset, tasks = await _dataset(session, count=1)
        await _round(session, tasks, rewards=(0.75,))
        await session.commit()
    async with factory() as session:
        ids = {}
        for user in people:
            context = await _save_audience(session, dataset, tasks, user)
            ids[user] = context.row.id
        await session.commit()
    await analyze_rebuild.rebuild_all_marked(factory)
    refreshes, scorings = [], []
    requested: list[analyze_rebuild.Owner] = []
    refresh = leaderboard_model_refresh.refresh_model_group_settings
    score = groups.score_samples

    async def counted_refresh(session, row):
        """Count each real worker preparation by its audience."""
        refreshes.append(row.created_by)
        await refresh(session, row)

    async def counted_score(*args, **kwargs):
        """Count actual model scoring without replacing the computation."""
        scorings.append(True)
        return await score(*args, **kwargs)

    monkeypatch.setattr(
        leaderboard_model_refresh, "refresh_model_group_settings", counted_refresh
    )
    monkeypatch.setattr(groups, "score_samples", counted_score)
    monkeypatch.setattr(analyze_rebuild, "start_rebuilds", requested.extend)
    url = f"/datasets/{dataset}/leaderboard/model-groups"
    samples = []
    transport = httpx.ASGITransport(app=_app(factory), raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        for index, value in enumerate((0.2, 0.4, 0.6)):
            await _warm(client, url, people)
            before = await _rows(factory, ids)
            assert all(
                not row.dirty and row.aggregate_page is not None
                for row in before.values()
            )
            refreshes.clear()
            scorings.clear()
            requested.clear()
            started = perf_counter()
            async with factory() as session:
                job = await _run(
                    session, tasks[0], status=RunStatus.SUCCEEDED, submitted_by=OWNER
                )
                await _score(
                    session,
                    job,
                    tasks[0],
                    seed=uuid4().hex,
                    config_version="1.0.0",
                    value=value,
                )
                committing = perf_counter()
                await session.commit()
            committed = perf_counter()
            marked = await _rows(factory, ids)
            again = await analyze_rebuild.rebuild_owner(factory, "dataset", dataset)
            finished = perf_counter()
            after = await _rows(factory, ids)
            async with factory() as session:
                pending = await leaderboard_model_refresh.marked_model_group_owners(
                    session
                )
            samples.append(
                {
                    "index": index,
                    "write_commit_s": committed - started,
                    "commit_s": committed - committing,
                    "owner_workflow_s": finished - committed,
                    "total_s": finished - started,
                    "dirty_after_commit": sum(row.dirty for row in marked.values()),
                    "metadata_events": sum(
                        marked[key].updated_at > row.updated_at
                        for key, row in before.items()
                    ),
                    "automatic_model_refreshes": len(refreshes),
                    "automatic_personal_refreshes": sum(
                        user != ADMIN for user in refreshes
                    ),
                    "automatic_model_scorings": len(scorings),
                    "personal_still_dirty": sum(
                        after[ids[user]].dirty for user in creators
                    ),
                    "personal_cache_parity": all(
                        (
                            after[ids[user]].aggregate_page,
                            after[ids[user]].aggregate_fingerprint,
                            after[ids[user]].computed_at,
                        )
                        == (
                            before[ids[user]].aggregate_page,
                            before[ids[user]].aggregate_fingerprint,
                            before[ids[user]].computed_at,
                        )
                        for user in creators
                    ),
                    "public_dirty": after[ids[ADMIN]].dirty,
                    "public_score": after[ids[ADMIN]].aggregate_page["items"][0][
                        "mean_score"
                    ],
                    "requested_owners": [(kind, str(key)) for kind, key in requested],
                    "another_owner_pass": again,
                    "pending_model_owners": [(kind, str(key)) for kind, key in pending],
                }
            )
    print(
        "PUBLIC_LAZY_MEASUREMENTS="
        + json.dumps(
            {
                "personal_count": personal_count,
                "public_count": 1,
                "dataset_count": 1,
                "task_count": 1,
                "group_family_pairs_per_setup": 1,
                "cache": "warm authorized GETs, pages/process/PostgreSQL; no flush",
                "setup_and_demand_reads_excluded": True,
                "samples": samples,
            }
        )
    )
    assert all(
        sample["dirty_after_commit"] == personal_count + 1
        and sample["metadata_events"] == personal_count + 1
        and sample["automatic_model_refreshes"] == 1
        and sample["automatic_personal_refreshes"] == 0
        and sample["automatic_model_scorings"] == 1
        and sample["personal_still_dirty"] == personal_count
        and sample["personal_cache_parity"]
        and not sample["public_dirty"]
        and not sample["another_owner_pass"]
        and not sample["pending_model_owners"]
        for sample in samples
    )


async def _request_setup(factory, role=Role.CONTRIBUTOR):
    """Save two personal setups without requesting preparation of either one."""
    people = (ADMIN, OWNER, "lazy-peer")
    async with factory() as session:
        session.add_all(
            User(user_id=user, role=Role.ADMIN if user == ADMIN else role)
            for user in people
        )
        await session.flush()
        dataset, tasks = await _dataset(session, count=1)
        await _round(session, tasks, rewards=(0.75,))
        await session.commit()
    async with factory() as session:
        ids = {}
        for user in people:
            ids[user] = (await _save_audience(session, dataset, tasks, user)).row.id
        await session.commit()
    await analyze_rebuild.rebuild_all_marked(factory)
    return dataset, tasks[0], ids


@pytest.mark.parametrize("role", [Role.CONTRIBUTOR, Role.LAB])
async def test_personal_save_and_paginated_reads_prepare_only_the_admitted_owner(
    isolated_engine, monkeypatch, role
):
    """Save prepares a full reusable page; preview and denied writes persist none."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    dataset, _task, ids = await _request_setup(factory, role)
    url = f"/datasets/{dataset}/leaderboard/model-groups"
    before = await _rows(factory, ids)
    score = groups.score_samples
    calls = []

    async def admitted_score(*args, **kwargs):
        """Require every demand score to hold its real principal and process slots."""
        assert leaderboard_admission.PROCESS_SLOTS._value < 4
        assert leaderboard_admission.PRINCIPAL_SLOTS[OWNER]._value == 0
        calls.append(True)
        return await score(*args, **kwargs)

    monkeypatch.setattr(groups, "score_samples", admitted_score)
    transport = httpx.ASGITransport(
        app=model_group_app(factory), raise_app_exceptions=False
    )
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        settings = (
            await client.get(f"{url}/settings", headers={"X-Dev-User": OWNER})
        ).json()
        body = {
            "version": settings["version"],
            "task_ids": settings["task_ids"],
            "groups": settings["groups"],
        }
        body["groups"].append(
            {**body["groups"][0], "group_id": str(uuid4()), "name": "Second"}
        )
        denied = await client.put(
            f"{url}/settings",
            params={"kind": "public"},
            headers={"X-Dev-User": OWNER},
            json=body,
        )
        assert denied.status_code == 403 and calls == []
        preview = await client.post(
            f"{url}/preview", headers={"X-Dev-User": OWNER}, json=body
        )
        assert preview.status_code == 200 and len(calls) == 1
        assert (await _rows(factory, ids))[ids[OWNER]].dirty
        saved = await client.put(
            f"{url}/settings", headers={"X-Dev-User": OWNER}, json=body
        )
        assert saved.status_code == 200, saved.text
        assert len(calls) == 2
        row = (await _rows(factory, ids))[ids[OWNER]]
        assert not row.dirty and row.computed_at is not None
        assert len(row.aggregate_page["items"]) == 2
        page = await client.get(
            url, params={"limit": 1, "offset": 1}, headers={"X-Dev-User": OWNER}
        )
        assert page.status_code == 200, page.text
        assert page.json()["total"] == 2 and len(page.json()["items"]) == 1
        assert page.json()["items"][0]["mean_score"] == pytest.approx(0.75)
        assert len(calls) == 2
        current = (
            await client.get(f"{url}/settings", headers={"X-Dev-User": OWNER})
        ).json()
        assert current["version"] == saved.json()["version"]
    after = await _rows(factory, ids)
    for user in (ADMIN, "lazy-peer"):
        original, unchanged = before[ids[user]], after[ids[user]]
        assert (
            unchanged.dirty,
            unchanged.updated_at,
            unchanged.computed_at,
            unchanged.aggregate_page,
        ) == (
            original.dirty,
            original.updated_at,
            original.computed_at,
            original.aggregate_page,
        )


@pytest.mark.parametrize("operation", ["read", "save"])
async def test_failed_personal_request_rolls_back_then_retries_on_demand(
    isolated_engine, monkeypatch, operation
):
    """A failed admitted computation leaves definitions and dirty metadata retryable."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    dataset, _task, ids = await _request_setup(factory)
    url = f"/datasets/{dataset}/leaderboard/model-groups"
    before = await _rows(factory, ids)
    original = groups.score_samples

    async def failure(*args, **kwargs):
        """Fail after entering real admission and before storing a prepared page."""
        assert leaderboard_admission.PRINCIPAL_SLOTS[OWNER]._value == 0
        raise RuntimeError("personal source unavailable")

    transport = httpx.ASGITransport(
        app=model_group_app(factory), raise_app_exceptions=False
    )
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        settings = (
            await client.get(f"{url}/settings", headers={"X-Dev-User": OWNER})
        ).json()
        body = {
            "version": settings["version"],
            "task_ids": settings["task_ids"],
            "groups": settings["groups"],
        }
        body["groups"][0]["name"] = "Retried save"
        monkeypatch.setattr(groups, "score_samples", failure)

        async def request():
            """Repeat the same authorized request after its transaction rolls back."""
            if operation == "save":
                return await client.put(
                    f"{url}/settings", headers={"X-Dev-User": OWNER}, json=body
                )
            return await client.get(url, headers={"X-Dev-User": OWNER})

        failed = await request()
        assert failed.status_code == 500
        rows = await _rows(factory, ids)
        assert rows[ids[OWNER]].dirty and rows[ids[OWNER]].aggregate_page is None
        assert rows[ids[OWNER]].updated_at == before[ids[OWNER]].updated_at
        current = (
            await client.get(f"{url}/settings", headers={"X-Dev-User": OWNER})
        ).json()
        assert current["version"] == settings["version"]
        assert current["groups"][0]["name"] != "Retried save"
        monkeypatch.setattr(groups, "score_samples", original)
        retried = await request()
        assert retried.status_code == 200, retried.text
    row = (await _rows(factory, ids))[ids[OWNER]]
    assert not row.dirty and row.computed_at is not None
    assert row.aggregate_page["items"][0]["mean_score"] == pytest.approx(0.75)
    assert (await _rows(factory, ids))[ids["lazy-peer"]].dirty


async def test_personal_request_reloads_definition_after_waiting_for_its_row(
    isolated_engine, monkeypatch
):
    """A blocked request prepares the committed definition, not its old identity map."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    dataset, _task, ids = await _request_setup(factory)
    url = f"/datasets/{dataset}/leaderboard/model-groups"
    observed = asyncio.Event()
    pids = {}
    original = routes.model_group_context

    async def observed_context(session, owner):
        """Capture the request after its old definition entered the identity map."""
        context = await original(session, owner)
        pids["request"] = await session.scalar(sa.select(sa.func.pg_backend_pid()))
        observed.set()
        return context

    monkeypatch.setattr(routes, "model_group_context", observed_context)
    transport = httpx.ASGITransport(
        app=model_group_app(factory), raise_app_exceptions=False
    )
    async with factory() as writer:
        await writer.scalar(
            sa.select(LeaderboardModelSettings)
            .where(LeaderboardModelSettings.id == ids[OWNER])
            .with_for_update()
        )
        holder = await writer.scalar(sa.select(sa.func.pg_backend_pid()))
        owner = groups.ModelGroupOwner(
            dataset, groups.Principal(user_id=OWNER, role=Role.CONTRIBUTOR)
        )
        context = await groups.model_group_context(writer, owner)
        metadata = await groups.read_model_settings(writer, context)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test"
        ) as client:
            pending = asyncio.create_task(
                client.get(url, headers={"X-Dev-User": OWNER})
            )
            await asyncio.wait_for(observed.wait(), timeout=10)
            await _blocked_by(isolated_engine, pids["request"], holder)
            await groups.write_model_settings(
                writer,
                context,
                LeaderboardModelSettingsWrite(
                    version=metadata.version,
                    task_ids=metadata.task_ids,
                    groups=[
                        metadata.groups[0].model_copy(
                            update={"name": "Committed latest"}
                        )
                    ],
                ),
            )
            await writer.commit()
            response = await asyncio.wait_for(pending, timeout=10)
            assert response.status_code == 200, response.text
            assert response.json()["items"][0]["model_group_name"] == "Committed latest"
    row = (await _rows(factory, ids))[ids[OWNER]]
    assert (
        not row.dirty
        and row.aggregate_page["items"][0]["model_group_name"] == "Committed latest"
    )


async def test_public_invalidation_waiting_on_personal_preparation_retains_its_mark(
    isolated_engine, monkeypatch
):
    """A newer public commit remains dirty after the admitted old snapshot finishes."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    dataset, task, ids = await _request_setup(factory)
    url = f"/datasets/{dataset}/leaderboard/model-groups"
    entered, release = asyncio.Event(), asyncio.Event()
    original = groups.score_samples
    pids = {}

    async def paused_score(session, *args, **kwargs):
        """Hold the first real score while a separate source commit reaches its mark."""
        if not entered.is_set():
            pids["request"] = await session.scalar(sa.select(sa.func.pg_backend_pid()))
            entered.set()
            await release.wait()
        return await original(session, *args, **kwargs)

    monkeypatch.setattr(groups, "score_samples", paused_score)
    transport = httpx.ASGITransport(
        app=model_group_app(factory), raise_app_exceptions=False
    )
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        pending = asyncio.create_task(client.get(url, headers={"X-Dev-User": OWNER}))
        await asyncio.wait_for(entered.wait(), timeout=10)
        try:
            async with factory() as writer:
                job = await _run(
                    writer, task, status=RunStatus.SUCCEEDED, submitted_by=OWNER
                )
                await _score(
                    writer,
                    job,
                    task,
                    seed=uuid4().hex,
                    config_version="1.0.0",
                    value=0.25,
                )
                writer_pid = await writer.scalar(sa.select(sa.func.pg_backend_pid()))
                committing = asyncio.create_task(writer.commit())
                await _blocked_by(isolated_engine, writer_pid, pids["request"])
                release.set()
                response = await asyncio.wait_for(pending, timeout=10)
                assert response.status_code == 200, response.text
                assert response.json()["items"][0]["mean_score"] == pytest.approx(0.75)
                await asyncio.wait_for(committing, timeout=10)
        finally:
            release.set()
            if not pending.done():
                await asyncio.wait_for(pending, timeout=10)
        assert (await _rows(factory, ids))[ids[OWNER]].dirty
        updated = await client.get(url, headers={"X-Dev-User": OWNER})
        assert updated.status_code == 200, updated.text
        assert updated.json()["items"][0]["mean_score"] == pytest.approx(0.5)
    assert not (await _rows(factory, ids))[ids[OWNER]].dirty
