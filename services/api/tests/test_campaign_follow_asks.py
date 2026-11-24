"""A campaign's last writers on two real connections count it once, and a follow that
fails after its score commits is finished later from the ask that commit kept."""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Any, NamedTuple
from uuid import UUID

import pytest
import sqlalchemy as sa
from run_groups_api_support import USER
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_campaign_cells import _cells, _fresh_campaign, _grading, _land
from test_campaign_outside_scores import _outside
from test_campaigns_api import _bench, _other_run, _range
from test_campaigns_api import _start as _start_dataset
from test_campaigns_custom_api import _community, _seed_committed
from test_campaigns_custom_api import _start as _start_community
from test_round_completion_api import OTHER
from test_run_group_summary_consumer import WAKE_DEADLINE_SECONDS
from test_transaction_lock_order import (
    ADMIN,
    _claimed_world,
    _cross,
    _deadlocks,
    _grade,
    _graded_world,
    _settled,
)

from ge_api.db.tables import (
    Campaign,
    CampaignFollowAsk,
    CampaignTask,
    JobSubmission,
    Task,
    Trial,
    TrialOutcome,
    TrialReward,
    User,
)
from ge_api.deps import get_session
from ge_api.services import (
    ask_consumer,
    campaign_cells,
    campaign_follow_asks,
    campaigns,
)
from ge_api.services.campaign_follow_asks import drain_follow_asks
from ge_api.services.campaign_reconcile import reconcile_campaigns
from ge_api.services.campaigns import end_campaign
from ge_api.services.task_share_invalidation import TaskShareAuthorizationListener
from ge_api.services.worker_wakes import LIVE_CHANNEL, WorkerWakes
from ge_api.testing import as_user
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Role
from ge_core.ports.runner import RunStatus

#: The other connections' ungranted locks, named when a writer never arrives.
_WAITING = sa.text("""
    SELECT a.wait_event, l.locktype, l.classid, l.objid, left(a.query, 120) AS query
    FROM pg_stat_activity a JOIN pg_locks l ON l.pid = a.pid AND NOT l.granted
    WHERE a.datname = current_database() AND a.pid <> pg_backend_pid()
""")


async def _committed(api_app, isolated_engine, monkeypatch):
    """A session factory the API shares, seeded with the starter, admin and joiner."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    monkeypatch.delitem(api_app.dependency_overrides, get_session)
    monkeypatch.setattr(api_app.state, "sessionmaker", factory, raising=False)
    async with factory() as seed:
        await _seed_committed(seed)
        seed.add(User(user_id=OTHER, role=Role.CONTRIBUTOR, display_name="Joiner"))
        await seed.commit()
    return factory


def _count_wakes(monkeypatch) -> list[object]:
    """Record each dispatcher wake a recount asks for, still sending it."""
    wakes: list[object] = []
    original = campaign_cells.wake_dispatcher_on_commit

    def counted(sync_session) -> None:
        """Note the wake, then ask for it as the recount would."""
        wakes.append(sync_session)
        original(sync_session)

    monkeypatch.setattr(campaign_cells, "wake_dispatcher_on_commit", counted)
    return wakes


async def test_two_last_binds_fire_the_campaign_once(
    client, api_app, isolated_engine, monkeypatch, fake_catalogs
):
    """Two joins bind a dataset campaign's last two tasks and both reach their recount
    before either commits; the second sees the first's tile, so it fires once."""
    factory = await _committed(api_app, isolated_engine, monkeypatch)
    async with factory() as seed:
        dataset_id, run = await _bench(client, seed, fake_catalogs, count=3)
        await seed.commit()
        started = await _start_dataset(client, dataset_id, run, first=0, last=0)
        other_run = await _other_run(client, seed, run)
        await seed.commit()
    wakes = _count_wakes(monkeypatch)
    both_bound = asyncio.Barrier(2)
    original = campaigns.recount_campaigns

    async def after_both_binds(session, campaign_ids, **options) -> None:
        """Recount only once the other join has bound its tile too."""
        try:
            await asyncio.wait_for(both_bound.wait(), 30)
        except TimeoutError:
            async with factory() as probe:
                waiting = (await probe.execute(_WAITING)).mappings().all()
            await both_bound.abort()
            raise AssertionError(f"the other join never bound: {waiting}") from None
        await original(session, campaign_ids, **options)

    monkeypatch.setattr(campaigns, "recount_campaigns", after_both_binds)
    url = f"/campaigns/{started['campaign_id']}/joins"
    joined = await asyncio.wait_for(
        asyncio.gather(
            client.post(
                url, json=_range(other_run, 1, 1, "other"), headers=as_user(OTHER)
            ),
            client.post(url, json=_range(run, 2, 2, "own"), headers=as_user(USER)),
        ),
        120,
    )
    assert [response.status_code for response in joined] == [202, 202], [
        response.text for response in joined
    ]
    async with factory() as check:
        campaign = await _fresh_campaign(check, started)
        assert (campaign.status, campaign.claimed_count) == ("open", 3)
        assert campaign.fired_at is not None
    assert len(wakes) == 1


