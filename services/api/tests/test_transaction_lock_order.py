"""Transactions that cross a campaign, a watched run's turn and a job row finish."""

import asyncio
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from benchmark_sharing_authoring_locks_support import _wait_locked
from campaigns_api_support import _other_run, _range
from campaigns_convert_api_support import _copy
from campaigns_custom_api_support import _community, _seed_committed, _start
from custom_benchmark_rounds_api_support import (
    OWNER,
    _benchmark,
    _digest,
    _group,
    _trial,
)
from harbor_dataset_test_support import (
    admin_principal,
    valid_storage,
    validated_import,
    write_unique_fixture,
)
from live_run_group_retry_writes_support import _retry_group
from run_groups_api_support import USER
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_round_completion_api import OTHER
from test_z_harbor_dataset_concurrency import committed_session_scope

from ge_api.db.tables import (
    AnalyzeModelStats,
    Campaign,
    CampaignTask,
    CanonicalDatasetPublication,
    CustomBenchmark,
    CustomBenchmarkTask,
    JobSubmission,
    LeaderboardModelGroup,
    LeaderboardModelSettings,
    RunGroupAttemptCurrentExecution,
    ScoreRefreshQueue,
    Task,
    TrialOutcome,
    TrialReward,
    User,
)
from ge_api.deps import get_session
from ge_api.leaderboard_model_schemas import LeaderboardModelGroupDefinition
from ge_api.services import (
    analyze_stats,
    campaign_cells,
    campaign_expiry,
    campaign_reconcile,
    campaigns,
    comparison_verdicts,
    harbor_dataset_publish,
    score_projection,
)
from ge_api.services.analyze_parts import mark_boards, marks_of
from ge_api.services.campaigns import end_campaign
from ge_api.services.custom_benchmarks import repoint_members
from ge_api.services.harbor_dataset_publish import PostgresDatasetPublisher
from ge_api.services.lock_order import _LOCKS, PLAN_OWNERS, LockOrderError, reach
from ge_api.services.task_deletion import mark_removed
from ge_api.testing import as_user
from ge_core.models.task import TaskVisibility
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


async def test_extra_campaigns_are_locked_for_update_at_once(isolated_engine):
    """A weaker lock upgraded later deadlocks with a sweep's key share, so a caller's
    pinned campaigns are taken FOR UPDATE: a key share cannot start beside them."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    world = await _graded_world(factory)
    campaign_id = world.campaign.campaign_id
    async with factory() as holder, isolated_engine.connect() as other:
        await campaign_cells.follow_queued_jobs(holder, [], [campaign_id])
        with pytest.raises(sa.exc.DBAPIError, match="could not obtain lock"):
            await other.execute(
                sa.select(Campaign.campaign_id)
                .where(Campaign.campaign_id == campaign_id)
                .with_for_update(read=True, key_share=True, nowait=True)
            )


@pytest.mark.parametrize("extra", [False, True], ids=["hold", "extra"])
async def test_follow_jobs_takes_its_campaign_lock_before_it_locks_a_tile(
    isolated_engine, monkeypatch, extra
):
    """A campaign lock taken after a tile lock can deadlock with a path that locks the
    campaign first, so the tile must be free when the campaign lock begins."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    world = await _claimed_world(factory)
    campaign_id, task_id = world.campaign.campaign_id, world.t1.task_id
    tile = sa.select(CampaignTask.task_id).where(
        CampaignTask.campaign_id == campaign_id, CampaignTask.task_id == task_id
    )
    campaign = sa.select(Campaign.campaign_id).where(
        Campaign.campaign_id == campaign_id
    )
    name = "lock_campaigns" if extra else "hold_campaigns"
    original = getattr(campaign_cells, name)
    free_at_lock: list[bool] = []
    async with factory() as holder, isolated_engine.connect() as probe:

        async def at_the_lock(session, *args, **kwargs):
            """Record whether the tile is free as the campaign lock begins."""
            free_at_lock.append(await _row_free(probe, tile))
            return await original(session, *args, **kwargs)

        monkeypatch.setattr(campaign_cells, name, at_the_lock)
        await campaign_cells.follow_jobs(
            holder, [world.j1.job_id], [campaign_id] if extra else ()
        )
        assert len(free_at_lock) == 1, f"follow_jobs never asked for {name}"
        assert free_at_lock == [True], (
            "the tile was locked before its campaign lock began"
        )
        assert not await _row_free(probe, tile), (
            "follow_jobs returned without locking the tile"
        )
        assert not await _row_free(probe, campaign), (
            "follow_jobs returned without holding its campaign"
        )
        # A key share lets a join's later upgrade in; a repoint's FOR UPDATE does not.
        if extra:
            assert not await _row_free(probe, campaign, read=True, key_share=True), (
                "a repoint's follow did not hold its campaign FOR UPDATE"
            )
        else:
            assert await _row_free(probe, campaign, key_share=True), (
                "a follow held more than a key share on its campaign before the recount"
            )


