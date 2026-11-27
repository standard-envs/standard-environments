"""Task withdrawals and follow replays racing benchmark closes reopen carried tiles."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from uuid import UUID, uuid4

import run_groups_api_support as run_support
import sqlalchemy as sa
import test_campaigns_convert_api as convert_api
import test_private_round_completion_api as private_api
import test_round_completion_api as round_api
from test_campaign_carried_follow import _drop_member, _members
from test_campaign_follow_asks import _committed
from test_campaigns_api import ADMIN
from test_private_round_completion_api import _newer_version
from test_transaction_lock_order import _waits_on_a_lock

from ge_api.db.tables import (
    Campaign,
    CampaignFollowAsk,
    CampaignTask,
    CustomBenchmark,
    CustomBenchmarkTask,
    Task,
)
from ge_api.services import (
    benchmark_publishing,
    campaign_cells,
    campaign_follow_asks,
)
from ge_api.services.custom_benchmarks import repoint_members
from ge_api.testing import as_user
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Principal, Role

_ACTOR: ContextVar[str | None] = ContextVar("withdrawal_actor", default=None)


async def _scene(client, api_app, isolated_engine, monkeypatch, fake_catalogs):
    """A real Community conversion owned by the task's admin author."""
    factory = await _committed(api_app, isolated_engine, monkeypatch)
    for module in (run_support, private_api, round_api, convert_api):
        monkeypatch.setattr(module, "USER", ADMIN)
    own_api_key = convert_api._own_api_key

    async def committed_key(client, session, user):
        """Commit the model listing before the converter's separate request."""
        credential_id = await own_api_key(client, session, user)
        await session.commit()
        return credential_id

    monkeypatch.setattr(convert_api, "_own_api_key", committed_key)
    async with factory() as seed:
        campaign_id, old_id, _ = await convert_api._convert_private_member(
            client, seed, fake_catalogs
        )
        campaign_id = UUID(str(campaign_id))
        benchmark_id, members = await _members(seed, campaign_id)
        task = await seed.get_one(Task, old_id)
        benchmark = await seed.get_one(CustomBenchmark, benchmark_id)
        assert task.contributor_id == benchmark.owner_id == ADMIN
        campaign = await seed.get_one(Campaign, campaign_id)
        before = campaign.finished_count
        await seed.commit()
    return factory, campaign_id, benchmark_id, members, old_id, before


async def _publish_holder(client, factory, task_id: UUID) -> UUID:
    """Create and publish a second benchmark through the owner's real API."""
    async with factory() as seed:
        task = await seed.get_one(Task, task_id)
        assert task.contributor_id == ADMIN
        digest = task.digest
    created = await client.post(
        "/custom-benchmarks",
        json={
            "name": f"other-withdrawal-{uuid4().hex}",
            "domain_keys": ["software_computing"],
            "capability_keys": ["coding_software_maintenance"],
            "tasks": [{"task_id": str(task_id), "digest": digest}],
        },
        headers=as_user(ADMIN),
    )
    assert created.status_code == 201, created.text
    holder = UUID(created.json()["benchmark_id"])
    published = await client.post(
        f"/custom-benchmarks/{holder}/publish", headers=as_user(ADMIN)
    )
    assert published.status_code == 200, published.text
    return holder


async def _wait_for_lock(factory, pending: asyncio.Task) -> bool:
    """Return whether *pending* blocked on a PostgreSQL lock before finishing."""
    async with factory() as observer:
        try:
            await _waits_on_a_lock(observer, pending)
        except AssertionError:
            return False
    return not pending.done()


async def _race_paused_close(
    client,
    factory,
    monkeypatch,
    holder: UUID,
    run_writer: Callable[[], Awaitable[None]],
) -> bool:
    """Pause the holder's unpublish before commit, run *run_writer*, then release."""
    close_paused, release_close = asyncio.Event(), asyncio.Event()
    real_publication_changed = benchmark_publishing.publication_changed

    async def pause_close(session):
        """Hold the close after follow_closed has checked carries and before commit."""
        if _ACTOR.get() == "close" and not close_paused.is_set():
            close_paused.set()
            await release_close.wait()
        await real_publication_changed(session)

    monkeypatch.setattr(benchmark_publishing, "publication_changed", pause_close)

    async def close():
        """Unpublish the holder through the admin route."""
        token = _ACTOR.set("close")
        try:
            response = await client.post(
                f"/custom-benchmarks/{holder}/unpublish", headers=as_user(ADMIN)
            )
            assert response.status_code == 200, response.text
        finally:
            _ACTOR.reset(token)

    async def writer():
        """Run the concurrent withdrawal under its own task-local actor label."""
        token = _ACTOR.set("writer")
        try:
            await run_writer()
        finally:
            _ACTOR.reset(token)

    close_task = asyncio.create_task(close())
    writer_task: asyncio.Task | None = None
    waited = False
    try:
        await asyncio.wait_for(close_paused.wait(), 20)
        writer_task = asyncio.create_task(writer())
        waited = await asyncio.wait_for(_wait_for_lock(factory, writer_task), 20)
        release_close.set()
        await asyncio.wait_for(close_task, 20)
        await asyncio.wait_for(writer_task, 20)
    finally:
        release_close.set()
        tasks = [task for task in (close_task, writer_task) if task is not None]
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    assert close_paused.is_set()
    return waited


