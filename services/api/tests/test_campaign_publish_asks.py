"""Campaign publication follows the committed event rather than the periodic sweep."""

import asyncio
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from test_campaign_cells import _cells, _evaluated, _land
from test_campaign_follow_asks import _committed
from test_campaign_publish_race import _race_library
from test_campaign_reconcile import _community
from test_campaigns_api import _bench, _start
from test_campaigns_convert_api import _convert_older_version
from test_round_completion_api import ROUND_DIGEST
from test_z_campaign_version_races import race_sessions as _race_sessions

from ge_api.db.tables import (
    Campaign,
    CampaignFollowAsk,
    CampaignTask,
    JobSubmission,
    Trial,
)
from ge_api.deps import get_session
from ge_api.services import (
    ask_consumer,
    campaign_cells,
    campaign_follow_asks,
    campaign_reconcile,
)
from ge_api.services.campaign_cells import NOT_COMPARABLE
from ge_api.services.campaign_follow_asks import drain_follow_asks
from ge_api.services.task_share_invalidation import TaskShareAuthorizationListener
from ge_api.services.worker_wakes import LIVE_CHANNEL, WorkerWakes

race_sessions = _race_sessions


async def _completed(client, api_app, isolated_engine, monkeypatch, fake_catalogs):
    """Commit both scores of a Library campaign on the consumer's database."""
    factory = await _committed(api_app, isolated_engine, monkeypatch)
    async with factory() as seed:
        dataset_id, run = await _bench(client, seed, fake_catalogs, count=2)
        await seed.commit()
        started = await _start(client, dataset_id, run, first=0, last=1)
        campaign_id = UUID(started["campaign_id"])
        jobs = [
            await seed.get_one(JobSubmission, cell.job_id)
            for cell in await _cells(seed, campaign_id)
        ]
        for job in jobs:
            await _land(seed, job, reward=1.0)
    return factory, dataset_id, campaign_id


async def test_final_cell_completion_asks_and_publishes_without_sweep(
    client, api_app, isolated_engine, monkeypatch, fake_catalogs
) -> None:
    """A committed last score publishes its completed campaign through the ask."""
    factory, dataset_id, campaign_id = await _completed(
        client, api_app, isolated_engine, monkeypatch, fake_catalogs
    )
    async with factory() as check:
        campaign = await check.get_one(Campaign, campaign_id)
        assert (campaign.status, campaign.published_at) == ("complete", None)
        asks = list(await check.scalars(sa.select(CampaignFollowAsk)))
        assert any(campaign_id in ask.campaign_ids for ask in asks)
    assert await drain_follow_asks(factory) == (True, False)
    async with factory() as check:
        campaign = await check.get_one(Campaign, campaign_id)
        assert campaign.published_at is not None
        assert await _community(check, dataset_id) is not None


async def test_failed_group_stage_retains_ask_then_retries(
    client, api_app, isolated_engine, monkeypatch, fake_catalogs
) -> None:
    """A caught group-write failure keeps the ask until its next successful pass."""
    factory, dataset_id, campaign_id = await _completed(
        client, api_app, isolated_engine, monkeypatch, fake_catalogs
    )
    stage = campaign_reconcile._stage_group

    async def broken(*args, **kwargs):
        """Fail the actual stage, which the publisher records and returns as retry."""
        raise RuntimeError("group stage failed")

    with monkeypatch.context() as patch:
        patch.setattr(campaign_reconcile, "_stage_group", broken)
        assert await drain_follow_asks(factory) == (True, True)
    async with factory() as check:
        campaign = await check.get_one(Campaign, campaign_id)
        assert campaign.published_at is None
        assert campaign.publish_error == "the leaderboard group could not be saved"
        assert await _community(check, dataset_id) is None
        assert await check.scalar(sa.select(sa.func.count(CampaignFollowAsk.ask_id)))
    assert campaign_reconcile._stage_group is stage
    assert await drain_follow_asks(factory) == (True, False)
    async with factory() as check:
        campaign = await check.get_one(Campaign, campaign_id)
        assert campaign.published_at is not None
        assert campaign.publish_error is None
        assert await _community(check, dataset_id) is not None