async def test_a_grades_drain_and_a_campaign_end_finish_without_deadlock(
    isolated_engine, monkeypatch
):
    """The drain holds the run's turn and ends in the campaign row, `end_campaign`
    holds the campaign row and ends in the turn: both commit."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    world = await _graded_world(factory)
    with _deadlocks(isolated_engine) as deadlocks:
        async with factory() as grade, factory() as ender, factory() as observer:
            reached, release = _pause_follow(monkeypatch, grade)
            pid = await ender.scalar(sa.text("SELECT pg_backend_pid()"))
            grade.add(_grade(world, "extra", 0.25))

            async def end() -> None:
                """End the campaign through the production path and commit."""
                await end_campaign(ender, ADMIN, world.campaign.campaign_id)
                await ender.commit()

            await _cross(grade.commit, end, reached, release, observer, pid)
            assert not deadlocks, deadlocks
            await _settled(observer, world)


async def test_a_jobs_end_and_a_campaign_end_finish_without_deadlock(
    isolated_engine, monkeypatch
):
    """The job's end holds its row and ends in the campaign row, `end_campaign` holds
    the campaign row and ends in the job row: both commit."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    world = await _claimed_world(factory)
    with _deadlocks(isolated_engine) as deadlocks:
        async with factory() as finish, factory() as ender, factory() as observer:
            reached, release = _pause_follow(monkeypatch, finish)
            pid = await ender.scalar(sa.text("SELECT pg_backend_pid()"))

            async def end_job() -> None:
                """Succeed the job and grade its trial in one commit."""
                await finish.execute(
                    sa.update(JobSubmission)
                    .where(JobSubmission.job_id == world.j1.job_id)
                    .values(status=RunStatus.SUCCEEDED)
                )
                finish.add(_grade(world, "reward", 0.5))
                await finish.commit()

            async def end() -> None:
                """End the campaign through the production path and commit."""
                await end_campaign(ender, ADMIN, world.campaign.campaign_id)
                await ender.commit()

            await _cross(end_job, end, reached, release, observer, pid)
            assert not deadlocks, deadlocks
            await _settled(observer, world)


@pytest.mark.parametrize("writer", ["end", "drain"])
async def test_a_claim_expiry_and_a_campaign_writer_commit_without_deadlock(
    writer, isolated_engine, monkeypatch
):
    """Cross the writer between expiry's campaign, tile and recount locks."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    world = await _graded_world(factory)
    task = world.t2 if writer == "end" else world.t1
    campaign_id, task_id = world.campaign.campaign_id, task.task_id
    now = datetime.now(UTC)
    key = (CampaignTask.campaign_id == campaign_id, CampaignTask.task_id == task_id)
    tile = sa.select(CampaignTask).where(*key)
    claim = {
        **campaign_cells.open_cell(now),
        "state": "claimed",
        "contributor_user_id": OWNER,
        "contributor_ref": "second-contributor",
        "join_key": "expired-claim",
        "claimed_at": now - campaign_expiry.ABANDONED_AFTER - timedelta(seconds=1),
    }
    async with factory() as seed:
        if writer == "end":
            seed.add(
                CampaignTask(
                    campaign_id=campaign_id,
                    task_id=task_id,
                    ordinal=1,
                    task_name=task.name,
                    **claim,
                )
            )
        else:
            await seed.execute(
                sa.update(CampaignTask).where(*key).values(**claim, return_count=1)
            )
        await seed.commit()

    reached, release = asyncio.Event(), asyncio.Event()
    with _deadlocks(isolated_engine) as deadlocks:
        async with factory() as expiry, factory() as other, factory() as observer:
            pid = await other.scalar(sa.text("SELECT pg_backend_pid()"))
            execute = expiry.execute

            async def at_tile_lock(statement, *args, **kwargs):
                """Pause before the tile SELECT for end and after it for drain."""
                is_tile_lock = str(statement).startswith(
                    "SELECT campaign_tasks.task_id, campaign_tasks.join_key"
                )
                if is_tile_lock and writer == "end":
                    reached.set()
                    await release.wait()
                result = await execute(statement, *args, **kwargs)
                if is_tile_lock and writer == "drain":
                    reached.set()
                    await release.wait()
                return result

            monkeypatch.setattr(expiry, "execute", at_tile_lock)

            async def expire():
                """Expire the claim through its regular transaction."""
                await campaign_expiry.expire_due_campaigns(expiry, now)

            async def write():
                """Prove the next lock is free, then run the real competing writer."""
                async with factory() as probe:
                    if writer == "end":
                        await probe.execute(tile.with_for_update(nowait=True))
                    else:
                        await probe.execute(
                            sa.select(Campaign.campaign_id)
                            .where(Campaign.campaign_id == campaign_id)
                            .with_for_update(key_share=True, nowait=True)
                        )
                if writer == "end":
                    await end_campaign(other, ADMIN, campaign_id)
                else:
                    other.add(_grade(world, "extra", 0.25))
                await other.commit()

            await _cross(expire, write, reached, release, observer, pid)
            assert not deadlocks, deadlocks
            after = await observer.scalar(tile)
            if writer == "end":
                assert (after.state, after.claimed_at) == ("open", None)
                await _settled(observer, world)
            else:
                assert (after.state, after.group_id) == (
                    "finished",
                    world.group.group_id,
                )


async def test_start_expiry_waits_out_a_sweep_repairing_its_tile(
    isolated_engine, monkeypatch
):
    """A sweep can commit the tile repair while start expiry owns the campaign row."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    world = await _graded_world(factory)
    now = datetime.now(UTC)
    async with factory() as seed:
        starting = Campaign(
            custom_benchmark_id=world.campaign.custom_benchmark_id,
            started_by=OWNER,
            status="starting",
            setup={},
            harness="codex",
            harness_version="0.155.0",
            provider="openai",
            model="abandoned-start",
            task_total=2,
            created_at=now,
        )
        seed.add(starting)
        await seed.flush()
        campaign_id = starting.campaign_id
        seed.add(
            CampaignTask(
                campaign_id=campaign_id,
                task_id=world.t2.task_id,
                ordinal=1,
                task_name=world.t2.name,
                state="finished",
                contributor_user_id=OWNER,
                contributor_ref="carried",
                reward=0.5,
                finished_at=now,
            )
        )
        await seed.commit()
    reached, release = asyncio.Event(), asyncio.Event()
    free = campaign_reconcile._free_abandoned

    async def after_tile_repair(session, cutoff):
        """Pause after the real repair locks the orphaned carry."""
        touched = await free(session, cutoff)
        assert campaign_id in touched
        reached.set()
        await release.wait()
        return touched

    monkeypatch.setattr(campaign_reconcile, "_free_abandoned", after_tile_repair)
    with _deadlocks(isolated_engine) as deadlocks:
        async with factory() as sweep, factory() as expiry, factory() as observer:
            pid = await expiry.scalar(sa.text("SELECT pg_backend_pid()"))

            async def expire():
                """Deliver the deadline after the sweep's earlier cutoff."""
                await campaign_expiry.expire_due_campaigns(
                    expiry, now + campaign_expiry.ABANDONED_AFTER
                )

            await _cross(
                lambda: campaign_reconcile.reconcile_campaigns(sweep),
                expire,
                reached,
                release,
                observer,
                pid,
            )
            assert not deadlocks, deadlocks
            assert await observer.get(Campaign, campaign_id) is None


