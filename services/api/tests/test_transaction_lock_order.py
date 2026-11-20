"""Transactions that cross a campaign, a watched run's turn and a job row finish."""

import asyncio
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_benchmark_sharing_authoring_locks import _wait_locked
from test_custom_benchmark_rounds_api import OWNER, _benchmark, _group, _trial
from test_live_run_group_retry_writes import _retry_group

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
from ge_api.leaderboard_model_schemas import LeaderboardModelGroupDefinition
from ge_api.services import campaign_cells, score_projection
from ge_api.services.analyze_parts import marks_of
from ge_api.services.campaigns import end_campaign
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

    async def paused(session, job_ids):
        """Wait where the drain holds its turn and marks, then recount."""
        if session is holder:
            reached.set()
            await release.wait()
        await original(session, job_ids)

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
    """Require the campaign ended and the grade projected, whichever commit was first."""
    campaign = await observer.get_one(Campaign, world.campaign.campaign_id)
    outcome = await observer.scalar(
        sa.select(TrialOutcome)
        .where(TrialOutcome.trial_id == world.tr.trial_id)
        .execution_options(populate_existing=True)
    )
    assert campaign.status == "ended"
    assert outcome is not None and outcome.score_reward == 0.5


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