class _World(NamedTuple):
    """A campaign whose one claimed tile a score fills, and how to score it."""

    campaign_id: UUID
    job_id: UUID
    tile: Any
    score: Callable[[AsyncSession], Awaitable[None]]


def _community_world(world) -> _World:
    """`_claimed_world`'s Community tile, filled when `j1` succeeds and is graded."""

    async def score(session) -> None:
        """Succeed `j1` and grade its trial in one commit, as a job's end does."""
        await session.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id == world.j1.job_id)
            .values(status=RunStatus.SUCCEEDED)
        )
        session.add(_grade(world, "reward", 0.5))
        await session.commit()

    tile = sa.select(CampaignTask).where(
        CampaignTask.campaign_id == world.campaign.campaign_id,
        CampaignTask.task_id == world.t1.task_id,
    )
    return _World(world.campaign.campaign_id, world.j1.job_id, tile, score)


async def _world(kind, client, api_app, isolated_engine, monkeypatch, fake_catalogs):
    """The session factory and a Library (dataset) or Community campaign to score."""
    if kind == "community":
        factory = async_sessionmaker(
            isolated_engine, expire_on_commit=False, autoflush=False
        )
        return factory, _community_world(await _claimed_world(factory))
    factory = await _committed(api_app, isolated_engine, monkeypatch)
    async with factory() as seed:
        # `_campaign`'s own start would miss the releases `_bench` only flushed.
        dataset_id, run = await _bench(client, seed, fake_catalogs, count=6)
        await seed.commit()
        started = await _start_dataset(client, dataset_id, run, first=0, last=1)
        campaign_id = UUID(started["campaign_id"])
        await seed.execute(
            sa.update(Campaign)
            .where(Campaign.campaign_id == campaign_id)
            .values(status="open", fired_at=sa.func.now())
        )
        await seed.commit()
        job_id = (await _cells(seed, campaign_id))[0].job_id

    async def score(session) -> None:
        """Land a scored trial and the job's success in one commit."""
        await _land(session, await session.get_one(JobSubmission, job_id))

    tile = sa.select(CampaignTask).where(
        CampaignTask.campaign_id == campaign_id, CampaignTask.job_id == job_id
    )
    return factory, _World(campaign_id, job_id, tile, score)


def _fail_once(monkeypatch, module, name: str) -> None:
    """Make *module*'s *name* raise on its first call and run as written after."""
    original, calls = getattr(module, name), []

    async def failing(*args, **kwargs):
        """Raise the first time, as a failed statement would."""
        calls.append(name)
        if len(calls) == 1:
            raise RuntimeError(f"{name} failed")
        return await original(*args, **kwargs)

    monkeypatch.setattr(module, name, failing)


async def _state(factory, world: _World) -> tuple[str, int, list[tuple]]:
    """The tile's state, the campaign's finished count and every ask, as committed."""
    async with factory() as check:
        tile = await check.scalar(world.tile.execution_options(populate_existing=True))
        campaign = await check.get_one(
            Campaign, world.campaign_id, populate_existing=True
        )
        asks = (
            await check.execute(
                sa.select(CampaignFollowAsk.job_ids, CampaignFollowAsk.campaign_ids)
            )
        ).all()
    return tile.state, campaign.finished_count, [tuple(ask) for ask in asks]