@pytest.mark.parametrize(
    ("intruder", "status"),
    [("campaign_end", "open"), ("pinned_follow", "ended")],
)
async def test_a_task_change_carry_follow_and_a_locking_writer_finish_without_deadlock(
    intruder, status, isolated_engine, monkeypatch
):
    """A task change follows its carried tile with no job, paused after its tile lock;
    an open campaign's end or an ended one's pinned follow crossing it there commits."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    world = await _graded_world(factory)
    keys = (
        CampaignTask.campaign_id == world.campaign.campaign_id,
        CampaignTask.task_id == world.t1.task_id,
    )
    async with factory() as seed:
        if status == "ended":
            await seed.execute(
                sa.update(Campaign)
                .where(Campaign.campaign_id == world.campaign.campaign_id)
                .values(status="ended", ended_at=datetime.now(UTC))
            )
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
    reached, release = asyncio.Event(), asyncio.Event()
    follow, execute, inside = campaign_cells.follow_jobs, AsyncSession.execute, [False]
    with _deadlocks(isolated_engine) as deadlocks:
        async with factory() as hide, factory() as ender, factory() as observer:

            async def traced(session, *args, **named):
                """Mark the task change's follow, which takes both its locks."""
                inside[0] = inside[0] or session is hide
                try:
                    return await follow(session, *args, **named)
                finally:
                    inside[0] = inside[0] and session is not hide

            async def paused(self, statement, *args, **named):
                """Pause the task change once its follow has locked its tile."""
                result = await execute(self, statement, *args, **named)
                froms: list = getattr(statement, "get_final_froms", list)()
                if (
                    self is hide
                    and inside[0]
                    and not reached.is_set()
                    and getattr(statement, "_for_update_arg", None) is not None
                    and "campaign_tasks" in {t.name for t in froms}
                ):
                    reached.set()
                    await release.wait()
                return result

            monkeypatch.setattr(campaign_cells, "follow_jobs", traced)
            monkeypatch.setattr(AsyncSession, "execute", paused)
            pid = await ender.scalar(sa.text("SELECT pg_backend_pid()"))

            async def private() -> None:
                """Make the carried trial's task private, as its author does."""
                await hide.execute(
                    sa.update(Task)
                    .where(Task.task_id == world.t1.task_id)
                    .values(visibility=TaskVisibility.PRIVATE)
                )
                await hide.commit()

            async def end() -> None:
                """End the campaign, or follow its job with it pinned, and commit."""
                if intruder == "campaign_end":
                    await end_campaign(ender, ADMIN, world.campaign.campaign_id)
                else:
                    # A deferred drain's follow: its campaign FOR UPDATE, then the tile.
                    await follow(ender, [world.j1.job_id], [world.campaign.campaign_id])
                await ender.commit()

            await _cross(private, end, reached, release, observer, pid)
            assert not deadlocks, deadlocks
            if intruder == "campaign_end":
                await _settled(observer, world)
                reopened = await observer.scalar(
                    sa.select(CampaignTask)
                    .where(*keys)
                    .execution_options(populate_existing=True)
                )
                assert reopened is not None
                assert (reopened.state, reopened.trial_id) == ("open", None)