async def test_campaign_ready_only_under_publisher_lock_keeps_ask(
    client, api_app, isolated_engine, monkeypatch, fake_catalogs
) -> None:
    """A newly ready campaign with no staged group retries without another event."""
    factory, dataset_id, campaign_id = await _completed(
        client, api_app, isolated_engine, monkeypatch, fake_catalogs
    )
    async with factory() as update:
        await update.execute(
            sa.update(CampaignTask)
            .where(CampaignTask.campaign_id == campaign_id, CampaignTask.ordinal == 0)
            .values(last_failure=NOT_COMPARABLE)
        )
        await update.commit()
    real_read = campaign_reconcile._read
    seen: list[str] = []

    async def clear_after_blocked(session, target):
        """Clear the marker after the publisher sees blocked and before its lock."""
        result = await real_read(session, target)
        seen.append(result[1])
        if len(seen) == 1:
            async with factory() as update:
                await update.execute(
                    sa.update(CampaignTask)
                    .where(
                        CampaignTask.campaign_id == campaign_id,
                        CampaignTask.ordinal == 0,
                    )
                    .values(last_failure=None)
                )
                await update.commit()
        return result

    with monkeypatch.context() as patch:
        patch.setattr(campaign_reconcile, "_read", clear_after_blocked)
        assert await drain_follow_asks(factory) == (True, True)
    assert seen == ["blocked", "ready"]
    async with factory() as check:
        campaign = await check.get_one(Campaign, campaign_id)
        assert campaign.published_at is None
        assert await _community(check, dataset_id) is None
        assert await check.scalar(sa.select(sa.func.count(CampaignFollowAsk.ask_id)))
    assert await drain_follow_asks(factory) == (True, False)
    async with factory() as check:
        campaign = await check.get_one(Campaign, campaign_id)
        assert campaign.published_at is not None
        assert await _community(check, dataset_id) is not None


async def test_blocked_ask_waits_for_the_marker_clear_event(
    client, api_app, isolated_engine, monkeypatch, fake_catalogs
) -> None:
    """A blocked ask leaves no retry, then a newly countable score asks again."""
    factory = await _committed(api_app, isolated_engine, monkeypatch)
    async with factory() as seed:
        dataset_id, run = await _bench(client, seed, fake_catalogs, count=2)
        await seed.commit()
        started = await _start(client, dataset_id, run, first=0, last=1)
        campaign_id = UUID(started["campaign_id"])
        jobs = [
            await seed.get_one(JobSubmission, cell.job_id)
            for cell in await _cells(seed, campaign_id)
        ]
        await _land(seed, jobs[0], reward=1.0)
        uncounted = await _land(seed, jobs[1], reward=1.0, configured=False)
        trial_id = uncounted.trial_id
    assert await drain_follow_asks(factory) == (True, False)
    async with factory() as check:
        campaign = await check.get_one(Campaign, campaign_id)
        assert (campaign.published_at, campaign.publish_error) == (None, None)
        assert not await check.scalar(
            sa.select(sa.func.count(CampaignFollowAsk.ask_id))
        )
        assert await _community(check, dataset_id) is None
    async with factory() as update:
        trial = await update.get_one(Trial, trial_id)
        trial.evaluation_config = _evaluated()
        trial.evaluation_config_digest = ROUND_DIGEST
        await update.commit()
    assert await drain_follow_asks(factory) == (True, False)
    async with factory() as check:
        campaign = await check.get_one(Campaign, campaign_id)
        assert campaign.published_at is not None
        assert await _community(check, dataset_id) is not None


async def test_many_blocked_recounts_leave_no_asks_after_drain(
    client, api_app, isolated_engine, monkeypatch, fake_catalogs
) -> None:
    """Repeated blocked recounts each leave an ask, all acknowledged in one pass."""
    factory = await _committed(api_app, isolated_engine, monkeypatch)
    async with factory() as seed:
        dataset_id, run = await _bench(client, seed, fake_catalogs, count=2)
        await seed.commit()
        started = await _start(client, dataset_id, run, first=0, last=1)
        campaign_id = UUID(started["campaign_id"])
        jobs = [
            await seed.get_one(JobSubmission, cell.job_id)
            for cell in await _cells(seed, campaign_id)
        ]
        await _land(seed, jobs[0], reward=1.0)
        await _land(seed, jobs[1], reward=1.0, configured=False)
    for _ in range(5):
        async with factory() as recount:
            await campaign_cells.recount_campaigns(recount, [campaign_id])
            await recount.commit()
    async with factory() as check:
        assert (
            await check.scalar(sa.select(sa.func.count(CampaignFollowAsk.ask_id))) == 6
        )
    assert await drain_follow_asks(factory) == (True, False)
    assert await drain_follow_asks(factory) == (False, False)
    async with factory() as check:
        campaign = await check.get_one(Campaign, campaign_id)
        assert (campaign.published_at, campaign.publish_error) == (None, None)
        assert await _community(check, dataset_id) is None
        assert not await check.scalar(
            sa.select(sa.func.count(CampaignFollowAsk.ask_id))
        )


