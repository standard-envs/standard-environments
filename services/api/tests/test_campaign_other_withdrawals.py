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
from test_campaign_cells import _land
from test_campaign_follow_asks import _committed
from test_campaign_outside_scores import _outside
from test_campaigns_api import ADMIN, OTHER, USER, _range
from test_campaigns_custom_api import _community, _start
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
    campaigns,
)
from ge_api.services.custom_benchmarks import append_owned_tasks, repoint_members
from ge_api.testing import as_user
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskProvenance, TaskVisibility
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


async def _publish_holder(client, factory, *task_ids: UUID) -> UUID:
    """Create and publish a benchmark holding *task_ids* through the real API."""
    tasks_payload = []
    async with factory() as seed:
        for task_id in task_ids:
            task = await seed.get_one(Task, task_id)
            assert task.contributor_id == ADMIN
            tasks_payload.append({"task_id": str(task_id), "digest": task.digest})
    created = await client.post(
        "/custom-benchmarks",
        json={
            "name": f"other-withdrawal-{uuid4().hex}",
            "domain_keys": ["software_computing"],
            "capability_keys": ["coding_software_maintenance"],
            "tasks": tasks_payload,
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


def _record_replay_locks(engine) -> tuple[list[tuple[str, str]], Callable[[], None]]:
    """Record the replay actor's campaign and tile lock statements in order; the
    returned call stops the recording."""
    locks: list[tuple[str, str]] = []

    def sent(_connection, _cursor, statement, *_args):
        """Note one lock statement the replay actor sends."""
        if _ACTOR.get() != "replay":
            return
        if "FROM campaigns" in statement:
            for mode in ("FOR KEY SHARE", "FOR NO KEY UPDATE", "FOR UPDATE"):
                if mode in statement:
                    locks.append(("campaign", mode))
                    break
        elif "FROM campaign_tasks" in statement and "FOR UPDATE" in statement:
            locks.append(("tile", "FOR UPDATE"))

    def stop() -> None:
        """Stop recording."""
        sa.event.remove(engine.sync_engine, "before_cursor_execute", sent)

    sa.event.listen(engine.sync_engine, "before_cursor_execute", sent)
    return locks, stop


async def _close_leaving_ask(
    client, monkeypatch, factory, holder: UUID, family: tuple[str, str]
) -> int:
    """Unpublish *holder* with its follow failing; return the family ask it stored."""

    async def fail_follow(*_args, **_kwargs):
        """Force the close to commit its durable family follow ask."""
        raise RuntimeError("follow interrupted")

    with monkeypatch.context() as failing:
        failing.setattr(campaign_cells, "follow_jobs", fail_follow)
        response = await client.post(
            f"/custom-benchmarks/{holder}/unpublish", headers=as_user(ADMIN)
        )
        assert response.status_code == 200, response.text
    async with factory() as seed:
        asks = list(await seed.scalars(sa.select(CampaignFollowAsk)))
        [ask] = [
            item
            for item in asks
            if family in set(zip(item.family_orgs, item.family_names, strict=True))
        ]
        return ask.ask_id


async def _replay(factory, ask_id: int) -> None:
    """Finish the stored ask in its own worker transaction, as the replay actor."""
    token = _ACTOR.set("replay")
    try:
        async with factory() as session, session.begin():
            await campaign_follow_asks.finish_ask(session, ask_id)
    finally:
        _ACTOR.reset(token)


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

    close_paused, release_close = asyncio.Event(), asyncio.Event()
    real_publication_changed = benchmark_publishing.publication_changed
    original_follow = campaign_cells.follow_jobs

    async def pause_close(session):
        """Hold holder2's unpublish after its carry check and before commit."""
        if _ACTOR.get() == "close" and not close_paused.is_set():
            close_paused.set()
            await release_close.wait()
        await real_publication_changed(session)

    monkeypatch.setattr(benchmark_publishing, "publication_changed", pause_close)

    async def close_holder2():
        """Unpublish holder2, the last public holder."""
        token = _ACTOR.set("close")
        try:
            response = await client.post(
                f"/custom-benchmarks/{holder2}/unpublish", headers=as_user(ADMIN)
            )
            assert response.status_code == 200, response.text
        finally:
            _ACTOR.reset(token)

    # holder1 closes first: both closes write the shared member's stored key row
    # (`refresh_task_keys`), so the second cannot commit inside the first's transaction.
    ask_id = await _close_leaving_ask(client, monkeypatch, factory, holder1, family)
    replay_locks, stop_recording = _record_replay_locks(isolated_engine)
    close_task = asyncio.create_task(close_holder2())
    replay_task: asyncio.Task | None = None
    waited = False
    try:
        await asyncio.wait_for(close_paused.wait(), 20)
        replay_task = asyncio.create_task(_replay(factory, ask_id))
        waited = await asyncio.wait_for(_wait_for_lock(factory, replay_task), 20)
        release_close.set()
        await asyncio.wait_for(close_task, 20)
        await asyncio.wait_for(replay_task, 20)
    finally:
        stop_recording()
        release_close.set()
        tasks = [task for task in (close_task, replay_task) if task is not None]
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    assert close_paused.is_set()
    assert campaign_cells.follow_jobs is original_follow
    async with factory() as check:
        assert (await check.get_one(CustomBenchmark, holder1)).visibility == "private"
        assert (await check.get_one(CustomBenchmark, holder2)).visibility == "private"
        assert await check.get(CampaignFollowAsk, ask_id) is None
    await _assert_reopened(factory, campaign_id, old_id, before)
    assert waited, "replay did not wait on the carried tile lock"
    # The last close reopened the tile, so this replay has no recount to lock for;
    # the next test holds the recount's place after the tile.
    first_tile = replay_locks.index(("tile", "FOR UPDATE"))
    assert replay_locks[:first_tile] == [("campaign", "FOR KEY SHARE")], replay_locks


async def test_family_ask_replay_recounts_the_campaign_after_its_tiles(
    client, api_app, isolated_engine, monkeypatch, fake_catalogs
):
    """A replay that reopens a carry key-shares the campaign, locks the tile, then
    takes the campaign's recount lock."""
    factory, campaign_id, source, members, old_id, before = await _scene(
        client, api_app, isolated_engine, monkeypatch, fake_catalogs
    )
    holder = await _publish_holder(client, factory, old_id)
    await _drop_member(client, source, members, old_id)
    async with factory() as check:
        old = await check.get_one(Task, old_id)
        family = (old.org, old.name)
    ask_id = await _close_leaving_ask(client, monkeypatch, factory, holder, family)
    async with factory() as check:
        tile = await check.get_one(CampaignTask, (campaign_id, old_id))
        assert tile.state == "finished" and tile.trial_id is not None
    replay_locks, stop_recording = _record_replay_locks(isolated_engine)
    try:
        await asyncio.wait_for(_replay(factory, ask_id), 20)
    finally:
        stop_recording()
    async with factory() as check:
        assert await check.get(CampaignFollowAsk, ask_id) is None
    await _assert_reopened(factory, campaign_id, old_id, before)
    first_tile = replay_locks.index(("tile", "FOR UPDATE"))
    before_tile, after_tile = replay_locks[:first_tile], replay_locks[first_tile + 1 :]
    assert before_tile == [("campaign", "FOR KEY SHARE")], replay_locks
    assert ("campaign", "FOR NO KEY UPDATE") in after_tile, replay_locks


async def test_family_withdrawal_replay_does_not_deadlock_with_an_in_flight_join(
    client, api_app, isolated_engine, monkeypatch, fake_catalogs
):
    """A family withdrawal replay key-shares the campaign before tiles so an in-flight
    join's FK key share and post-launch family projection commit without a 40P01."""
    captured_runs: list[dict] = []
    real_plan_run = convert_api._plan_run

    async def capture_plan_run(client, url, params):
        """Record the campaign setup's run payload for the concurrent join."""
        run = await real_plan_run(client, url, params)
        captured_runs.append(run)
        return run

    monkeypatch.setattr(convert_api, "_plan_run", capture_plan_run)
    factory, campaign_id, source, members, old_id, before = await _scene(
        client, api_app, isolated_engine, monkeypatch, fake_catalogs
    )
    assert captured_runs, "failed to capture campaign join run payload"
    join_run = captured_runs[-1]

    async with factory() as seed:
        old = await seed.get_one(Task, old_id)
        open_task = Task(
            org=old.org,
            name=f"join-open-{uuid4().hex[:6]}",
            version=1,
            digest="sha256:" + uuid4().hex * 2,
            archive_digest="sha256:" + uuid4().hex * 2,
            contributor_id=ADMIN,
            title="Open join task",
            domain="testing",
            state=ReviewState.ACCEPTED,
            provenance=TaskProvenance.BENCHMARK_REFERENCE,
            visibility=TaskVisibility.BENCHMARK,
        )
        seed.add(open_task)
        await seed.flush()
        open_id = open_task.task_id
        open_family = (open_task.org, open_task.name)
        old_family = (old.org, old.name)
        await append_owned_tasks(
            seed,
            Principal(user_id=ADMIN, role=Role.ADMIN),
            source,
            [(open_id, open_task.digest)],
        )
        await seed.commit()

    async with factory() as check:
        open_tile = await check.get_one(CampaignTask, (campaign_id, open_id))
        assert open_tile.state == "open"
        open_ordinal = open_tile.ordinal
        _, updated_members = await _members(check, campaign_id)

    holder = await _publish_holder(client, factory, old_id, open_id)
    await _drop_member(client, source, updated_members, old_id)

    async def fail_follow(*_args, **_kwargs):
        """Leave holder's close follow in a durable multi-family ask."""
        raise RuntimeError("follow interrupted")

    with monkeypatch.context() as failing:
        failing.setattr(campaign_cells, "follow_jobs", fail_follow)
        closed = await client.post(
            f"/custom-benchmarks/{holder}/unpublish", headers=as_user(ADMIN)
        )
        assert closed.status_code == 200, closed.text

    async with factory() as seed:
        asks = list(await seed.scalars(sa.select(CampaignFollowAsk)))
        [ask] = [
            item
            for item in asks
            if {old_family, open_family}
            <= set(zip(item.family_orgs, item.family_names, strict=True))
        ]
        ask_id = ask.ask_id

    join_launched, release_join, replay_locked_families = (
        asyncio.Event() for _ in range(3)
    )
    real_launched_snapshot = campaigns._launched_snapshot
    real_lock_families = campaign_follow_asks.lock_families

    async def pause_after_launch(session, group):
        """Pause the join after launch's RunGroup insert holds FK FOR KEY SHARE."""
        result = await real_launched_snapshot(session, group)
        if _ACTOR.get() == "join" and not join_launched.is_set():
            join_launched.set()
            await release_join.wait()
        return result

    async def note_replay_families(session, families):
        """Signal once the replay holds both family locks before follow_jobs."""
        await real_lock_families(session, families)
        if _ACTOR.get() == "replay":
            replay_locked_families.set()

    monkeypatch.setattr(campaigns, "_launched_snapshot", pause_after_launch)
    monkeypatch.setattr(campaign_follow_asks, "lock_families", note_replay_families)

    async def run_join():
        """Join the campaign on the open tile through the real HTTP route."""
        token = _ACTOR.set("join")
        try:
            return await client.post(
                f"/campaigns/{campaign_id}/joins",
                json=_range(join_run, open_ordinal, open_ordinal, "join-68exvy"),
                headers=as_user(OTHER),
            )
        finally:
            _ACTOR.reset(token)

    async def run_replay():
        """Replay the multi-family withdrawal ask in its own worker transaction."""
        token = _ACTOR.set("replay")
        try:
            async with factory() as session, session.begin():
                await campaign_follow_asks.finish_ask(session, ask_id)
        finally:
            _ACTOR.reset(token)

    join_task = asyncio.create_task(run_join())
    replay_task: asyncio.Task | None = None
    lock_probe: asyncio.Task | None = None
    try:
        await asyncio.wait_for(join_launched.wait(), 20)
        replay_task = asyncio.create_task(run_replay())
        await asyncio.wait_for(replay_locked_families.wait(), 20)
        lock_probe = asyncio.create_task(_wait_for_lock(factory, replay_task))
        done, _ = await asyncio.wait(
            (replay_task, lock_probe),
            return_when=asyncio.FIRST_COMPLETED,
            timeout=20,
        )
        assert done, "replay neither finished nor blocked while join was paused"
        if replay_task not in done:
            assert lock_probe.result(), (
                "replay stayed pending without reaching a PostgreSQL lock wait"
            )
        release_join.set()
        join_response = await asyncio.wait_for(join_task, 30)
        await asyncio.wait_for(replay_task, 30)
    finally:
        release_join.set()
        for task in (lock_probe, join_task, replay_task):
            if task is not None and not task.done():
                task.cancel()
        await asyncio.gather(
            *(t for t in (lock_probe, join_task, replay_task) if t is not None),
            return_exceptions=True,
        )

    assert join_launched.is_set() and replay_locked_families.is_set()
    assert join_response.status_code == 202, join_response.text
    async with factory() as check:
        assert await check.get(CampaignFollowAsk, ask_id) is None
        reopened = await check.get_one(CampaignTask, (campaign_id, old_id))
        assert (reopened.state, reopened.trial_id) == ("open", None)
        joined_tile = await check.get_one(CampaignTask, (campaign_id, open_id))
        assert joined_tile.state in ("claimed", "running")
        assert joined_tile.group_id is not None
        campaign = await check.get_one(Campaign, campaign_id)
        assert campaign.finished_count == before - 1
        counts_after = (
            campaign.finished_count,
            campaign.running_count,
            campaign.claimed_count,
            campaign.contributor_count,
            campaign.score_so_far,
        )
        await campaign_cells.recount_campaigns(
            check, {campaign_id}, ask_for_publish=False
        )
        await check.flush()
        check.expire_all()
        recounted = await check.get_one(Campaign, campaign_id)
        assert (
            recounted.finished_count,
            recounted.running_count,
            recounted.claimed_count,
            recounted.contributor_count,
            recounted.score_so_far,
        ) == counts_after
        await check.rollback()


async def test_withdrawal_follow_does_not_deadlock_with_join_tile_write_before_recount(
    client, api_app, isolated_engine, monkeypatch, fake_catalogs
) -> None:
    """A withdrawal-only follow key-shares the campaign before tiles, so a join
    holding a written tile before recount commits without a 40P01 deadlock."""
    factory = await _committed(api_app, isolated_engine, monkeypatch)
    async with factory() as seed:
        benchmark_id, run, tasks = await _community(
            client, seed, fake_catalogs, count=3
        )
        [job] = await _outside(
            client, seed, {"custom_benchmark_id": benchmark_id}, run, [tasks[2]]
        )
        scored = (await _land(seed, job, reward=0.5)).trial_id
        added_task = await seed.get_one(Task, tasks[2])
        added_digest = added_task.digest

    # Publish the second holder before the campaign opens so its publish drain
    # carries nothing onto the later added-back tile.
    holder = await _publish_holder(client, factory, tasks[2])
    dropped = await client.put(
        f"/custom-benchmarks/{benchmark_id}/tasks",
        json={
            "task_ids": [str(task_id) for task_id in tasks[:2]],
            "expected_task_ids": [str(task_id) for task_id in tasks],
        },
        headers=as_user(ADMIN),
    )
    assert dropped.status_code == 200, dropped.text
    started = await _start(client, benchmark_id, run, first=0, last=0)
    campaign_id = UUID(started["campaign_id"])
    appended = await client.post(
        f"/custom-benchmarks/{benchmark_id}/tasks/append",
        json={"tasks": [{"task_id": str(tasks[2]), "digest": added_digest}]},
        headers=as_user(ADMIN),
    )
    assert appended.status_code == 200, appended.text

    async with factory() as check:
        open_scored = await check.get_one(CampaignTask, (campaign_id, tasks[2]))
        assert (open_scored.ordinal, open_scored.state) == (2, "open")
        assert not (await check.scalars(sa.select(CampaignFollowAsk))).all()

    join_carried, release_join = asyncio.Event(), asyncio.Event()
    real_recount = campaigns.recount_campaigns

    async def pause_join_before_recount(session, campaign_ids, *args, **kwargs):
        """Pause the join after adopt_scored wrote the tile and before recount locks."""
        if _ACTOR.get() == "join" and not join_carried.is_set():
            join_carried.set()
            await release_join.wait()
        return await real_recount(session, campaign_ids, *args, **kwargs)

    monkeypatch.setattr(campaigns, "recount_campaigns", pause_join_before_recount)

    async def run_join():
        """Join ordinal 1 so adopt_scored writes tile 2 before recount_campaigns."""
        token = _ACTOR.set("join")
        try:
            return await client.post(
                f"/campaigns/{campaign_id}/joins",
                json=_range(run, 1, 1, "join-recount-order"),
                headers=as_user(USER),
            )
        finally:
            _ACTOR.reset(token)

    async def run_close():
        """Unpublish the second holder (no live campaigns) while join holds tile 2."""
        token = _ACTOR.set("close")
        try:
            return await client.post(
                f"/custom-benchmarks/{holder}/unpublish", headers=as_user(ADMIN)
            )
        finally:
            _ACTOR.reset(token)

    join_task = asyncio.create_task(run_join())
    close_task: asyncio.Task | None = None
    blocked = False
    try:
        await asyncio.wait_for(join_carried.wait(), 20)
        close_task = asyncio.create_task(run_close())
        blocked = await _wait_for_lock(factory, close_task)
        release_join.set()
        join_response = await asyncio.wait_for(join_task, 30)
        close_response = await asyncio.wait_for(close_task, 30)
    finally:
        release_join.set()
        for task in (join_task, close_task):
            if task is not None and not task.done():
                task.cancel()
        await asyncio.gather(
            *(t for t in (join_task, close_task) if t is not None),
            return_exceptions=True,
        )

    assert join_carried.is_set() and blocked
    assert join_response.status_code == 202, join_response.text
    assert close_response.status_code == 200, close_response.text
    async with factory() as check:
        assert not (await check.scalars(sa.select(CampaignFollowAsk))).all()
        carried = await check.get_one(CampaignTask, (campaign_id, tasks[2]))
        assert (carried.state, carried.trial_id) == ("finished", scored)
        joined = await check.get_one(CampaignTask, (campaign_id, tasks[1]))
        assert joined.state in ("claimed", "running")
        assert joined.group_id is not None
        campaign = await check.get_one(Campaign, campaign_id)
        assert campaign.finished_count == 1
        counts_after = (
            campaign.finished_count,
            campaign.running_count,
            campaign.claimed_count,
            campaign.contributor_count,
            campaign.score_so_far,
        )
        await campaign_cells.recount_campaigns(
            check, {campaign_id}, ask_for_publish=False
        )
        await check.flush()
        check.expire_all()
        recounted = await check.get_one(Campaign, campaign_id)
        assert (
            recounted.finished_count,
            recounted.running_count,
            recounted.claimed_count,
            recounted.contributor_count,
            recounted.score_so_far,
        ) == counts_after
        await check.rollback()