async def test_a_task_change_commit_reopens_its_carried_tile_with_no_sweep(
    isolated_engine,
):
    """Hiding the task a carried trial ran on reopens its tile in the hide's own real
    commit: no harness drain, sweep or other writer runs."""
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
    async with factory() as hide:
        await hide.execute(
            sa.update(Task)
            .where(Task.task_id == world.t1.task_id)
            .values(visibility=TaskVisibility.PRIVATE)
        )
        await hide.commit()
    async with factory() as observer:
        tile = await observer.scalar(sa.select(CampaignTask).where(*keys))
        assert tile is not None
        assert (tile.state, tile.trial_id) == ("open", None)


async def test_a_carry_follow_and_a_repoint_over_ended_and_live_campaigns_finish(
    isolated_engine, monkeypatch
):
    """A task change whose carries sit on a live and an ended campaign pauses after its
    first campaign lock; a repoint's follow locking both FOR UPDATE crosses it there."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    world = await _graded_world(factory)
    live = world.campaign.campaign_id
    # Sorted below the live one, so the repoint takes it first.
    ended = UUID(int=live.int - 1)
    carried = dict(
        state="finished",
        group_id=None,
        claimed_at=None,
        job_id=world.j1.job_id,
        trial_id=world.tr.trial_id,
    )
    async with factory() as seed:
        campaign = await seed.get_one(Campaign, live)
        tile = await seed.scalar(
            sa.select(CampaignTask).where(
                CampaignTask.campaign_id == live,
                CampaignTask.task_id == world.t1.task_id,
            )
        )
        assert tile is not None
        for key, value in carried.items():
            setattr(tile, key, value)
        seed.add(
            _copy(
                campaign,
                campaign_id=ended,
                model="ended-copy",
                status="ended",
                ended_at=datetime.now(UTC),
            )
        )
        await seed.flush()
        seed.add(_copy(tile, campaign_id=ended, **carried))
        await seed.commit()
    reached, release = asyncio.Event(), asyncio.Event()
    follow, execute, inside = campaign_cells.follow_jobs, AsyncSession.execute, [False]
    with _deadlocks(isolated_engine) as deadlocks:
        async with factory() as hide, factory() as ender, factory() as observer:

            async def traced(session, *args, **named):
                """Mark the task change's follow, which takes the campaign locks."""
                inside[0] = inside[0] or session is hide
                try:
                    return await follow(session, *args, **named)
                finally:
                    inside[0] = inside[0] and session is not hide

            async def paused(self, statement, *args, **named):
                """Pause the task change once its follow has locked a campaign."""
                result = await execute(self, statement, *args, **named)
                froms: list = getattr(statement, "get_final_froms", list)()
                if (
                    self is hide
                    and inside[0]
                    and not reached.is_set()
                    and getattr(statement, "_for_update_arg", None) is not None
                    and "campaigns" in {t.name for t in froms}
                ):
                    reached.set()
                    await release.wait()
                return result

            monkeypatch.setattr(campaign_cells, "follow_jobs", traced)
            monkeypatch.setattr(AsyncSession, "execute", paused)
            pid = await ender.scalar(sa.text("SELECT pg_backend_pid()"))

            async def private() -> None:
                """Make the carried trial's task private, as its author does."""
                await hide.execute(
                    sa.update(Task)
                    .where(Task.task_id == world.t1.task_id)
                    .values(visibility=TaskVisibility.PRIVATE)
                )
                await hide.commit()

            async def repoint() -> None:
                """A repoint's follow: its job's campaigns and pinned one FOR UPDATE."""
                await follow(ender, [world.j1.job_id], [live])
                await ender.commit()

            await _cross(private, repoint, reached, release, observer, pid)
            assert not deadlocks, deadlocks