@pytest.mark.parametrize("kind", ["library", "community"])
async def test_a_failed_follow_is_finished_by_its_ask(
    kind, client, api_app, isolated_engine, monkeypatch, fake_catalogs
):
    """A follow that fails leaves its score committed with an ask for its job, and the
    worker's pass fills the tile and counts it from that ask."""
    factory, world = await _world(
        kind, client, api_app, isolated_engine, monkeypatch, fake_catalogs
    )
    _fail_once(monkeypatch, campaign_cells, "follow_jobs")
    async with factory() as scorer:
        await world.score(scorer)
    tile, finished, asks = await _state(factory, world)
    assert (tile, finished) == ("claimed", 0)
    assert asks == [([world.job_id], [])]

    assert await drain_follow_asks(factory) == (True, False)
    assert await _state(factory, world) == ("finished", 1, [])


async def test_a_failed_recount_is_finished_by_its_ask(isolated_engine, monkeypatch):
    """A recount that fails after its follow filled the tile keeps the campaign in its
    ask, which recounts it although no tile moves again."""
    factory, world = await _world("community", None, None, isolated_engine, None, None)
    _fail_once(monkeypatch, campaign_cells, "recount_campaigns")
    async with factory() as scorer:
        await world.score(scorer)
    assert await _state(factory, world) == (
        "finished",
        0,
        [([world.job_id], [world.campaign_id])],
    )

    assert await drain_follow_asks(factory) == (True, False)
    assert await _state(factory, world) == ("finished", 1, [])


async def _failed_hide(
    isolated_engine, monkeypatch
) -> tuple[Any, Any, Callable[[], Awaitable[tuple[str | None, int | None]]]]:
    """A carried tile whose task turns private in a commit whose follow fails; returns
    the factory, the task and a read of the tile's state and the ask count."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    world = await _graded_world(factory)
    keys = (
        CampaignTask.campaign_id == world.campaign.campaign_id,
        CampaignTask.task_id == world.t1.task_id,
    )
    async with factory() as seed:
        # A carried tile as a convert writes it: finished on a trial, no claim or group.
        await seed.execute(
            sa.update(CampaignTask)
            .where(*keys)
            .values(
                state="finished",
                group_id=None,
                claimed_at=None,
                job_id=world.j1.job_id,
                trial_id=world.tr.trial_id,
            )
        )
        await seed.commit()
    _fail_once(monkeypatch, campaign_cells, "follow_jobs")
    async with factory() as hide:
        await hide.execute(
            sa.update(Task)
            .where(Task.task_id == world.t1.task_id)
            .values(visibility=TaskVisibility.PRIVATE)
        )
        await hide.commit()

    async def committed() -> tuple[str | None, int | None]:
        """The tile's state and the number of asks, as committed."""
        async with factory() as check:
            state = await check.scalar(sa.select(CampaignTask.state).where(*keys))
            asks = await check.scalar(
                sa.select(sa.func.count()).select_from(CampaignFollowAsk)
            )
        return state, asks

    return factory, world.t1, committed


async def test_a_failed_family_follow_is_finished_by_its_ask(
    isolated_engine, monkeypatch
):
    """A task change whose family follow fails before any tile moves keeps an ask, and
    the worker's pass reopens the carried tile from that ask."""
    factory, _, committed = await _failed_hide(isolated_engine, monkeypatch)
    assert await committed() == ("finished", 1)
    assert await drain_follow_asks(factory) == (True, False)
    assert await committed() == ("open", 0)


@pytest.mark.parametrize(
    ("names", "failed", "outcome"),
    [
        (["no-such-name", "TASK"], False, ("open", 0)),
        (["TASK"], True, ("finished", 1)),
    ],
    ids=["two_families", "skewed_arrays"],
)
async def test_an_asks_families_pair_each_org_with_its_own_name(
    isolated_engine, monkeypatch, names, failed, outcome
):
    """Two families pair by position, the changed one second; arrays of unequal length
    fail the pass and keep the ask rather than pair an org with the wrong name."""
    factory, task, committed = await _failed_hide(isolated_engine, monkeypatch)
    async with factory() as edit:
        await edit.execute(
            sa.update(CampaignFollowAsk).values(
                family_orgs=["no-such-org", task.org],
                family_names=[task.name if n == "TASK" else n for n in names],
            )
        )
        await edit.commit()
    assert await drain_follow_asks(factory) == (True, failed)
    assert await committed() == outcome


