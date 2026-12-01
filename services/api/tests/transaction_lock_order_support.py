"""Helpers other tests import, kept after STA-107 deleted this file's tests."""

import asyncio
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

import sqlalchemy as sa
from benchmark_sharing_authoring_locks_support import _wait_locked
from campaigns_api_support import _other_run, _range
from campaigns_custom_api_support import _community, _seed_committed, _start
from custom_benchmark_rounds_api_support import (
    OWNER,
    _benchmark,
    _group,
    _trial,
)
from live_run_group_retry_writes_support import _retry_group
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_round_completion_api import OTHER

from ge_api.db.tables import (
    AnalyzeModelStats,
    Campaign,
    CampaignTask,
    JobSubmission,
    LeaderboardModelGroup,
    LeaderboardModelSettings,
    RunGroupAttemptCurrentExecution,
    ScoreRefreshQueue,
    TrialOutcome,
    TrialReward,
    User,
)
from ge_api.deps import get_session
from ge_api.leaderboard_model_schemas import LeaderboardModelGroupDefinition
from ge_api.services import (
    campaign_cells,
    campaigns,
)
from ge_api.testing import as_user
from ge_core.models.trial import RewardStatus
from ge_core.ports.identity import Principal, Role
from ge_core.ports.runner import RunStatus

ADMIN = Principal(user_id="operator", role=Role.ADMIN)


@contextmanager
def _deadlocks(engine) -> Iterator[list[str]]:
    """Every deadlock the driver reports on *engine*, even one a retry swallows."""
    found: list[str] = []

    def record(context):
        """Keep a 40P01 error as the driver raised it."""
        if getattr(context.original_exception, "sqlstate", None) == "40P01":
            found.append(str(context.original_exception))

    sa.event.listen(engine.sync_engine, "handle_error", record)
    try:
        yield found
    finally:
        sa.event.remove(engine.sync_engine, "handle_error", record)


def _pause_follow(monkeypatch, holder) -> tuple[asyncio.Event, asyncio.Event]:
    """Hold *holder*'s drain after its marks and before its campaign recount."""
    reached, release = asyncio.Event(), asyncio.Event()
    original = campaign_cells.follow_queued_jobs

    async def paused(session, job_ids, *rest, **named):
        """Wait where the drain holds its turn and marks, then recount."""
        if session is holder:
            reached.set()
            await release.wait()
        return await original(session, job_ids, *rest, **named)

    monkeypatch.setattr(campaign_cells, "follow_queued_jobs", paused)
    return reached, release


async def _cross(
    holder: Callable,
    intruder: Callable,
    reached: asyncio.Event,
    release: asyncio.Event,
    observer,
    intruder_pid: int,
) -> None:
    """Run *holder* to its pause, start *intruder* until it waits on a PostgreSQL lock,
    then release *holder* and let both finish."""
    holding, crossing = asyncio.create_task(holder()), None
    try:
        await asyncio.wait_for(reached.wait(), 20)
        crossing = asyncio.create_task(intruder())
        await _wait_locked(observer, intruder_pid, crossing)
        release.set()
        await asyncio.wait_for(asyncio.gather(holding, crossing), 30)
    finally:
        release.set()
        tasks = [task for task in (holding, crossing) if task is not None]
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def _claimed_world(factory):
    """`_retry_group`'s open campaign with its first tile claimed on running job `j1`;
    slot b's pending `j3` is its current execution, so the run stays open after `j1`."""
    world = await _retry_group(factory)
    async with factory() as seed:
        seed.add(
            RunGroupAttemptCurrentExecution(
                slot_id=world.b.slot_id, attempt_number=0, job_id=world.j3.job_id
            )
        )
        await seed.execute(
            sa.update(CampaignTask)
            .where(
                CampaignTask.campaign_id == world.campaign.campaign_id,
                CampaignTask.task_id == world.t1.task_id,
            )
            .values(
                state="claimed",
                contributor_user_id=OWNER,
                contributor_ref="a",
                group_id=world.group.group_id,
                job_id=world.j1.job_id,
                claimed_at=datetime.now(UTC),
            )
        )
        await seed.commit()
    return world


async def _graded_world(factory):
    """`_claimed_world` after `j1` succeeded and its trial was graded in one commit,
    which fills the tile; a later reward on `j1`'s trial drains it again."""
    world = await _claimed_world(factory)
    async with factory() as end:
        await end.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id == world.j1.job_id)
            .values(status=RunStatus.SUCCEEDED)
        )
        end.add(_grade(world, "reward", 0.5))
        await end.commit()
    return world


def _grade(world, dimension: str, value: float) -> TrialReward:
    """A reward on `j1`'s trial, which queues its family for a drain."""
    return TrialReward(
        trial_id=world.tr.trial_id,
        dimension=dimension,
        value=value,
        status=RewardStatus.SCORED,
    )


async def _settled(observer, world) -> None:
    """Require the campaign ended and the grade projected, in either commit order."""
    campaign = await observer.get_one(Campaign, world.campaign.campaign_id)
    outcome = await observer.scalar(
        sa.select(TrialOutcome)
        .where(TrialOutcome.trial_id == world.tr.trial_id)
        .execution_options(populate_existing=True)
    )
    assert campaign.status == "ended"
    assert outcome is not None and outcome.score_reward == 0.5


async def _row_free(probe, query, **mode) -> bool:
    """Whether a second connection takes this row's lock (FOR UPDATE, or *mode*) at
    once, then lets go."""
    try:
        (await probe.execute(query.with_for_update(nowait=True, **mode))).one()
    except sa.exc.DBAPIError as error:
        if "could not obtain lock" not in str(error):
            raise
        return False
    finally:
        await probe.rollback()
    return True