@pytest.mark.parametrize("holder", ["join", "sweep"])
async def test_a_restore_of_a_returned_tile_and_a_follow_of_it_finish(
    isolated_engine, monkeypatch, holder
):
    """A join or sweep key-shares the campaign, locks a returned tile, then recounts; a
    score's follow of that tile crossing it between tile lock and recount commits."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    world = await _graded_world(factory)
    campaign_id = world.campaign.campaign_id
    async with factory() as seed:
        # Scored by the campaign's own group, then returned: the join restores it.
        await seed.execute(
            sa.update(CampaignTask)
            .where(
                CampaignTask.campaign_id == campaign_id,
                CampaignTask.task_id == world.t1.task_id,
            )
            .values(
                state="open",
                return_count=1,
                contributor_user_id=None,
                contributor_ref=None,
                contributor_label=None,
                group_id=None,
                job_id=None,
                trial_id=None,
                reward=None,
                claimed_at=None,
                finished_at=None,
            )
        )
        await seed.commit()
    reached, release = asyncio.Event(), asyncio.Event()
    # The join imported its own name; the sweep's restore calls campaign_cells' one.
    module = campaigns if holder == "join" else campaign_cells
    adopt = module.adopt_returned_locked
    join = SimpleNamespace(
        campaign_id=campaign_id, only=None, from_ordinal=0, to_ordinal=10, key="k"
    )
    with _deadlocks(isolated_engine) as deadlocks:
        async with factory() as joiner, factory() as scorer, factory() as observer:
            pid = await scorer.scalar(sa.text("SELECT pg_backend_pid()"))

            async def paused(session, tiles, now):
                """Wait holding the restorer's key share and tile lock, then restore."""
                if session is joiner and not reached.is_set():
                    reached.set()
                    await release.wait()
                return await adopt(session, tiles, now)

            monkeypatch.setattr(module, "adopt_returned_locked", paused)

            async def restore() -> None:
                """A join's entry or a sweep pass: hold, restore, recount."""
                if holder == "join":
                    await campaigns._hold_open(joiner, join)
                    await campaigns._preclaim_returned(joiner, join, ADMIN)
                else:
                    await campaign_reconcile.reconcile_campaigns(joiner)
                await joiner.commit()

            async def follow() -> None:
                """A score commit's follow of the job that scored the tile."""
                await campaign_cells.follow_jobs(scorer, [world.j1.job_id])
                await scorer.commit()

            await _cross(restore, follow, reached, release, observer, pid)
            assert not deadlocks, deadlocks
        async with factory() as check:
            state = await check.scalar(
                sa.select(CampaignTask.state).where(
                    CampaignTask.campaign_id == campaign_id,
                    CampaignTask.task_id == world.t1.task_id,
                )
            )
        assert state == "finished"


async def test_a_repoint_follows_the_tile_of_a_score_it_projects(
    isolated_engine, monkeypatch
):
    """A grade still queued for the moved family projects inside the repoint, and its
    job's tile and comparisons follow it there."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    world = await _claimed_world(factory)
    tile = sa.select(CampaignTask.state).where(
        CampaignTask.campaign_id == world.campaign.campaign_id,
        CampaignTask.task_id == world.t1.task_id,
    )
    # A raw commit skips the session's projector, so the grade stays queued.
    async with isolated_engine.begin() as raw:
        await raw.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id == world.j1.job_id)
            .values(status=RunStatus.SUCCEEDED)
        )
        await raw.execute(
            sa.insert(TrialReward).values(
                trial_id=world.tr.trial_id,
                dimension="reward",
                value=0.5,
                status=RewardStatus.SCORED,
            )
        )
    async with factory() as observer:
        assert await observer.scalar(tile) == "claimed"
        assert await observer.scalar(
            sa.select(sa.func.count()).where(
                ScoreRefreshQueue.task_name == world.t1.name
            )
        )
    seen: list[set[UUID]] = []
    original = comparison_verdicts.follow_comparisons

    async def watched(session, job_ids):
        """Record the jobs the repoint hands its comparison step, then follow them."""
        seen.append(set(job_ids))
        await original(session, job_ids)

    monkeypatch.setattr(comparison_verdicts, "follow_comparisons", watched)
    async with factory() as fork:
        old = await fork.get_one(Task, world.t1.task_id)
        new = Task(
            org=old.org,
            name=old.name,
            version=old.version + 1,
            digest=_digest(f"new-{uuid4()}"),
            archive_digest=_digest(f"archive-{uuid4()}"),
            contributor_id=OWNER,
            title="Updated task",
        )
        fork.add(new)
        await repoint_members(
            fork, Principal(user_id=OWNER, role=Role.CONTRIBUTOR), old, new
        )
        await fork.commit()
    async with factory() as observer:
        assert await observer.scalar(tile) == "finished"
    assert seen == [{world.j1.job_id}]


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


async def test_a_drain_skipping_a_family_and_a_grade_finish_without_deadlock(
    isolated_engine, monkeypatch
):
    """The drain marks the board for a family it skips, then waits for a graded family's
    lock; the grade holds that lock and ends in the board's mark: both commit."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    world = await _skip_world(factory)
    reached, release = asyncio.Event(), asyncio.Event()
    original = score_projection.compute_family

    async def paused(session, org, name, jobs=None):
        """Hold the grade after its projection took the graded family's lock."""
        if session is grade and (org, name) == world.family:
            reached.set()
            await release.wait()
        return await original(session, org, name, jobs)

    monkeypatch.setattr(score_projection, "compute_family", paused)
    with _deadlocks(isolated_engine) as deadlocks:
        async with factory() as grade, factory() as drainer, factory() as observer:
            pid = await drainer.scalar(sa.text("SELECT pg_backend_pid()"))
            grade.add(_grade(world, "reward", 0.5))

            async def drain() -> None:
                """Drain every queued family as an inline drain does, and commit."""
                rows = (
                    await drainer.execute(sa.select(*score_projection.QUEUE_COLUMNS))
                ).all()
                await score_projection.drain(drainer, rows)
                await drainer.commit()

            await _cross(grade.commit, drain, reached, release, observer, pid)
            assert not deadlocks, deadlocks
            left = await observer.scalar(
                sa.select(sa.func.count(ScoreRefreshQueue.queue_id))
            )
            assert left == 0
            assert (await marks_of(observer, [world.board_id])).get(world.board_id)