async def test_unchanged_complete_recount_asks_without_writing_campaign(
    client, api_app, isolated_engine, monkeypatch, fake_catalogs
) -> None:
    """A repeated recount keeps the tuple and still records publication owed."""
    factory, _, campaign_id = await _completed(
        client, api_app, isolated_engine, monkeypatch, fake_catalogs
    )
    state = sa.select(
        sa.cast(sa.literal_column("campaigns.xmin"), sa.Text), Campaign.updated_at
    ).where(Campaign.campaign_id == campaign_id)
    async with factory() as before:
        old = (await before.execute(state)).one()
        await before.execute(sa.delete(CampaignFollowAsk))
        await before.commit()
    async with factory() as recount:
        await campaign_cells.recount_campaigns(recount, [campaign_id])
        await recount.commit()
    async with factory() as after:
        assert (await after.execute(state)).one() == old
        asks = list(await after.scalars(sa.select(CampaignFollowAsk)))
        assert len(asks) == 1
        assert asks[0].campaign_ids == [campaign_id]


async def test_ask_survives_crash_after_follow_commit(
    client, api_app, isolated_engine, monkeypatch, fake_catalogs
) -> None:
    """A crash between follow and publish leaves the committed ask for restart."""
    factory, dataset_id, campaign_id = await _completed(
        client, api_app, isolated_engine, monkeypatch, fake_catalogs
    )
    async with factory() as seed:
        job_id = await seed.scalar(
            sa.select(CampaignTask.job_id).where(
                CampaignTask.campaign_id == campaign_id
            )
        )
        await seed.execute(sa.delete(CampaignFollowAsk))
        seed.add(CampaignFollowAsk(job_ids=[job_id], campaign_ids=[]))
        await seed.commit()

    async def crashed(*args, **kwargs):
        """Stop after the follow transaction commits and before publishing."""
        raise RuntimeError("worker stopped before publish")

    with monkeypatch.context() as patch:
        patch.setattr(campaign_follow_asks, "finish_publish_ask", crashed)
        assert await drain_follow_asks(factory) == (True, True)
    async with factory() as check:
        campaign = await check.get_one(Campaign, campaign_id)
        assert campaign.published_at is None
        assert await check.scalar(sa.select(sa.func.count(CampaignFollowAsk.ask_id)))
    assert await drain_follow_asks(factory) == (True, False)
    async with factory() as check:
        campaign = await check.get_one(Campaign, campaign_id)
        assert campaign.published_at is not None
        assert await _community(check, dataset_id) is not None


async def test_ask_survives_crash_after_publish_before_ack(
    client, api_app, isolated_engine, monkeypatch, fake_catalogs
) -> None:
    """Restart acknowledges the retained ask without stamping the group twice."""
    factory, dataset_id, campaign_id = await _completed(
        client, api_app, isolated_engine, monkeypatch, fake_catalogs
    )
    delete = AsyncSession.delete

    async def crash_before_ack(session, instance):
        """Stop the ask transaction after the independent publisher committed."""
        if isinstance(instance, CampaignFollowAsk):
            raise RuntimeError("worker stopped before acknowledgement")
        await delete(session, instance)

    with monkeypatch.context() as patch:
        patch.setattr(AsyncSession, "delete", crash_before_ack)
        assert await drain_follow_asks(factory) == (True, True)
    async with factory() as check:
        campaign = await check.get_one(Campaign, campaign_id)
        stamp = campaign.published_at
        group = await _community(check, dataset_id)
        assert stamp is not None and group is not None
        group_id = group.group_id
        assert await check.scalar(sa.select(sa.func.count(CampaignFollowAsk.ask_id)))
    assert await drain_follow_asks(factory) == (True, False)
    async with factory() as check:
        campaign = await check.get_one(Campaign, campaign_id)
        assert campaign.published_at == stamp
        assert (await _community(check, dataset_id)).group_id == group_id
        assert not await check.scalar(
            sa.select(sa.func.count(CampaignFollowAsk.ask_id))
        )