async def _skip_world(factory) -> SimpleNamespace:
    """A benchmark over a graded family (one ungraded trial) and a family nothing ran,
    both held by one model setup's board, with a queue row for each left to drain."""
    async with factory() as seed:
        seed.add(User(user_id=OWNER, role=Role.CONTRIBUTOR))
        await seed.flush()
        benchmark, (graded, idle) = await _benchmark(seed, 2)
        setting = LeaderboardModelSettings(
            custom_benchmark_id=benchmark.benchmark_id,
            kind="benchmark",
            definition={"task_ids": [], "follows_members": True},
            dirty=False,
        )
        seed.add(setting)
        await seed.flush()
        model = LeaderboardModelGroupDefinition(
            group_id=uuid4(),
            name="model",
            model_provider="openai",
            model_name="model-a",
            reasoning_effort="high",
            task_version_from=1,
            task_version_to=1,
            harness_versions={"codex": ["1.0.0"]},
        )
        seed.add(
            LeaderboardModelGroup(
                settings_id=setting.id,
                group_id=model.group_id,
                position=0,
                definition=model.model_dump(mode="json"),
            )
        )
        board_id = uuid4()
        seed.add(
            AnalyzeModelStats(
                settings_id=setting.id,
                benchmark_id=benchmark.benchmark_id,
                board_id=board_id,
                trial_ids=[],
                run_group_ids=[],
            )
        )
        group = await _group(seed, benchmark, [graded])
        job, trial = await _trial(seed, group, graded, reward=None)
        await seed.commit()
    async with factory() as queue:
        queue.add(ScoreRefreshQueue(task_org=idle.org, task_name=idle.name, xact_id=0))
        queue.add(
            ScoreRefreshQueue(
                task_org=graded.org,
                task_name=graded.name,
                job_id=job.job_id,
                xact_id=0,
            )
        )
        await queue.commit()
    return SimpleNamespace(
        board_id=board_id, family=(graded.org, graded.name), tr=trial
    )


async def _held(engine, key: str) -> bool:
    """Whether a transaction other than the caller's holds the advisory lock *key*."""
    async with engine.begin() as probe:
        free = await probe.scalar(
            sa.select(sa.func.pg_try_advisory_xact_lock(sa.func.hashtext(key)))
        )
    return not free


async def _succeed_j1(factory, world) -> None:
    """Commit `j1`'s success; its grade, added later, queues its family for a drain."""
    async with factory() as end:
        await end.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id == world.j1.job_id)
            .values(status=RunStatus.SUCCEEDED)
        )
        await end.commit()


async def _tile_state(factory, world) -> str | None:
    """The state of the campaign's tile on `t1`."""
    async with factory() as observer:
        return await observer.scalar(
            sa.select(CampaignTask.state).where(
                CampaignTask.campaign_id == world.campaign.campaign_id,
                CampaignTask.task_id == world.t1.task_id,
            )
        )


async def _filling_community(
    client, api_app, isolated_engine, monkeypatch, fake_catalogs
):
    """A campaign over three tasks, one claimed, on committed sessions; returns the
    factory, the start, the joiner's run and the tasks."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    monkeypatch.delitem(api_app.dependency_overrides, get_session)
    monkeypatch.setattr(api_app.state, "sessionmaker", factory, raising=False)
    async with factory() as seed:
        await _seed_committed(seed)
        seed.add(User(user_id=OTHER, role=Role.CONTRIBUTOR, display_name="Joiner"))
        await seed.commit()
        benchmark_id, run, tasks = await _community(
            client, seed, fake_catalogs, count=3
        )
        started = await _start(client, benchmark_id, run, first=0, last=0)
        joiner = await _other_run(client, seed, run)
        await seed.commit()
    return factory, started, joiner, tasks


def _join(client, started: dict, joiner: dict):
    """The joiner's request for the two tasks the start left open."""
    return client.post(
        f"/campaigns/{started['campaign_id']}/joins",
        json=_range(joiner, 1, 2, "join"),
        headers=as_user(OTHER),
    )


def _hold_the_join(monkeypatch) -> tuple[asyncio.Event, asyncio.Event]:
    """Stop a join's launch transaction right after it holds its campaign's key share;
    the first event says it arrived, the second lets it go on."""
    arrived, release = asyncio.Event(), asyncio.Event()
    original = campaigns._hold_open
    holds = 0

    async def held(session, join):
        """Take the key share; the call after the launch waits for the release."""
        nonlocal holds
        await original(session, join)
        holds += 1
        # The first call is the claim's, whose commit ends its key share.
        if holds == 2:
            arrived.set()
            await release.wait()

    monkeypatch.setattr(campaigns, "_hold_open", held)
    return arrived, release


async def _waits_on_a_lock(
    observer, pending: asyncio.Task, *, backend: int | None = None
) -> None:
    """Require *pending* to wait in PostgreSQL on a lock, not to finish first; with
    *backend*, its session's `pg_backend_pid()`, no other session's wait counts."""
    for _ in range(500):
        if pending.done():
            break
        waiting = await observer.scalar(
            sa.text(
                "SELECT count(*) FROM pg_stat_activity"
                " WHERE datname = current_database() AND wait_event_type = 'Lock'"
                " AND pid = coalesce(:backend, pid)"
            ).bindparams(sa.bindparam("backend", backend, sa.Integer))
        )
        # A new transaction reads a fresh activity snapshot.
        await observer.rollback()
        if waiting:
            return
        await asyncio.sleep(0.01)
    raise AssertionError("the request did not wait on a PostgreSQL lock")