@pytest.mark.parametrize(
    ("later", "earlier"),
    [("marks", "families"), ("campaigns", "owners"), ("issues", "campaigns")],
)
async def test_an_earlier_lock_stage_asked_after_a_later_one_raises_naming_both(
    isolated_engine, later, earlier
):
    """A transaction that began *later* and then asks *earlier* raises, naming both."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    async with factory() as session, session.begin():
        reach(session, later, "first")
        with pytest.raises(LockOrderError, match=rf"'{earlier}'.*'{later}'"):
            reach(session, earlier, "second")


async def test_a_released_savepoints_lock_still_counts_to_the_outer_commit(
    isolated_engine,
):
    """A released savepoint's locks stay held to the commit, so its stage still orders
    what comes after it and the same lock is not asked again."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    async with factory() as session, session.begin():
        async with session.begin_nested():
            reach(session, "marks", "first")
        assert reach(session, "marks", "first") is False
        with pytest.raises(LockOrderError, match=r"'families'.*'marks'"):
            reach(session, "families", "second")


async def test_an_open_savepoints_lock_is_held_after_a_child_records_a_later_stage(
    isolated_engine,
):
    """A lock an open savepoint holds is not asked again, and does not raise once a
    released child savepoint has begun a later stage."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    async with factory() as session, session.begin(), session.begin_nested():
        reach(session, "families", "first")
        async with session.begin_nested():
            reach(session, "marks", "second")
        assert reach(session, "families", "first") is False


async def test_a_rolled_back_savepoints_lock_is_forgotten_and_asked_again(
    isolated_engine,
):
    """A rollback to a savepoint releases its locks, so its stage orders nothing and
    the same lock is asked again."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    async with factory() as session, session.begin():
        nested = await session.begin_nested()
        reach(session, "marks", "first")
        await nested.rollback()
        assert reach(session, "families", "second") is True
        assert reach(session, "marks", "first") is True


async def test_marks_then_a_drain_in_one_transaction_raises_naming_both(
    isolated_engine,
):
    """With no harness boundary, a transaction that marked boards cannot then project
    a family: the drain's family lock is an earlier stage than the marks."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    async with factory() as session:
        session.add(ScoreRefreshQueue(task_org="seal", task_name="guard"))
        await session.flush()
        await mark_boards(session, [])
        rows = (await session.execute(sa.select(*score_projection.QUEUE_COLUMNS))).all()
        with pytest.raises(LockOrderError, match=r"'families'.*'marks'"):
            await score_projection.drain(session, rows)


async def test_an_owner_that_lands_while_owners_are_locked_is_locked_before_any_mark(
    session, users, monkeypatch
):
    """A benchmark that holds the family only after the first owner read is locked by
    the re-read, so no mark asks for a new owner lock."""
    _first, [task] = await _benchmark(session, 1)
    family = {(task.org, task.name)}
    real = analyze_stats.lock_owners
    landed: list[UUID] = []

    async def landing(held, owners):
        """Take the locks, then land a second benchmark holding the family."""
        await real(held, owners)
        if landed:
            return
        second = CustomBenchmark(
            owner_id=OWNER,
            name=f"late-{uuid4().hex}",
            domain_keys=["software_computing"],
            capability_keys=["coding_software_maintenance"],
            taxonomy_version="v1",
        )
        held.add(second)
        await held.flush()
        held.add(
            CustomBenchmarkTask(
                benchmark_id=second.benchmark_id,
                ordinal=0,
                task_id=task.task_id,
                task_digest=task.digest,
            )
        )
        await held.flush()
        landed.append(second.benchmark_id)

    monkeypatch.setattr(analyze_stats, "lock_owners", landing)
    await analyze_stats.lock_family_owners(session, family)
    reach(session, "marks", "board")

    await analyze_stats.mark_family_boards(session, family)

    # The savepoint that held the late row rolled back, so its lock is the proof.
    locked = {key for _, key, _ in session.sync_session.info[_LOCKS]}
    assert f"analyze-judge:{landed[0]}" in locked


async def _held(engine, key: str) -> bool:
    """Whether a transaction other than the caller's holds the advisory lock *key*."""
    async with engine.begin() as probe:
        free = await probe.scalar(
            sa.select(sa.func.pg_try_advisory_xact_lock(sa.func.hashtext(key)))
        )
    return not free