async def _assert_reopened(factory, campaign_id: UUID, task_id: UUID, before: int):
    """Read the committed tile and tally without a worker or recovery pass."""
    async with factory() as check:
        tile = await check.get_one(CampaignTask, (campaign_id, task_id))
        assert (tile.state, tile.trial_id) == ("open", None)
        campaign = await check.get_one(Campaign, campaign_id)
        assert campaign.finished_count == before - 1


async def test_visibility_and_last_publication_close_reopen_the_carried_tile(
    client, api_app, isolated_engine, monkeypatch, fake_catalogs
):
    """A live hide waits on the close's owner lock, then reopens the carried tile."""
    factory, campaign_id, source, members, old_id, before = await _scene(
        client, api_app, isolated_engine, monkeypatch, fake_catalogs
    )
    holder = await _publish_holder(client, factory, old_id)
    async with factory() as seed:
        old = await seed.get_one(Task, old_id)
        old.visibility = TaskVisibility.BENCHMARK
        await seed.commit()
    await _drop_member(client, source, members, old_id)
    async with factory() as check:
        assert (
            await check.get_one(Task, old_id)
        ).visibility == TaskVisibility.BENCHMARK
        assert (await check.get_one(CustomBenchmark, holder)).visibility == "public"
        assert not await check.scalar(
            sa.select(
                sa.exists().where(
                    CustomBenchmarkTask.benchmark_id == source,
                    CustomBenchmarkTask.task_id == old_id,
                )
            )
        )
        tile = await check.get_one(CampaignTask, (campaign_id, old_id))
        assert tile.state == "finished" and tile.trial_id is not None

    async def hide():
        """Hide the task version through its real route."""
        response = await client.patch(
            f"/tasks/{old_id}/visibility",
            json={"visibility": "private"},
            headers=as_user(ADMIN),
        )
        assert response.status_code == 200, response.text

    waited = await _race_paused_close(client, factory, monkeypatch, holder, hide)
    async with factory() as check:
        assert (await check.get_one(Task, old_id)).visibility == TaskVisibility.PRIVATE
        assert (await check.get_one(CustomBenchmark, holder)).visibility == "private"
    await _assert_reopened(factory, campaign_id, old_id, before)
    assert waited, "visibility hide did not wait on the holder close's owner lock"


async def test_version_delete_and_last_publication_close_reopen_the_carried_tile(
    client, api_app, isolated_engine, monkeypatch, fake_catalogs
):
    """A version delete waits on the close's owner lock, then reopens the carry."""
    factory, campaign_id, source, _, old_id, before = await _scene(
        client, api_app, isolated_engine, monkeypatch, fake_catalogs
    )
    async with factory() as seed:
        old = await seed.get_one(Task, old_id)
        newer = _newer_version(old)
        newer.digest = "sha256:" + uuid4().hex * 2
        newer.archive_digest = "sha256:" + uuid4().hex * 2
        seed.add(newer)
        await seed.commit()
        newer_id = newer.task_id
    private = await client.patch(
        f"/tasks/{newer_id}/visibility",
        json={"visibility": "private"},
        headers=as_user(ADMIN),
    )
    assert private.status_code == 200, private.text
    async with factory() as seed:
        old = await seed.get_one(Task, old_id)
        newer = await seed.get_one(Task, newer_id)
        await repoint_members(
            seed, Principal(user_id=ADMIN, role=Role.ADMIN), old, newer
        )
        await seed.commit()
        assert (
            await seed.scalar(
                sa.select(CampaignTask.trial_id).where(
                    CampaignTask.campaign_id == campaign_id,
                    CampaignTask.task_id == old_id,
                    CampaignTask.state == "finished",
                )
            )
            is not None
        )
    holder = await _publish_holder(client, factory, old_id)
    async with factory() as check:
        assert (await check.get_one(Task, old_id)).visibility == TaskVisibility.PRIVATE
        assert (
            await check.get_one(Task, newer_id)
        ).visibility == TaskVisibility.PRIVATE
        assert await check.scalar(
            sa.select(
                sa.exists().where(
                    CustomBenchmarkTask.benchmark_id == source,
                    CustomBenchmarkTask.task_id == newer_id,
                )
            )
        )
        assert await check.scalar(
            sa.select(
                sa.exists().where(
                    CustomBenchmarkTask.benchmark_id == holder,
                    CustomBenchmarkTask.task_id == old_id,
                )
            )
        )
        assert (await check.get_one(CustomBenchmark, source)).visibility == "public"
        assert (await check.get_one(CustomBenchmark, holder)).visibility == "public"

    async def delete_newer():
        """Delete the newer version through its real route."""
        response = await client.post(
            f"/tasks/{newer_id}/delete", json={}, headers=as_user(ADMIN)
        )
        assert response.status_code == 200, response.text

    waited = await _race_paused_close(
        client, factory, monkeypatch, holder, delete_newer
    )
    async with factory() as check:
        assert await check.get(Task, newer_id) is None
        assert (await check.get_one(CustomBenchmark, holder)).visibility == "private"
    await _assert_reopened(factory, campaign_id, old_id, before)
    assert waited, "version delete did not wait on the holder close's owner lock"