async def _stored_score(factory, world) -> tuple[float | None, int]:
    """`j1`'s trial's projected reward and its reward count, as committed."""
    async with factory() as check:
        reward = await check.scalar(
            sa.select(TrialOutcome.score_reward).where(
                TrialOutcome.trial_id == world.tr.trial_id
            )
        )
        rewards = await check.scalar(
            sa.select(sa.func.count()).where(TrialReward.trial_id == world.tr.trial_id)
        )
    return reward, rewards


async def test_a_failed_extra_lock_alone_writes_no_ask_and_says_so(
    isolated_engine, monkeypatch, caplog
):
    """A failed lock of pinned campaigns with no jobs leaves nothing to retry, and its
    warning says no ask was written."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    world = await _claimed_world(factory)

    async def failing(*_args, **_kwargs) -> None:
        """Fail as a lock statement would."""
        raise RuntimeError("lock failed")

    monkeypatch.setattr(campaign_cells, "lock_campaigns", failing)
    with caplog.at_level(logging.WARNING, logger=campaign_cells.__name__):
        async with factory() as session:
            await campaign_cells.follow_queued_jobs(
                session, [], [world.campaign.campaign_id]
            )
            await session.commit()
    async with factory() as check:
        asks = await check.scalar(sa.select(sa.func.count(CampaignFollowAsk.ask_id)))
    [warning] = [
        record.getMessage()
        for record in caplog.records
        if record.getMessage().startswith("campaign cells failed")
    ]
    assert (asks, warning) == (
        0,
        "campaign cells failed for 0 jobs type=RuntimeError asked=False",
    )


async def test_a_failed_ask_write_keeps_no_score(isolated_engine, monkeypatch):
    """When the ask cannot be written the score's commit fails whole, so no score is
    left with neither its follow nor an ask."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    world = await _claimed_world(factory)
    _fail_once(monkeypatch, campaign_cells, "follow_jobs")
    missing = sa.table(
        "campaign_follow_asks_missing",
        *map(sa.column, ("job_ids", "campaign_ids", "family_orgs", "family_names")),
    )
    monkeypatch.setattr(campaign_cells, "CampaignFollowAsk", missing)
    async with factory() as scorer:
        with pytest.raises(sa.exc.DBAPIError, match="campaign_follow_asks_missing"):
            await _community_world(world).score(scorer)
    assert await _stored_score(factory, world) == (None, 0)


async def test_a_follow_whose_connection_dies_keeps_no_score(
    isolated_engine, monkeypatch
):
    """A follow whose backend is terminated aborts the whole transaction: the ask
    cannot be written, the commit raises and no outcome is stored."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    world = await _claimed_world(factory)
    original = campaign_cells.follow_jobs

    async def terminated(session, *args, **kwargs):
        """End this session's backend from another connection, then follow."""
        pid = await session.scalar(sa.text("SELECT pg_backend_pid()"))
        async with factory() as killer:
            await killer.execute(
                sa.text("SELECT pg_terminate_backend(:pid)").bindparams(pid=pid)
            )
        return await original(session, *args, **kwargs)

    monkeypatch.setattr(campaign_cells, "follow_jobs", terminated)
    async with factory() as scorer:
        with pytest.raises(sa.exc.SQLAlchemyError):
            await _community_world(world).score(scorer)
    assert await _stored_score(factory, world) == (None, 0)
    async with factory() as check:
        job = await check.get_one(JobSubmission, world.j1.job_id)
        assert job.status == RunStatus.RUNNING
        assert (
            await check.scalar(sa.select(sa.func.count(CampaignFollowAsk.ask_id))) == 0
        )


async def test_a_failed_ask_pass_keeps_its_ask(isolated_engine, monkeypatch):
    """A pass that fails rolls back and keeps its ask, and the next pass finishes it."""
    factory, world = await _world("community", None, None, isolated_engine, None, None)
    _fail_once(monkeypatch, campaign_cells, "follow_jobs")
    async with factory() as scorer:
        await world.score(scorer)
    _fail_once(monkeypatch, campaign_follow_asks, "follow_jobs")

    assert await drain_follow_asks(factory) == (True, True)
    assert await _state(factory, world) == ("claimed", 0, [([world.job_id], [])])
    assert await drain_follow_asks(factory) == (True, False)
    assert await _state(factory, world) == ("finished", 1, [])