async def test_setup_change_recounts_an_unchanged_bound_tile(
    client, api_app, isolated_engine, monkeypatch, fake_catalogs
) -> None:
    """A split-to-consistent trial setup asks again even if its tile does not move."""
    factory, dataset_id, campaign_id = await _completed(
        client, api_app, isolated_engine, monkeypatch, fake_catalogs
    )
    async with factory() as update:
        tile = await update.scalar(
            sa.select(CampaignTask)
            .where(CampaignTask.campaign_id == campaign_id)
            .order_by(CampaignTask.ordinal)
        )
        trial_id = tile.trial_id
        trial = await update.get_one(Trial, trial_id)
        trial.evaluation_config = _evaluated(version="0.155.0")
        trial.evaluation_config_digest = "sha256:" + "6" * 64
        await update.commit()
        update.add(CampaignFollowAsk(job_ids=[], campaign_ids=[campaign_id]))
        await update.commit()
    assert await drain_follow_asks(factory) == (True, False)
    async with factory() as check:
        campaign = await check.get_one(Campaign, campaign_id)
        assert campaign.published_at is None
        assert "more than one setup" in campaign.publish_error
        assert await _community(check, dataset_id) is None
        tile = await check.scalar(
            sa.select(CampaignTask).where(
                CampaignTask.campaign_id == campaign_id,
                CampaignTask.trial_id == trial_id,
            )
        )
        before = (tile.state, tile.trial_id, tile.reward, tile.updated_at)
    async with factory() as update:
        trial = await update.get_one(Trial, trial_id)
        trial.evaluation_config = _evaluated()
        trial.evaluation_config_digest = ROUND_DIGEST
        await update.commit()
    async with factory() as check:
        tile = await check.scalar(
            sa.select(CampaignTask).where(
                CampaignTask.campaign_id == campaign_id,
                CampaignTask.trial_id == trial_id,
            )
        )
        assert (tile.state, tile.trial_id, tile.reward, tile.updated_at) == before
    assert await drain_follow_asks(factory) == (True, False)
    async with factory() as check:
        campaign = await check.get_one(Campaign, campaign_id)
        assert campaign.published_at is not None
        assert campaign.publish_error is None
        assert await _community(check, dataset_id) is not None


async def test_marker_change_during_blocked_publish_preserves_new_ask(
    client, api_app, isolated_engine, monkeypatch, fake_catalogs
) -> None:
    """A new event survives when the old blocked ask is still being acknowledged."""
    factory = await _committed(api_app, isolated_engine, monkeypatch)
    async with factory() as seed:
        dataset_id, run = await _bench(client, seed, fake_catalogs, count=2)
        await seed.commit()
        started = await _start(client, dataset_id, run, first=0, last=1)
        campaign_id = UUID(started["campaign_id"])
        jobs = [
            await seed.get_one(JobSubmission, cell.job_id)
            for cell in await _cells(seed, campaign_id)
        ]
        await _land(seed, jobs[0], reward=1.0)
        trial = await _land(seed, jobs[1], reward=1.0, configured=False)
        trial_id = trial.trial_id
        await seed.execute(sa.delete(CampaignFollowAsk))
        seed.add(CampaignFollowAsk(job_ids=[], campaign_ids=[campaign_id]))
        await seed.commit()

    published = asyncio.Event()
    release = asyncio.Event()
    original = campaign_reconcile.publish_campaign_outcome

    async def pause_after_blocked(session, current_campaign, now):
        """Pause after the blocked publication commits, before its ask is deleted."""
        outcome = await original(session, current_campaign, now)
        assert outcome == "finished"
        published.set()
        await asyncio.wait_for(release.wait(), 30)
        return outcome

    monkeypatch.setattr(
        campaign_reconcile, "publish_campaign_outcome", pause_after_blocked
    )
    first = asyncio.create_task(drain_follow_asks(factory))
    try:
        await asyncio.wait_for(published.wait(), 30)
        async with factory() as update:
            trial = await update.get_one(Trial, trial_id)
            trial.evaluation_config = _evaluated()
            trial.evaluation_config_digest = ROUND_DIGEST
            await update.commit()
    finally:
        release.set()
        await asyncio.wait_for(first, 30)
    async with factory() as check:
        assert await check.scalar(sa.select(sa.func.count(CampaignFollowAsk.ask_id)))
    monkeypatch.setattr(campaign_reconcile, "publish_campaign_outcome", original)
    assert await drain_follow_asks(factory) == (True, False)
    async with factory() as check:
        campaign = await check.get_one(Campaign, campaign_id)
        assert campaign.published_at is not None
        assert await _community(check, dataset_id) is not None