async def test_failed_task_follow_replay_and_last_close_reopen_the_carry(
    client, api_app, isolated_engine, monkeypatch, fake_catalogs
):
    """A replayed family ask locks affected campaigns against a concurrent close."""
    factory, campaign_id, source, members, old_id, before = await _scene(
        client, api_app, isolated_engine, monkeypatch, fake_catalogs
    )
    holder1 = await _publish_holder(client, factory, old_id)
    holder2 = await _publish_holder(client, factory, old_id)
    await _drop_member(client, source, members, old_id)
    async with factory() as check:
        old = await check.get_one(Task, old_id)
        family = (old.org, old.name)
        assert old.visibility == TaskVisibility.PRIVATE
        assert (await check.get_one(CustomBenchmark, holder1)).visibility == "public"
        assert (await check.get_one(CustomBenchmark, holder2)).visibility == "public"
        tile = await check.get_one(CampaignTask, (campaign_id, old_id))
        assert tile.state == "finished" and tile.trial_id is not None

    close_paused, release_close, replay_lock = (asyncio.Event() for _ in range(3))
    real_publication_changed = benchmark_publishing.publication_changed
    original_follow = campaign_cells.follow_jobs

    async def pause_close(session):
        """Hold holder2's unpublish after its carry check and before commit."""
        if _ACTOR.get() == "close" and not close_paused.is_set():
            close_paused.set()
            await release_close.wait()
        await real_publication_changed(session)

    monkeypatch.setattr(benchmark_publishing, "publication_changed", pause_close)

    def sent(_connection, _cursor, statement, *_args):
        """Observe the replay's actual campaign FOR UPDATE request."""
        if (
            _ACTOR.get() == "replay"
            and "FROM campaigns" in statement
            and "FOR UPDATE" in statement
        ):
            replay_lock.set()

    sa.event.listen(isolated_engine.sync_engine, "before_cursor_execute", sent)

    async def close_holder2():
        """Unpublish holder2 while holder1 is still public."""
        token = _ACTOR.set("close")
        try:
            response = await client.post(
                f"/custom-benchmarks/{holder2}/unpublish", headers=as_user(ADMIN)
            )
            assert response.status_code == 200, response.text
        finally:
            _ACTOR.reset(token)

    async def fail_follow(*_args, **_kwargs):
        """Force holder1's close to commit its durable family follow ask."""
        raise RuntimeError("follow interrupted")

    async def replay(ask_id: int):
        """Finish the stored ask in its own worker transaction."""
        token = _ACTOR.set("replay")
        try:
            async with factory() as session, session.begin():
                await campaign_follow_asks.finish_ask(session, ask_id)
        finally:
            _ACTOR.reset(token)

    close_task = asyncio.create_task(close_holder2())
    replay_task: asyncio.Task | None = None
    ask_id: int | None = None
    waited = False
    try:
        await asyncio.wait_for(close_paused.wait(), 20)
        with monkeypatch.context() as failing:
            failing.setattr(campaign_cells, "follow_jobs", fail_follow)
            response = await client.post(
                f"/custom-benchmarks/{holder1}/unpublish", headers=as_user(ADMIN)
            )
            assert response.status_code == 200, response.text
        async with factory() as seed:
            asks = list(await seed.scalars(sa.select(CampaignFollowAsk)))
            [ask] = [
                item
                for item in asks
                if family in set(zip(item.family_orgs, item.family_names, strict=True))
            ]
            ask_id = ask.ask_id
        replay_task = asyncio.create_task(replay(ask_id))
        waited = await asyncio.wait_for(_wait_for_lock(factory, replay_task), 20)
        release_close.set()
        await asyncio.wait_for(close_task, 20)
        await asyncio.wait_for(replay_task, 20)
    finally:
        sa.event.remove(isolated_engine.sync_engine, "before_cursor_execute", sent)
        release_close.set()
        tasks = [task for task in (close_task, replay_task) if task is not None]
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    assert close_paused.is_set()
    assert campaign_cells.follow_jobs is original_follow
    assert ask_id is not None
    async with factory() as check:
        assert (await check.get_one(CustomBenchmark, holder1)).visibility == "private"
        assert (await check.get_one(CustomBenchmark, holder2)).visibility == "private"
        assert await check.get(CampaignFollowAsk, ask_id) is None
    await _assert_reopened(factory, campaign_id, old_id, before)
    assert waited and replay_lock.is_set(), "replay skipped the campaign lock"
