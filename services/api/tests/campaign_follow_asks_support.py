"""A campaign's last writers on two real connections count it once, and a follow that
fails after its score commits is finished later from the ask that commit kept."""

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any, NamedTuple
from uuid import UUID

import sqlalchemy as sa
from campaign_outside_scores_support import _outside
from campaigns_custom_api_support import _community, _seed_committed
from campaigns_custom_api_support import _start as _start_community
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_campaign_cells import _cells, _grading, _land
from test_campaigns_api import _bench
from test_campaigns_api import _start as _start_dataset
from test_round_completion_api import OTHER
from test_transaction_lock_order import (
    _claimed_world,
    _grade,
    _graded_world,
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
    campaign_cells,
    campaign_follow_asks,
)
from ge_api.services.campaign_reconcile import reconcile_campaigns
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