async def test_a_lower_owner_found_by_the_reread_is_locked_in_order_with_the_first(
    isolated_engine, monkeypatch
):
    """An owner the re-read finds below one already locked restarts the locks, so
    nothing holds the higher while it waits."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    async with factory() as seed:
        seed.add(User(user_id=OWNER, role=Role.CONTRIBUTOR))
        await seed.flush()
        high, [task] = await _benchmark(seed, 1)
        await seed.commit()
    low = uuid4()
    while str(low) >= str(high.benchmark_id):
        low = uuid4()
    real = analyze_stats.lock_owners
    landed: list[asyncio.Task] = []

    async with factory() as holder, factory() as writer, factory() as observer:
        writer_pid = await writer.scalar(sa.text("SELECT pg_backend_pid()"))

        async def write() -> None:
            """Lock both benchmarks as a board mark does, the lower first."""
            await real(writer, {low, high.benchmark_id})
            await writer.commit()

        async def landing(held, owners):
            """Take the locks, then commit a lower benchmark holding the family and
            start a writer that locks it and waits on the higher."""
            await real(held, owners)
            if landed:
                return
            async with factory() as late:
                late.add(
                    CustomBenchmark(
                        benchmark_id=low,
                        owner_id=OWNER,
                        name=f"late-{uuid4().hex}",
                        domain_keys=["software_computing"],
                        capability_keys=["coding_software_maintenance"],
                        taxonomy_version="v1",
                    )
                )
                await late.flush()
                late.add(
                    CustomBenchmarkTask(
                        benchmark_id=low,
                        ordinal=0,
                        task_id=task.task_id,
                        task_digest=task.digest,
                    )
                )
                await late.commit()
            landed.append(asyncio.create_task(write()))
            await _wait_locked(observer, writer_pid, landed[0])

        monkeypatch.setattr(analyze_stats, "lock_owners", landing)
        with _deadlocks(isolated_engine) as deadlocks:
            await asyncio.wait_for(
                analyze_stats.lock_family_owners(holder, {(task.org, task.name)}), 30
            )
            assert not deadlocks, deadlocks
            # The writer finishes only once the restart freed the higher lock, so after
            # it only the holder can still hold either.
            await asyncio.wait_for(landed[0], 30)
            for owner in (low, high.benchmark_id):
                assert await _held(isolated_engine, f"analyze-judge:{owner}")
            await holder.rollback()


async def test_a_planned_owner_is_locked_when_no_board_holds_the_family(
    isolated_engine,
):
    """A family nobody holds still takes the owners a path planned, as a removal plans
    the owners it just dropped from the family."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    planned = uuid4()
    async with factory() as session:
        session.info[PLAN_OWNERS] = {planned}
        await analyze_stats.lock_family_owners(session, {("nobody", uuid4().hex)})
        assert await _held(isolated_engine, f"analyze-judge:{planned}")
        await session.rollback()