def _pause_pass(monkeypatch) -> tuple[asyncio.Event, asyncio.Event]:
    """Hold the ask pass after its follow locked the campaign and tile, before its
    recount and commit."""
    reached, release = asyncio.Event(), asyncio.Event()
    original = campaign_follow_asks.recount_campaigns

    async def paused(session, campaign_ids, **options):
        """Wait holding the follow's locks, then recount."""
        reached.set()
        await release.wait()
        await original(session, campaign_ids, **options)

    monkeypatch.setattr(campaign_follow_asks, "recount_campaigns", paused)
    return reached, release


async def _asked_world(factory, monkeypatch):
    """`_claimed_world` scored with its follow failed, so one ask holds `j1`."""
    world = await _claimed_world(factory)
    _fail_once(monkeypatch, campaign_cells, "follow_jobs")
    async with factory() as scorer:
        await _community_world(world).score(scorer)
    return world


async def test_an_ask_pass_and_a_regrade_of_its_job_finish_without_deadlock(
    client, api_app, isolated_engine, monkeypatch, fake_catalogs
):
    """The pass holds the campaign and tile while a regrade of the same job drains
    into them: both commit and the tile ends on the regrade's job, trial and reward."""
    factory, world = await _world(
        "library", client, api_app, isolated_engine, monkeypatch, fake_catalogs
    )
    _fail_once(monkeypatch, campaign_cells, "follow_jobs")
    async with factory() as scorer:
        await world.score(scorer)
    reached, release = _pause_pass(monkeypatch)
    landed: list[Trial] = []
    with _deadlocks(isolated_engine) as deadlocks:
        async with factory() as grade, factory() as observer:
            pid = await grade.scalar(sa.text("SELECT pg_backend_pid()"))
            job = await grade.get_one(JobSubmission, world.job_id)
            original = await grade.scalar(
                sa.select(Trial).where(Trial.job_id == world.job_id)
            )

            async def regrade() -> None:
                """Land a grader rerun of the trial, which drains and follows it."""
                rerun = await _grading(grade, job, original)
                landed.append(await _land(grade, rerun, reward=0.25))

            async def ask_pass() -> None:
                """Serve the ask through the worker's drain."""
                assert await drain_follow_asks(factory) == (True, False)

            await _cross(ask_pass, regrade, reached, release, observer, pid)
            assert not deadlocks, deadlocks
    [rerun] = landed
    # The regrade moves the tile off `world.job_id`, so it is found by its task.
    moved = world._replace(
        tile=sa.select(CampaignTask).where(
            CampaignTask.campaign_id == world.campaign_id,
            CampaignTask.task_id == job.task_id,
        )
    )
    async with factory() as check:
        tile = await check.scalar(moved.tile)
    assert (tile.job_id, tile.trial_id, tile.reward) == (
        rerun.job_id,
        rerun.trial_id,
        0.25,
    )
    assert original.trial_id != rerun.trial_id
    assert await _state(factory, moved) == ("finished", 1, [])


async def _carried_ask(client, api_app, isolated_engine, monkeypatch, fake_catalogs):
    """A Community tile the sweep carried from an outside score, then regraded under
    the campaign's judge with its follow failed, so one ask holds the regrade."""
    factory = await _committed(api_app, isolated_engine, monkeypatch)
    async with factory() as seed:
        benchmark_id, run, tasks = await _community(client, seed, fake_catalogs)
        await seed.commit()
        campaign_id = UUID(
            (await _start_community(client, benchmark_id, run))["campaign_id"]
        )
        source = {"custom_benchmark_id": benchmark_id}
        [job] = await _outside(client, seed, source, run, [tasks[2]])
        scored = await _land(seed, job, reward=0.5)
        await reconcile_campaigns(seed)
        await seed.refresh(job)
        _fail_once(monkeypatch, campaign_cells, "follow_jobs")
        rerun = await _grading(seed, job, await seed.get_one(Trial, scored.trial_id))
        regraded = await _land(seed, rerun, reward=0.75)
    tile = sa.select(CampaignTask).where(
        CampaignTask.campaign_id == campaign_id, CampaignTask.task_id == tasks[2]
    )
    return factory, tile, scored, regraded