async def test_setup_change_recounts_an_unchanged_carried_tile(
    client, api_app, isolated_engine, monkeypatch, fake_catalogs
) -> None:
    """A carried trial becoming consistent asks even when its tile stays unchanged."""
    factory = await _committed(api_app, isolated_engine, monkeypatch)
    async with factory() as seed:

        async def same_session():
            """Share committed fixture setup with the conversion requests."""
            yield seed

        with monkeypatch.context() as patch:
            patch.setitem(api_app.dependency_overrides, get_session, same_session)
            campaign_str, _, task_id, _ = await _convert_older_version(
                client, seed, fake_catalogs
            )
        campaign_id = UUID(campaign_str)
        campaign = await seed.get_one(Campaign, campaign_id)
        dataset_id = campaign.dataset_id
        tiles = await _cells(seed, campaign_id)
        carried = next(tile for tile in tiles if tile.task_id == task_id)
        trial_id = carried.trial_id
        assert (carried.state, carried.group_id, carried.claimed_at) == (
            "finished",
            None,
            None,
        )
        other = next(tile for tile in tiles if tile.task_id != task_id)
        await _land(
            seed,
            await seed.get_one(JobSubmission, other.job_id),
            reward=1.0,
            version="0.155.0",
        )
        campaign = await seed.get_one(Campaign, campaign_id, populate_existing=True)
        assert campaign.status == "complete"
        trial = await seed.get_one(Trial, trial_id)
        original_config, original_digest = (
            trial.evaluation_config,
            trial.evaluation_config_digest,
        )
        trial.evaluation_config = {**original_config, "harness_version": "0.156.1"}
        trial.evaluation_config_digest = "sha256:" + "6" * 64
        await seed.commit()
    assert await drain_follow_asks(factory) == (True, False)
    async with factory() as check:
        campaign = await check.get_one(Campaign, campaign_id)
        assert campaign.published_at is None
        assert "more than one setup" in campaign.publish_error
        tile = await check.get_one(CampaignTask, (campaign_id, task_id))
        before = (tile.state, tile.trial_id, tile.reward, tile.updated_at)
    async with factory() as update:
        trial = await update.get_one(Trial, trial_id)
        trial.evaluation_config = original_config
        trial.evaluation_config_digest = original_digest
        await update.commit()
    async with factory() as check:
        tile = await check.get_one(CampaignTask, (campaign_id, task_id))
        assert (tile.state, tile.trial_id, tile.reward, tile.updated_at) == before
    assert await drain_follow_asks(factory) == (True, False)
    async with factory() as check:
        campaign = await check.get_one(Campaign, campaign_id)
        assert campaign.published_at is not None
        assert campaign.publish_error is None
        assert await _community(check, dataset_id) is not None