async def test_publishing_a_one_task_dataset_projects_its_family_before_the_marks(
    isolated_engine, tmp_path
):
    """The publish inserts its task, which queues one family, then marks the dataset's
    boards; the commit must find that family projected, not drain it after the marks."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    async with factory() as seed:
        seed.add(User(user_id="publisher", role=Role.ADMIN, display_name="Publisher"))
        await seed.commit()
    fixture = write_unique_fixture(tmp_path / "dataset", uuid4().hex[:12])
    publisher = PostgresDatasetPublisher(
        principal=admin_principal("publisher"),
        storage=valid_storage(),
        session_scope=committed_session_scope(isolated_engine),
        allow_legacy_unclassified=True,
    )
    report = await publisher.publish(await validated_import(fixture, tmp_path / "keep"))
    assert report.status == "accepted"
    async with factory() as observer:
        assert (
            await observer.scalar(sa.select(sa.func.count(ScoreRefreshQueue.queue_id)))
            == 0
        )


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


async def test_a_publish_whose_drain_follows_a_campaign_marks_its_boards_first(
    isolated_engine, tmp_path, monkeypatch
):
    """A publish drains its families' queued jobs, and one can be a campaign tile's run
    (a RandomBench fork's); the dataset's board marks must come before that campaign."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    world = await _claimed_world(factory)
    await _succeed_j1(factory, world)
    async with factory() as seed:
        seed.add(User(user_id="publisher", role=Role.ADMIN, display_name="Publisher"))
        await seed.commit()
    original = harbor_dataset_publish.mark_dataset_round_registry

    def grading(session, dataset_id) -> None:
        """Grade `j1` in the publish's own transaction, then mark as publish does."""
        session.add(_grade(world, "reward", 0.5))
        original(session, dataset_id)

    monkeypatch.setattr(harbor_dataset_publish, "mark_dataset_round_registry", grading)
    marked: list[bool] = []
    mark_boards_of = harbor_dataset_publish.mark_dataset_boards

    async def marking(session, dataset_id) -> None:
        """Record whether the marked id is a published dataset, then mark its boards."""
        publication = await session.get(CanonicalDatasetPublication, dataset_id)
        marked.append(publication is not None)
        await mark_boards_of(session, dataset_id)

    monkeypatch.setattr(harbor_dataset_publish, "mark_dataset_boards", marking)
    fixture = write_unique_fixture(tmp_path / "dataset", uuid4().hex[:12])
    publisher = PostgresDatasetPublisher(
        principal=admin_principal("publisher"),
        storage=valid_storage(),
        session_scope=committed_session_scope(isolated_engine),
        allow_legacy_unclassified=True,
    )
    # The order is checked in-transaction: `lock_order.reach` raises on marks after
    # campaigns, so the old order fails here without a competing lock holder.
    report = await publisher.publish(await validated_import(fixture, tmp_path / "keep"))
    assert report.status == "accepted"
    # Claimed until the publish's deferred follow moved it, after the board marks.
    assert await _tile_state(factory, world) == "finished"
    # The deferred marks ran once, on the dataset this publish wrote.
    assert marked == [True]


async def test_a_removal_whose_drain_follows_a_campaign_marks_its_boards_first(
    isolated_engine, monkeypatch
):
    """A version removal projects its queued families before it marks the benchmarks
    that held the version; a campaign tile's run among them is followed after."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    world = await _claimed_world(factory)
    await _succeed_j1(factory, world)
    compared: list[set[UUID]] = []
    original = comparison_verdicts.follow_comparisons

    async def follow(session, job_ids) -> None:
        """Record the jobs the deferred comparison step is given, then follow them."""
        compared.append(set(job_ids))
        await original(session, job_ids)

    monkeypatch.setattr(comparison_verdicts, "follow_comparisons", follow)
    async with factory() as session:
        benchmark = await session.get_one(CustomBenchmark, world.groupless.benchmark_id)
        session.add(_grade(world, "reward", 0.5))
        family = (world.t3.org, world.t3.name)
        await mark_removed(session, [([benchmark], world.t3.task_id, family)])
        await session.commit()
    assert await _tile_state(factory, world) == "finished"
    # The comparison step sees the graded job too, so a compared run's verdict follows.
    assert any(world.j1.job_id in jobs for jobs in compared), compared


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


async def test_a_join_holds_its_launch_families_before_its_campaign_key_share(
    client, api_app, isolated_engine, monkeypatch, fake_catalogs
):
    """An end takes families, then the campaign row FOR UPDATE, so a join's launch must
    take the families its jobs queued before it key-share locks that row."""
    _, started, joiner, tasks = await _filling_community(
        client, api_app, isolated_engine, monkeypatch, fake_catalogs
    )
    families_held: list[int] = []
    original = campaigns._hold_open

    async def watched(session, join):
        """Take the key share, then count the join's family locks held with it."""
        await original(session, join)
        families_held.append(
            await session.scalar(
                sa.text(
                    "SELECT count(*) FROM pg_locks l, tasks t "
                    "WHERE l.locktype = 'advisory' AND l.pid = pg_backend_pid() "
                    "AND t.task_id = ANY(CAST(:ids AS uuid[])) "
                    "AND l.objid::bigint = (hashtext('score:' || t.org || '/' "
                    "|| t.name)::bigint & 4294967295)"
                ),
                {"ids": tasks[1:]},
            )
        )

    monkeypatch.setattr(campaigns, "_hold_open", watched)
    joined = await _join(client, started, joiner)
    assert joined.status_code == 202, joined.text
    # The claim's hold comes first, with no family queued; the launch's hold is last.
    assert families_held[-1] == 2, families_held


async def test_an_end_waits_out_a_join_and_is_refused_once_the_join_filled_the_campaign(
    client, api_app, isolated_engine, monkeypatch, fake_catalogs
):
    """The starter's end passed its filling check before a join filled the campaign; it
    must wait for that join and then be refused, not end the campaign under its bind."""
    factory, started, joiner, _ = await _filling_community(
        client, api_app, isolated_engine, monkeypatch, fake_catalogs
    )
    arrived, release = _hold_the_join(monkeypatch)
    join = asyncio.create_task(_join(client, started, joiner))
    await asyncio.wait_for(arrived.wait(), 60)
    end = asyncio.create_task(
        client.post(f"/campaigns/{started['campaign_id']}/end", headers=as_user(USER))
    )
    async with factory() as observer:
        try:
            await _waits_on_a_lock(observer, end)
        finally:
            release.set()
            joined, ended = await asyncio.wait_for(
                asyncio.gather(join, end, return_exceptions=True), 120
            )
    assert not isinstance(joined, BaseException) and joined.status_code == 202, joined
    assert not isinstance(ended, BaseException) and ended.status_code == 403, ended
    async with factory() as check:
        campaign = await check.get(Campaign, UUID(started["campaign_id"]))
    assert campaign is not None and campaign.status == "open"