async def test_two_finishers_of_one_ask_write_its_carried_tile_once(
    client, api_app, isolated_engine, monkeypatch, fake_catalogs
):
    """A second finisher waits on the ask the first holds and finds it gone, so the
    carried tile moves to the regrade in one write."""
    factory, tile, scored, regraded = await _carried_ask(
        client, api_app, isolated_engine, monkeypatch, fake_catalogs
    )
    async with factory() as check:
        held = await check.scalar(tile)
        [ask_id] = await check.scalars(sa.select(CampaignFollowAsk.ask_id))
    assert (held.group_id, held.trial_id) == (None, scored.trial_id)
    writes: list[UUID] = []
    original = campaign_cells.follow_carried

    async def counted(session, rows, now):
        """Note each carried tile written, then write it."""
        writes.extend(row.task_id for row in rows)
        return await original(session, rows, now)

    monkeypatch.setattr(campaign_cells, "follow_carried", counted)
    reached, release = _pause_pass(monkeypatch)
    async with factory() as second, factory() as observer:
        pid = await second.scalar(sa.text("SELECT pg_backend_pid()"))

        async def finish(session) -> None:
            """Finish the ask in *session*'s transaction and commit it."""
            await campaign_follow_asks.finish_ask(session, ask_id)
            await session.commit()

        async def first() -> None:
            """The finisher that reaches the recount first."""
            async with factory() as session:
                await finish(session)

        await _cross(first, lambda: finish(second), reached, release, observer, pid)
    async with factory() as check:
        moved = await check.scalar(tile.execution_options(populate_existing=True))
        left = await check.scalar(sa.select(sa.func.count(CampaignFollowAsk.ask_id)))
    assert (moved.trial_id, moved.job_id, moved.reward) == (
        regraded.trial_id,
        regraded.job_id,
        0.75,
    )
    assert (writes, left) == ([moved.task_id], 0)


async def test_an_ask_pass_and_a_campaign_end_finish_without_deadlock(
    isolated_engine, monkeypatch
):
    """The pass holds the campaign and tile while `end_campaign` waits for the campaign
    FOR UPDATE: both commit and the campaign ends."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    world = await _asked_world(factory, monkeypatch)
    reached, release = _pause_pass(monkeypatch)
    with _deadlocks(isolated_engine) as deadlocks:
        async with factory() as ender, factory() as observer:
            pid = await ender.scalar(sa.text("SELECT pg_backend_pid()"))

            async def end() -> None:
                """End the campaign through the production path and commit."""
                await end_campaign(ender, ADMIN, world.campaign.campaign_id)
                await ender.commit()

            async def ask_pass() -> None:
                """Serve the ask through the worker's drain."""
                assert await drain_follow_asks(factory) == (True, False)

            await _cross(ask_pass, end, reached, release, observer, pid)
            assert not deadlocks, deadlocks
            await _settled(observer, world)
    async with factory() as check:
        assert (
            await check.scalar(sa.select(sa.func.count(CampaignFollowAsk.ask_id))) == 0
        )


async def test_a_committed_ask_wakes_the_consumer_and_fills_the_tile(
    isolated_engine, monkeypatch
):
    """The ask's trigger reaches the running consumer through a real listener, and its
    pass fills the tile the failed follow left claimed."""
    factory, world = await _world("community", None, None, isolated_engine, None, None)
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
    stop, idle, finished = asyncio.Event(), asyncio.Event(), asyncio.Event()
    drain = campaign_follow_asks.drain_follow_asks

    async def draining(factory_):
        """Report the empty start pass and the pass that served an ask."""
        result = await drain(factory_)
        if result == (True, False):
            finished.set()
        elif result == (False, False):
            idle.set()
        return result

    monkeypatch.setattr(campaign_follow_asks, "drain_follow_asks", draining)
    running = asyncio.create_task(campaign_follow_asks.campaign_follows(factory, stop))
    try:
        # Scored after the start pass found nothing, so only the trigger can serve it.
        await asyncio.wait_for(idle.wait(), WAKE_DEADLINE_SECONDS)
        _fail_once(monkeypatch, campaign_cells, "follow_jobs")
        async with factory() as scorer:
            await world.score(scorer)
        await asyncio.wait_for(finished.wait(), WAKE_DEADLINE_SECONDS)
        assert await _state(factory, world) == ("finished", 1, [])
    finally:
        stop.set()
        await asyncio.wait_for(running, 3)
        await listener.close()