async def test_one_failed_publication_does_not_hold_other_campaigns(
    race_sessions, api_app, fake_catalogs, monkeypatch
) -> None:
    """An ask naming two campaigns keeps only the one whose publication failed."""
    first, dataset_id, second = await _race_library(
        race_sessions, api_app, fake_catalogs, second=True
    )
    campaign_ids = [UUID(first["campaign_id"]), UUID(second["campaign_id"])]
    async with race_sessions() as seed:
        await seed.execute(sa.delete(CampaignFollowAsk))
        seed.add(CampaignFollowAsk(job_ids=[], campaign_ids=campaign_ids))
        await seed.commit()
    stage = campaign_reconcile._stage_group
    calls = 0

    async def fail_once(*args, **kwargs):
        """Fail the first real group stage and let the next one through."""
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("first group stage failed")
        return await stage(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(campaign_reconcile, "_stage_group", fail_once)
        assert await drain_follow_asks(race_sessions) == (True, True)
    async with race_sessions() as check:
        campaigns = list(
            await check.scalars(
                sa.select(Campaign).where(Campaign.campaign_id.in_(campaign_ids))
            )
        )
        assert sorted(c.published_at is not None for c in campaigns) == [False, True]
        asks = list(await check.scalars(sa.select(CampaignFollowAsk)))
        assert len(asks) == 1
        assert asks[0].campaign_ids == [
            next(c.campaign_id for c in campaigns if c.published_at is None)
        ]
    assert await drain_follow_asks(race_sessions) == (True, False)
    async with race_sessions() as check:
        campaigns = list(
            await check.scalars(
                sa.select(Campaign).where(Campaign.campaign_id.in_(campaign_ids))
            )
        )
        assert all(c.published_at is not None for c in campaigns)
        assert await _community(check, dataset_id) is not None
        assert not await check.scalar(
            sa.select(sa.func.count(CampaignFollowAsk.ask_id))
        )


async def test_raising_publication_does_not_starve_split_sibling(
    race_sessions, api_app, fake_catalogs, monkeypatch
) -> None:
    """A repeatedly raising campaign leaves its sibling free on the next pass."""
    first, _, second = await _race_library(
        race_sessions, api_app, fake_catalogs, second=True
    )
    failing, sibling = sorted((UUID(first["campaign_id"]), UUID(second["campaign_id"])))
    async with race_sessions() as seed:
        await seed.execute(sa.delete(CampaignFollowAsk))
        seed.add(CampaignFollowAsk(job_ids=[], campaign_ids=[failing, sibling]))
        await seed.commit()
    publish = campaign_follow_asks.finish_publish_ask
    failures = 0

    async def raise_for_first(factory, ask_id):
        """Raise before publishing one campaign and run the sibling's real path."""
        nonlocal failures
        async with factory() as check:
            ask = await check.get_one(CampaignFollowAsk, ask_id)
            if ask.campaign_ids == [failing]:
                failures += 1
                raise RuntimeError("publication interrupted")
        return await publish(factory, ask_id)

    monkeypatch.setattr(campaign_follow_asks, "finish_publish_ask", raise_for_first)
    assert await drain_follow_asks(race_sessions) == (True, True)
    async with race_sessions() as check:
        asks = list(await check.scalars(sa.select(CampaignFollowAsk)))
        assert sorted(ask.campaign_ids[0] for ask in asks) == [failing, sibling]
        assert (await check.get_one(Campaign, sibling)).published_at is None
    assert await drain_follow_asks(race_sessions) == (True, True)
    async with race_sessions() as check:
        assert (await check.get_one(Campaign, sibling)).published_at is not None
        assert (await check.get_one(Campaign, failing)).published_at is None
        asks = list(await check.scalars(sa.select(CampaignFollowAsk)))
        assert [ask.campaign_ids for ask in asks] == [[failing]]
    assert failures == 2


async def test_committed_recount_wakes_the_idle_publication_consumer(
    client, api_app, isolated_engine, monkeypatch, fake_catalogs
) -> None:
    """A real ask notification wakes an idle worker to publish the campaign."""
    factory, dataset_id, campaign_id = await _completed(
        client, api_app, isolated_engine, monkeypatch, fake_catalogs
    )
    async with factory() as setup:
        await setup.execute(sa.delete(CampaignFollowAsk))
        await setup.commit()
    wakes = WorkerWakes()
    monkeypatch.setattr(ask_consumer, "worker_wakes", wakes)
    listener = TaskShareAuthorizationListener(
        isolated_engine.url.render_as_string(hide_password=False),
        channels={LIVE_CHANNEL: wakes.receive},
        on_reconnect=(wakes.resync,),
        on_disconnect=(wakes.disconnect,),
    )
    await listener.start()
    assert listener.connected
    wakes.resync()
    stop, idle, served = asyncio.Event(), asyncio.Event(), asyncio.Event()
    drain = campaign_follow_asks.drain_follow_asks

    async def report(factory_):
        """Signal an empty start pass and the pass serving the committed ask."""
        result = await drain(factory_)
        if result == (False, False):
            idle.set()
        elif result == (True, False):
            served.set()
        return result

    monkeypatch.setattr(campaign_follow_asks, "drain_follow_asks", report)
    running = asyncio.create_task(campaign_follow_asks.campaign_follows(factory, stop))
    try:
        await asyncio.wait_for(idle.wait(), 30)
        async with factory() as producer:
            await campaign_cells.recount_campaigns(producer, [campaign_id])
            await producer.commit()
        await asyncio.wait_for(served.wait(), 30)
        async with factory() as check:
            campaign = await check.get_one(Campaign, campaign_id)
            assert campaign.published_at is not None
            assert await _community(check, dataset_id) is not None
            assert not await check.scalar(
                sa.select(sa.func.count(CampaignFollowAsk.ask_id))
            )
    finally:
        stop.set()
        await asyncio.wait_for(running, 3)
        await listener.close()
