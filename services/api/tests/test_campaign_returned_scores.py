"""Returned-score reuse across claim locks, bind fences, and score commits."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest
import sqlalchemy as sa
from run_groups_api_support import USER
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.util import await_only
from test_campaign_cells import (
    FINISHED,
    _campaign,
    _cells,
    _fresh_campaign,
    _grading,
    _land,
    _plain_job,
    _trial,
)
from test_campaign_reconcile import _dataset_id, _hand_back, _stray_claim
from test_campaigns_api import ADMIN, _bench, _other_run, _range, _start
from test_round_completion_api import OTHER
from test_transaction_lock_order import _cross, _deadlocks, _waits_on_a_lock

from ge_api.db import session as db_session
from ge_api.db.tables import (
    Campaign,
    CampaignFollowAsk,
    CampaignTask,
    CanonicalDatasetTask,
    Contributor,
    JobSubmission,
    RunGroup,
    RunGroupAttemptCurrentExecution,
    RunGroupAttemptExecution,
    RunGroupAttemptSlot,
    RunGroupJob,
    Trial,
    User,
    UserCapability,
)
from ge_api.db.tables.catalog import EnvironmentImage
from ge_api.deps import get_session
from ge_api.routers import campaigns as campaigns_router
from ge_api.services import (
    campaign_cells,
    campaign_reconcile,
    campaigns,
    score_projection,
)
from ge_api.services.campaign_reconcile import ABANDONED_AFTER, reconcile_campaigns
from ge_api.services.lock_order import LockOrderError, reach
from ge_api.services.run_group_settlement import awaiting_automatic_retry
from ge_api.testing import as_user, drain_score_queue
from ge_core.harbor.scaffold import DEFAULT_AGENT_IMAGE, DEFAULT_VERIFIER_IMAGE
from ge_core.models.catalog import ImageDigestSource, ImageOrigin
from ge_core.models.sandbox_images import CENTRAL_REPOSITORY
from ge_core.models.user import Capability, ContributorStatus
from ge_core.ports.identity import Role
from ge_core.ports.runner import RunStatus


async def _committed_sessions(
    api_app, isolated_engine, monkeypatch
) -> async_sessionmaker[AsyncSession]:
    """Wire `api_app` onto committed `isolated_engine` sessions with base fixtures."""
    factory = async_sessionmaker(
        isolated_engine,
        expire_on_commit=False,
        autoflush=db_session.SESSION_AUTOFLUSH,
    )
    monkeypatch.delitem(api_app.dependency_overrides, get_session)
    monkeypatch.setattr(api_app.state, "sessionmaker", factory, raising=False)
    async with factory() as setup:
        setup.add_all(
            [
                User(
                    user_id=USER,
                    role=Role.CONTRIBUTOR,
                    display_name="Dev Contributor",
                ),
                User(
                    user_id=OTHER,
                    role=Role.CONTRIBUTOR,
                    display_name="Dev Reviewer",
                ),
                User(user_id=ADMIN, role=Role.ADMIN, display_name="Dev Admin"),
            ]
        )
        await setup.flush()
        setup.add(UserCapability(user_id=OTHER, capability=Capability.CAN_REVIEW))
        setup.add_all(
            [
                Contributor(
                    user_id=USER,
                    handle="dev-contributor",
                    status=ContributorStatus.ACTIVE,
                ),
                Contributor(
                    user_id=OTHER,
                    handle="dev-reviewer",
                    status=ContributorStatus.CORE,
                ),
            ]
        )
        for index, reference in enumerate(
            ("python:3.12-slim", DEFAULT_AGENT_IMAGE, DEFAULT_VERIFIER_IMAGE)
        ):
            name, tag = reference.rsplit(":", 1)
            setup.add(
                EnvironmentImage(
                    reference=reference,
                    repository=f"{CENTRAL_REPOSITORY}/{name.rsplit('/', 1)[-1]}",
                    tag=tag,
                    registry_host=CENTRAL_REPOSITORY.split("/", 1)[0],
                    resolved_digest="sha256:" + str(5 + index) * 64,
                    digest_source=ImageDigestSource.REGISTRY_DIGEST,
                    image_origin=ImageOrigin.PLATFORM,
                )
            )
        await setup.commit()
    return factory


async def test_join_waits_on_returned_tile_lock_and_reads_fresh_committed_score(
    client, api_app, isolated_engine, fake_catalogs, monkeypatch
) -> None:
    """A join waiting on an uncommitted returned-tile row lock re-reads scores in a
    fresh post-lock statement, restoring the tile and charging only open work."""
    sessions = await _committed_sessions(api_app, isolated_engine, monkeypatch)
    async with sessions() as setup:
        dataset_id, run = await _bench(client, setup, fake_catalogs, count=3)
        await setup.commit()
    started = await _start(client, dataset_id, run, last=1)
    async with sessions() as setup:
        await setup.execute(
            sa.update(Campaign)
            .where(Campaign.campaign_id == UUID(started["campaign_id"]))
            .values(status="open", fired_at=sa.func.now())
        )
        await setup.commit()
        cells = await _cells(setup, started["campaign_id"])
        first_job_id = cells[0].job_id
        first_task_id = cells[0].task_id
        await _hand_back(setup, started, ordinal=0, last_failure="failed")
        join_run = await _other_run(client, setup, run)
        await setup.commit()

    join_waiting = asyncio.Event()

    async with sessions() as writer:
        await campaign_cells.hold_campaigns(writer, {UUID(started["campaign_id"])})
        await writer.execute(
            sa.select(CampaignTask.task_id)
            .where(
                CampaignTask.campaign_id == UUID(started["campaign_id"]),
                CampaignTask.task_id == first_task_id,
            )
            .with_for_update()
        )
        job_row = await writer.get(JobSubmission, first_job_id)
        assert job_row is not None
        # Bypass follow_jobs so the writer leaves tile 0 open; _preclaim_returned
        # waits on the writer's row lock, then reads the committed score afresh.
        with monkeypatch.context() as patch:
            patch.setattr(
                campaign_cells,
                "follow_jobs",
                lambda *_a, **_k: asyncio.sleep(0, result=set()),
            )
            trial = await _trial(writer, job_row, reward=0.8, configured=False)
            await drain_score_queue(writer, rebuild=False)

        join_task: asyncio.Task[object] | None = None

        def on_sql(_conn: object, _cursor: object, sql: str, *_rest: object) -> None:
            """Signal when the join sends its `FOR UPDATE OF campaign_tasks`; the app
            runs in a middleware task, and the writer sends nothing until its commit."""
            if join_task is not None and "FOR UPDATE OF CAMPAIGN_TASKS" in sql.upper():
                join_waiting.set()

        sa.event.listen(isolated_engine.sync_engine, "before_cursor_execute", on_sql)
        try:
            join_task = asyncio.create_task(
                client.post(
                    f"/campaigns/{started['campaign_id']}/joins",
                    json=_range(join_run, 0, 2, "wait-key"),
                    headers=as_user(OTHER),
                )
            )
            await asyncio.wait_for(join_waiting.wait(), timeout=5.0)
            async with sessions() as observer:
                await _waits_on_a_lock(observer, join_task)
            assert not join_task.done()
            await writer.commit()
            response = await asyncio.wait_for(join_task, timeout=10.0)
        finally:
            sa.event.remove(
                isolated_engine.sync_engine, "before_cursor_execute", on_sql
            )

    assert response.status_code == 202, response.text
    joined = response.json()
    assert (joined["claimed"], joined["last_ordinal"]) == (1, 2)
    async with sessions() as check:
        [first, second, third] = await _cells(check, started["campaign_id"])
        assert (first.state, first.reward) == ("finished", 0.8)
        assert (first.trial_id, first.job_id) == (trial.trial_id, first_job_id)
        assert first.group_id == UUID(started["group_id"])
        assert (first.contributor_user_id, first.contributor_ref) == (
            USER,
            second.contributor_ref,
        )
        assert (first.last_failure, first.return_count) == ("not_comparable", 1)
        assert third.group_id == UUID(joined["group_id"])
        charged = list(
            await check.scalars(
                sa.select(RunGroupJob.task_id).where(
                    RunGroupJob.group_id == UUID(joined["group_id"])
                )
            )
        )
        assert charged == [third.task_id]
        campaign = await _fresh_campaign(check, started)
        assert (campaign.finished_count, campaign.claimed_count) == (1, 2)


async def test_late_score_at_bind_fence_rolls_back_paid_launch_and_replays_join_key(
    client, api_app, isolated_engine, fake_catalogs, monkeypatch
) -> None:
    """A late score during launch rolls back uncommitted jobs without dispatch, restores
    the tile, and lets a replay of the same join key launch remaining open work."""
    sessions = await _committed_sessions(api_app, isolated_engine, monkeypatch)
    async with sessions() as setup:
        dataset_id, run = await _bench(client, setup, fake_catalogs, count=3)
        await setup.commit()
    started = await _start(client, dataset_id, run, last=1)
    async with sessions() as setup:
        await setup.execute(
            sa.update(Campaign)
            .where(Campaign.campaign_id == UUID(started["campaign_id"]))
            .values(status="open", fired_at=sa.func.now())
        )
        await setup.commit()
        cells = await _cells(setup, started["campaign_id"])
        first_job_id = cells[0].job_id
        await _hand_back(setup, started, ordinal=0, last_failure="failed")
        join_run = await _other_run(client, setup, run)
        await setup.commit()

    dispatched = 0

    async def count_wake() -> None:
        """Count dispatcher wakes emitted by outer commits."""
        nonlocal dispatched
        dispatched += 1

    db_session.set_dispatcher_waker(count_wake)
    real_submit = campaigns_router.submit_group
    landed_trial_id: UUID | None = None

    async def submit_then_score(*args, **kwargs):
        """Land the returned task's score on an independent connection mid-launch."""
        nonlocal dispatched, landed_trial_id
        group = await real_submit(*args, **kwargs)
        if landed_trial_id is None:
            async with sessions() as score_session:
                job_row = await score_session.get(JobSubmission, first_job_id)
                assert job_row is not None
                made = await _land(
                    score_session, job_row, reward=0.75, configured=False
                )
                await drain_score_queue(score_session, rebuild=False)
                await score_session.commit()
                landed_trial_id = made.trial_id
            dispatched = 0
        return group

    monkeypatch.setattr(campaigns_router, "submit_group", submit_then_score)
    try:
        dispatched = 0
        refused = await client.post(
            f"/campaigns/{started['campaign_id']}/joins",
            json=_range(join_run, 0, 2, "fence-key"),
            headers=as_user(OTHER),
        )
        assert refused.status_code == 409, refused.text
        assert dispatched == 0

        async with sessions() as check:
            other_groups = list(
                await check.scalars(
                    sa.select(RunGroup.group_id).where(
                        RunGroup.campaign_id == UUID(started["campaign_id"]),
                        RunGroup.submitted_by == OTHER,
                    )
                )
            )
            assert other_groups == []
            other_jobs = list(
                await check.scalars(
                    sa.select(JobSubmission.job_id).where(
                        JobSubmission.submitted_by == OTHER
                    )
                )
            )
            assert other_jobs == []
            # The released claim stays as an open tile, as `_release` leaves one.
            [first, second, released] = await _cells(check, started["campaign_id"])
            assert (released.state, released.group_id) == ("open", None)
            assert (first.state, first.reward) == ("finished", 0.75)
            assert (first.trial_id, first.job_id) == (landed_trial_id, first_job_id)
            assert first.group_id == UUID(started["group_id"])
            assert (first.contributor_user_id, first.contributor_ref) == (
                USER,
                second.contributor_ref,
            )
            assert (first.last_failure, first.return_count) == ("not_comparable", 1)
            assert second.state == "claimed"
            campaign = await _fresh_campaign(check, started)
            assert (campaign.finished_count, campaign.claimed_count) == (1, 1)

        replayed = await client.post(
            f"/campaigns/{started['campaign_id']}/joins",
            json=_range(join_run, 0, 2, "fence-key"),
            headers=as_user(OTHER),
        )
        assert replayed.status_code == 202, replayed.text
        body = replayed.json()
        assert (body["claimed"], body["last_ordinal"]) == (1, 2)
        async with sessions() as check:
            [first, second, third] = await _cells(check, started["campaign_id"])
            assert first.group_id == UUID(started["group_id"])
            assert second.group_id == UUID(started["group_id"])
            assert third.group_id == UUID(body["group_id"])
            charged = list(
                await check.scalars(
                    sa.select(RunGroupJob.task_id).where(
                        RunGroupJob.group_id == UUID(body["group_id"])
                    )
                )
            )
            assert charged == [third.task_id]
    finally:
        db_session.set_dispatcher_waker(None)


async def _open_with_returned(client, sessions, fake_catalogs, attempts: int = 1):
    """An open campaign whose first claimed task was handed back: the start, that
    task's `(job_id, task_id)` copied before the hand-back, and a second run."""
    async with sessions() as setup:
        dataset_id, run = await _bench(client, setup, fake_catalogs, count=3)
        await setup.commit()
    run = {**run, "n_attempts": attempts}
    started = await _start(client, dataset_id, run, last=1)
    async with sessions() as setup:
        await setup.execute(
            sa.update(Campaign)
            .where(Campaign.campaign_id == UUID(started["campaign_id"]))
            .values(status="open", fired_at=sa.func.now())
        )
        await setup.commit()
        cells = await _cells(setup, started["campaign_id"])
        # The hand-back clears the tile's job on this same object, so copy it first.
        first = (cells[0].job_id, cells[0].task_id)
        await _hand_back(setup, started, ordinal=0, last_failure="failed")
        join_run = await _other_run(client, setup, run)
        await setup.commit()
    return started, first, join_run


async def test_a_task_fix_and_a_join_on_its_returned_tile_finish_without_deadlock(
    client, api_app, isolated_engine, fake_catalogs, monkeypatch
) -> None:
    """A task fix's drain locks the returned tile its job scored and ends its pinned
    campaign FOR UPDATE; a join's key share then tile lock waits, never cycles."""
    sessions = await _committed_sessions(api_app, isolated_engine, monkeypatch)
    started, (job_id, task_id), _ = await _open_with_returned(
        client, sessions, fake_catalogs
    )
    campaign_id = UUID(started["campaign_id"])
    async with sessions() as setup:
        job_row = await setup.get(JobSubmission, job_id)
        assert job_row is not None
        # The score commits without its drain following the tile, so it stays open.
        with monkeypatch.context() as patch:
            patch.setattr(
                campaign_cells,
                "follow_jobs",
                lambda *_a, **_k: asyncio.sleep(0, result=set()),
            )
            await _trial(setup, job_row, reward=0.8, configured=False)
            await drain_score_queue(setup, rebuild=False)
        await setup.commit()

    reached, release = asyncio.Event(), asyncio.Event()
    original = campaign_cells.follow_jobs
    with _deadlocks(isolated_engine) as deadlocks:
        async with sessions() as fixer, sessions() as joiner, sessions() as observer:

            async def paused(session, *args, **kwargs):
                """Hold the fix after its tile locks, before its campaign's end lock."""
                moved = await original(session, *args, **kwargs)
                if session is fixer:
                    reached.set()
                    await release.wait()
                return moved

            monkeypatch.setattr(campaign_cells, "follow_jobs", paused)
            pid = await joiner.scalar(sa.text("SELECT pg_backend_pid()"))

            async def fix() -> None:
                """The task fix's drain step, as `repoint_members` runs it."""
                await campaign_cells.follow_queued_jobs(fixer, [job_id], [campaign_id])
                await fixer.commit()

            async def join() -> None:
                """A join's claim order: the campaign's key share, then the tile."""
                await campaign_cells.hold_campaigns(joiner, {campaign_id})
                await joiner.execute(
                    sa.select(CampaignTask.task_id)
                    .where(
                        CampaignTask.campaign_id == campaign_id,
                        CampaignTask.task_id == task_id,
                    )
                    .with_for_update()
                )
                await joiner.commit()

            await _cross(fix, join, reached, release, observer, pid)
    assert not deadlocks, deadlocks
    async with sessions() as check:
        restored = (await _cells(check, started["campaign_id"]))[0]
        assert (restored.state, restored.reward) == ("finished", 0.8)


async def test_a_score_after_a_bulk_joins_bind_fence_waits_for_its_bind(
    client, api_app, isolated_engine, fake_catalogs, monkeypatch
) -> None:
    """A join across two families leaves its projection to the drain and holds no
    family lock, so a returned task's score must wait on the tile its fence locked."""
    sessions = await _committed_sessions(api_app, isolated_engine, monkeypatch)
    started, (job_id, _), join_run = await _open_with_returned(
        client, sessions, fake_catalogs
    )
    # The API process can ask for the drain, so a launch over two families defers.
    monkeypatch.setattr(score_projection, "can_drain", lambda: True)
    reached, release = asyncio.Event(), asyncio.Event()
    original = campaigns.returned_finished_tiles

    async def fenced(session, tiles):
        """Hold the join right after its bind fence read found no score."""
        found = await original(session, tiles)
        reached.set()
        await release.wait()
        return found

    monkeypatch.setattr(campaigns, "returned_finished_tiles", fenced)
    joining = asyncio.create_task(
        client.post(
            f"/campaigns/{started['campaign_id']}/joins",
            json=_range(join_run, 0, 2, "bulk-fence"),
            headers=as_user(OTHER),
        )
    )
    try:
        await asyncio.wait_for(reached.wait(), 30)
        async with sessions() as scorer, sessions() as observer:
            job_row = await scorer.get(JobSubmission, job_id)
            assert job_row is not None

            async def score() -> None:
                """The returned task's original run lands its score and drains."""
                await _land(scorer, job_row, reward=0.6, configured=False)
                await drain_score_queue(scorer, rebuild=False)
                await scorer.commit()

            scoring = asyncio.create_task(score())
            try:
                await _waits_on_a_lock(observer, scoring)
            finally:
                release.set()
            joined = await asyncio.wait_for(joining, 60)
            await asyncio.wait_for(scoring, 60)
    finally:
        release.set()
    assert joined.status_code == 202, joined.text
    assert joined.json()["claimed"] == 2
    joined_group = UUID(joined.json()["group_id"])
    async with sessions() as check:
        bound, _, last = await _cells(check, started["campaign_id"])
        # The score committed after the bind, so the join's launch keeps tile 0.
        assert (bound.group_id, bound.state) == (joined_group, "claimed")
        assert (bound.reward, bound.trial_id) == (None, None)
        assert bound.job_id not in (None, job_id)
        assert last.group_id == joined_group


async def test_a_join_restore_and_a_sweep_carry_on_two_tiles_never_cycle(
    client, api_app, isolated_engine, fake_catalogs, monkeypatch
) -> None:
    """A join restores its group's score on tile 1 while a score drain locks tile 0 and
    waits on tile 1; the join's carry must not then wait on 0 holding tile 1."""
    sessions = await _committed_sessions(api_app, isolated_engine, monkeypatch)
    started, (first_job, first_task), join_run = await _open_with_returned(
        client, sessions, fake_catalogs
    )
    async with sessions() as setup:
        [_, second] = await _cells(setup, started["campaign_id"])
        own_job = await setup.get(JobSubmission, second.job_id)
        assert own_job is not None
        # Scored, then handed back: the join restores it onto its original group.
        own = await _land(setup, own_job, reward=0.25)
        await _hand_back(setup, started, ordinal=1, last_failure="failed")
        # Scored outside the campaign before tile 1's score, so carried first.
        outsider = await _plain_job(setup, first_task)
        outside = await _land(
            setup, outsider, reward=0.4, at=FINISHED - timedelta(hours=1)
        )
        await drain_score_queue(setup, rebuild=False)
        await setup.commit()

    reached, release = asyncio.Event(), asyncio.Event()
    original = campaigns.readopt_open_returned

    async def paused(session, *args):
        """Hold the join right after its restore locked tile 1."""
        restored = await original(session, *args)
        reached.set()
        await release.wait()
        return restored

    monkeypatch.setattr(campaigns, "readopt_open_returned", paused)
    with _deadlocks(isolated_engine) as deadlocks:
        joining = asyncio.create_task(
            client.post(
                f"/campaigns/{started['campaign_id']}/joins",
                json=_range(join_run, 0, 2, "restore-then-carry"),
                headers=as_user(OTHER),
            )
        )
        try:
            await asyncio.wait_for(reached.wait(), 30)
            async with sessions() as drainer, sessions() as observer:

                async def drain() -> None:
                    """Unscored trials on tiles 0 and 1, so the drain locks both and
                    changes neither."""
                    for job_id in (first_job, own_job.job_id):
                        job = await drainer.get(JobSubmission, job_id)
                        assert job is not None
                        await _trial(
                            drainer, job, reward=None, exception="RateLimitError"
                        )
                    await drain_score_queue(drainer, rebuild=False)
                    await drainer.commit()

                # The drain locks tile 0, then waits on the join's lock on tile 1.
                draining = asyncio.create_task(drain())
                try:
                    await _waits_on_a_lock(observer, draining)
                finally:
                    release.set()
                joined = await asyncio.wait_for(joining, 60)
                await asyncio.wait_for(draining, 60)
        finally:
            release.set()
    assert not deadlocks, deadlocks
    assert joined.status_code == 202, joined.text
    async with sessions() as check:
        [carried, restored, _] = await _cells(check, started["campaign_id"])
        assert (carried.state, carried.trial_id) == ("finished", outside.trial_id)
        assert (restored.state, restored.trial_id) == ("finished", own.trial_id)
        assert restored.group_id == UUID(started["group_id"])


async def test_a_join_restore_that_finishes_nothing_still_commits_before_its_preclaim(
    client, api_app, isolated_engine, fake_catalogs, monkeypatch
) -> None:
    """A join's restore locks tile 1, which owes two attempts and has one score, and
    restores nothing; its preclaim must not then wait on tile 0 holding tile 1."""
    sessions = await _committed_sessions(api_app, isolated_engine, monkeypatch)
    started, (first_job, _), join_run = await _open_with_returned(
        client, sessions, fake_catalogs, attempts=2
    )
    async with sessions() as setup:
        [_, second] = await _cells(setup, started["campaign_id"])
        own_job = await setup.get(JobSubmission, second.job_id)
        assert own_job is not None
        # One of two owed attempts scored, then handed back: locked, never restored.
        await _land(setup, own_job, reward=0.25)
        await _hand_back(setup, started, ordinal=1, last_failure="failed")
        [_, partial] = await _cells(setup, started["campaign_id"])
        assert (partial.state, partial.return_count) == ("open", 1)

    reached, release = asyncio.Event(), asyncio.Event()
    original = campaigns.readopt_open_returned

    async def paused(session, *args):
        """Hold the join right after its restore locked tile 1."""
        restored = await original(session, *args)
        reached.set()
        await release.wait()
        return restored

    monkeypatch.setattr(campaigns, "readopt_open_returned", paused)
    with _deadlocks(isolated_engine) as deadlocks:
        joining = asyncio.create_task(
            client.post(
                f"/campaigns/{started['campaign_id']}/joins",
                json=_range(join_run, 0, 2, "partial-restore-then-preclaim"),
                headers=as_user(OTHER),
            )
        )
        try:
            await asyncio.wait_for(reached.wait(), 30)
            async with sessions() as drainer, sessions() as observer:

                async def drain() -> None:
                    """Scores for tiles 0 and 1 in one drain, which locks 0, then 1."""
                    for job_id in (first_job, own_job.job_id):
                        job = await drainer.get(JobSubmission, job_id)
                        assert job is not None
                        await _trial(drainer, job, reward=0.75)
                    await drain_score_queue(drainer, rebuild=False)
                    await drainer.commit()

                # The drain locks tile 0, then waits on the join's lock on tile 1.
                draining = asyncio.create_task(drain())
                try:
                    await _waits_on_a_lock(observer, draining)
                finally:
                    release.set()
                joined = await asyncio.wait_for(joining, 60)
                await asyncio.wait_for(draining, 60)
        finally:
            release.set()
    assert not deadlocks, deadlocks
    assert joined.status_code == 202, joined.text
    async with sessions() as check:
        [_, finished, _] = await _cells(check, started["campaign_id"])
        assert (finished.state, finished.reward) == ("finished", pytest.approx(0.5))
        assert finished.group_id == UUID(started["group_id"])


async def _outside_score_owed_to_the_sweep(session, monkeypatch, job, **score):
    """Commit the outside score and its ask after the follow fails."""
    follow = campaign_cells.follow_jobs

    async def fail_outside(session, job_ids, *args, **kwargs):
        """Fail only this score's follow so its savepoint rolls back."""
        if job.job_id in job_ids:
            raise RuntimeError("outside-score follow failed")
        return await follow(session, job_ids, *args, **kwargs)

    with monkeypatch.context() as failed:
        failed.setattr(campaign_cells, "follow_jobs", fail_outside)
        trial = await _land(session, job, **score)
    assert await session.scalar(
        sa.select(sa.exists().where(CampaignFollowAsk.job_ids.contains([job.job_id])))
    )
    return trial


async def _drain_against_a_paused_sweep(
    client, api_app, isolated_engine, fake_catalogs, monkeypatch, caplog, own_tile_0
):
    """A sweep pauses after restoring tile 1 while a drain regrades tile 1, and with
    *own_tile_0* first scores tile 0 for its own group; the drain waits on tile 1."""
    sessions = await _committed_sessions(api_app, isolated_engine, monkeypatch)
    started, (first_job, first_task), _ = await _open_with_returned(
        client, sessions, fake_catalogs
    )
    async with sessions() as setup:
        [_, second] = await _cells(setup, started["campaign_id"])
        own_job = await setup.get(JobSubmission, second.job_id)
        assert own_job is not None
        own = await _land(setup, own_job, reward=0.25)
        await _hand_back(setup, started, ordinal=1, last_failure="failed")
        outsider = await _plain_job(setup, first_task)
        await _outside_score_owed_to_the_sweep(
            setup, monkeypatch, outsider, reward=0.4, at=FINISHED - timedelta(hours=1)
        )
        await drain_score_queue(setup, rebuild=False)
        await setup.commit()

    caplog.clear()
    reached, release = asyncio.Event(), asyncio.Event()
    original = campaign_reconcile.readopt_open_returned

    async def paused(session, *args):
        """Hold the sweep right after its restore locked tile 1."""
        restored = await original(session, *args)
        reached.set()
        await release.wait()
        return restored

    monkeypatch.setattr(campaign_reconcile, "readopt_open_returned", paused)
    with (
        _deadlocks(isolated_engine) as deadlocks,
        caplog.at_level(logging.WARNING, logger=campaign_cells.__name__),
    ):
        async with sessions() as sweeper, sessions() as drainer:

            async def drain() -> tuple[Trial | None, JobSubmission]:
                """Tile 1's finished regrade, after tile 0's own score if asked."""
                scored = await drainer.get(JobSubmission, own_job.job_id)
                assert scored is not None
                mine = None
                if own_tile_0:
                    job = await drainer.get(JobSubmission, first_job)
                    assert job is not None
                    mine = await _trial(drainer, job, reward=0.8)
                regrade = await _grading(drainer, scored, own)
                await _trial(drainer, regrade, reward=0.3)
                regrade.status = regrade.terminal_status = RunStatus.SUCCEEDED
                await drain_score_queue(drainer, rebuild=False)
                await drainer.commit()
                return mine, regrade

            sweeping = asyncio.create_task(reconcile_campaigns(sweeper))
            try:
                await asyncio.wait_for(reached.wait(), 30)
                async with sessions() as observer:
                    # The drain waits on the sweep's lock on tile 1.
                    draining = asyncio.create_task(drain())
                    try:
                        await _waits_on_a_lock(observer, draining)
                    finally:
                        release.set()
                swept, drained = await asyncio.wait_for(
                    asyncio.gather(sweeping, draining, return_exceptions=True), 60
                )
            finally:
                release.set()
    assert not deadlocks, deadlocks
    assert not isinstance(swept, BaseException), swept
    assert not isinstance(drained, BaseException), drained
    # A follow that fails is logged and dropped, so a clean log is part of the result.
    assert "campaign cells failed" not in caplog.text, caplog.text
    async with sessions() as check:
        [kept, restored] = await _cells(check, started["campaign_id"])
    mine, regrade = drained
    assert (restored.state, restored.group_id) == (
        "finished",
        UUID(started["group_id"]),
    )
    assert (restored.job_id, restored.reward) == (regrade.job_id, pytest.approx(0.3))
    return started, kept, mine


async def test_a_score_drain_and_a_sweep_restore_on_two_tiles_never_cycle(
    client, api_app, isolated_engine, fake_catalogs, monkeypatch, caplog
) -> None:
    """A sweep restores tile 1 while a drain locks tile 0 and waits on tile 1; the
    sweep's carry of tile 0's outside score must then skip it, not wait."""
    started, kept, mine = await _drain_against_a_paused_sweep(
        client, api_app, isolated_engine, fake_catalogs, monkeypatch, caplog, True
    )
    # The skipped carry leaves tile 0 to the drain, which keeps its own group.
    assert mine is not None
    assert (kept.state, kept.trial_id) == ("finished", mine.trial_id)
    assert kept.group_id == UUID(started["group_id"])


async def test_a_drain_that_waited_on_a_sweep_restore_still_follows_its_regrade(
    client, api_app, isolated_engine, fake_catalogs, monkeypatch, caplog
) -> None:
    """A drain that waited on a tile the sweep restored reads the tile's group after the
    wait, so its regrade of that tile lands."""
    await _drain_against_a_paused_sweep(
        client, api_app, isolated_engine, fake_catalogs, monkeypatch, caplog, False
    )


async def test_a_join_carry_and_a_sweep_restore_on_two_tiles_never_cycle(
    client, api_app, isolated_engine, fake_catalogs, monkeypatch
) -> None:
    """A join carries tile 0 while a sweep restores tile 1, then skips locked tile 0."""
    sessions = await _committed_sessions(api_app, isolated_engine, monkeypatch)
    started, (_, first_task), join_run = await _open_with_returned(
        client, sessions, fake_catalogs
    )
    async with sessions() as setup:
        [_, second] = await _cells(setup, started["campaign_id"])
        own_job = await setup.get(JobSubmission, second.job_id)
        assert own_job is not None
        own = await _land(setup, own_job, reward=0.25)
        await _hand_back(setup, started, ordinal=1, last_failure="failed")
        outsider = await _plain_job(setup, first_task)
        outside = await _outside_score_owed_to_the_sweep(
            setup, monkeypatch, outsider, reward=0.4, at=FINISHED - timedelta(hours=1)
        )
        assert (await _cells(setup, started["campaign_id"]))[0].state == "open"

    sweep_restored, release_sweep = asyncio.Event(), asyncio.Event()
    join_carried, release_join = asyncio.Event(), asyncio.Event()
    restore = campaign_reconcile.readopt_open_returned
    adopt = campaigns.adopt_scored

    async def pause_restore(session, *args):
        """Hold the sweep's upper tile until the join has tried its carry."""
        restored = await restore(session, *args)
        sweep_restored.set()
        await release_sweep.wait()
        return restored

    async def pause_carry(session, *args, **kwargs):
        """Hold the join before its carry commits so the sweep must skip that row."""
        carried = await adopt(session, *args, **kwargs)
        join_carried.set()
        await release_join.wait()
        return carried

    monkeypatch.setattr(campaign_reconcile, "readopt_open_returned", pause_restore)
    monkeypatch.setattr(campaigns, "adopt_scored", pause_carry)
    campaign_id = UUID(started["campaign_id"])
    lower = (
        sa.select(CampaignTask.task_id)
        .where(
            CampaignTask.campaign_id == campaign_id, CampaignTask.task_id == first_task
        )
        .with_for_update(skip_locked=True)
    )
    with _deadlocks(isolated_engine) as deadlocks:
        async with sessions() as sweeper:
            sweeping = asyncio.create_task(reconcile_campaigns(sweeper))
            joining = None
            try:
                await asyncio.wait_for(sweep_restored.wait(), 30)
                joining = asyncio.create_task(
                    client.post(
                        f"/campaigns/{campaign_id}/joins",
                        json=_range(join_run, 0, 2, "carry-against-restore"),
                        headers=as_user(OTHER),
                    )
                )
                await asyncio.wait_for(join_carried.wait(), 30)
                async with sessions() as observer:
                    assert await observer.scalar(lower) is None, (
                        "the join did not lock its lower carry tile"
                    )
                release_sweep.set()
                await asyncio.wait_for(sweeping, 30)
                release_join.set()
                joined = await asyncio.wait_for(joining, 30)
            finally:
                release_sweep.set()
                release_join.set()
                active = [task for task in (sweeping, joining) if task is not None]
                for task in active:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*active, return_exceptions=True)
    assert not deadlocks, deadlocks
    assert joined.status_code == 202, joined.text
    async with sessions() as check:
        [carried, restored, _] = await _cells(check, started["campaign_id"])
        assert (carried.state, carried.trial_id) == ("finished", outside.trial_id)
        assert (restored.state, restored.trial_id) == ("finished", own.trial_id)
        assert restored.group_id == UUID(started["group_id"])


async def test_a_sweep_carry_skips_a_held_tile_and_the_next_pass_carries_it(
    client, api_app, isolated_engine, fake_catalogs, monkeypatch
) -> None:
    """A sweep never waits on an open tile another transaction holds; the next pass
    carries the outside score onto it."""
    sessions = await _committed_sessions(api_app, isolated_engine, monkeypatch)
    started, (_, first_task), _ = await _open_with_returned(
        client, sessions, fake_catalogs
    )
    async with sessions() as setup:
        outsider = await _plain_job(setup, first_task)
        outside = await _outside_score_owed_to_the_sweep(
            setup, monkeypatch, outsider, reward=0.4
        )
        await drain_score_queue(setup, rebuild=False)
        await setup.commit()
    async with sessions() as holder:
        await holder.execute(
            sa.select(CampaignTask.task_id)
            .where(
                CampaignTask.campaign_id == UUID(started["campaign_id"]),
                CampaignTask.task_id == first_task,
            )
            .with_for_update()
        )
        async with sessions() as sweeper:
            await asyncio.wait_for(reconcile_campaigns(sweeper), 30)
        async with sessions() as check:
            [held, _] = await _cells(check, started["campaign_id"])
            assert held.state == "open"
        await holder.rollback()
    async with sessions() as sweeper:
        await reconcile_campaigns(sweeper)
    async with sessions() as check:
        [carried, _] = await _cells(check, started["campaign_id"])
        assert (carried.state, carried.trial_id) == ("finished", outside.trial_id)


async def _finishes_or_waits(observer, pending: asyncio.Task) -> None:
    """Return once *pending* has finished or waits in PostgreSQL on a lock."""
    for _ in range(500):
        if pending.done():
            return
        waiting = await observer.scalar(
            sa.text(
                "SELECT count(*) FROM pg_stat_activity"
                " WHERE datname = current_database() AND wait_event_type = 'Lock'"
            )
        )
        # A new transaction reads a fresh activity snapshot.
        await observer.rollback()
        if waiting:
            return
        await asyncio.sleep(0.01)
    raise AssertionError("the carry neither finished nor waited on a lock")


async def test_a_sweep_carry_never_holds_a_later_tile_while_a_lower_one_is_inserted(
    client, api_app, isolated_engine, fake_catalogs, monkeypatch
) -> None:
    """Tile 0 has no row yet and tile 2 is open, both scored outside; the sweep's carry
    pauses at its first skip-locked tile read while a join's carry writes both."""
    sessions = await _committed_sessions(api_app, isolated_engine, monkeypatch)
    async with sessions() as setup:
        dataset_id, run = await _bench(client, setup, fake_catalogs, count=3)
        await setup.commit()
    started = await _start(client, dataset_id, run, first=1, last=2)
    campaign_id = UUID(started["campaign_id"])
    async with sessions() as setup:
        await setup.execute(
            sa.update(Campaign)
            .where(Campaign.campaign_id == campaign_id)
            .values(status="open", fired_at=sa.func.now())
        )
        await setup.commit()
        unclaimed = await setup.scalar(
            sa.select(CanonicalDatasetTask.task_id).where(
                CanonicalDatasetTask.dataset_id == await _dataset_id(setup, started),
                CanonicalDatasetTask.ordinal == 0,
            )
        )
        handed_back = (await _cells(setup, started["campaign_id"]))[1].task_id
        await _hand_back(setup, started, ordinal=2, last_failure="failed")
        first = await _outside_score_owed_to_the_sweep(
            setup, monkeypatch, await _plain_job(setup, unclaimed), reward=0.4
        )
        last = await _outside_score_owed_to_the_sweep(
            setup, monkeypatch, await _plain_job(setup, handed_back), reward=0.6
        )
        await drain_score_queue(setup, rebuild=False)
        await setup.commit()

    sweep_carry, reached, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    original = campaign_reconcile.adopt_scored

    async def marked(*args, **kwargs):
        """Mark the sweep's carry, so the pause takes its first tile lock read."""
        sweep_carry.set()
        return await original(*args, **kwargs)

    def paused(conn, cursor, statement, parameters, context, executemany):
        """Hold the sweep once, right after its carry's first skip-locked tile read."""
        if sweep_carry.is_set() and not reached.is_set() and "SKIP LOCKED" in statement:
            reached.set()
            await_only(release.wait())

    monkeypatch.setattr(campaign_reconcile, "adopt_scored", marked)
    sa.event.listen(isolated_engine.sync_engine, "after_cursor_execute", paused)
    try:
        with _deadlocks(isolated_engine) as deadlocks:
            async with sessions() as sweeper, sessions() as joiner:

                async def carry() -> None:
                    """A join's carry: both tiles in one ordinal-ordered upsert."""
                    await score_projection.project_before_locks(joiner)
                    await campaigns.adopt_scored(joiner, {campaign_id})
                    await joiner.commit()

                sweeping = asyncio.create_task(reconcile_campaigns(sweeper))
                try:
                    await asyncio.wait_for(reached.wait(), 30)
                    async with sessions() as observer:
                        carrying = asyncio.create_task(carry())
                        try:
                            await _finishes_or_waits(observer, carrying)
                        finally:
                            release.set()
                    swept, carried = await asyncio.wait_for(
                        asyncio.gather(sweeping, carrying, return_exceptions=True), 60
                    )
                finally:
                    release.set()
    finally:
        sa.event.remove(isolated_engine.sync_engine, "after_cursor_execute", paused)
    assert not deadlocks, deadlocks
    assert not isinstance(swept, BaseException), swept
    assert not isinstance(carried, BaseException), carried
    async with sessions() as check:
        [lower, _, upper] = await _cells(check, started["campaign_id"])
    assert (lower.state, lower.trial_id) == ("finished", first.trial_id)
    assert (upper.state, upper.trial_id) == ("finished", last.trial_id)


async def test_a_join_claim_never_waits_on_a_tile_while_its_preclaim_holds_another(
    client, api_app, isolated_engine, fake_catalogs, monkeypatch
) -> None:
    """A join's preclaim locks returned tile 2 and must let it go before its claim, so
    the claim, which waits on tile locks, never waits holding tile 2."""
    sessions = await _committed_sessions(api_app, isolated_engine, monkeypatch)
    async with sessions() as setup:
        dataset_id, run = await _bench(client, setup, fake_catalogs, count=3)
        await setup.commit()
    started = await _start(client, dataset_id, run, last=2)
    async with sessions() as setup:
        await setup.execute(
            sa.update(Campaign)
            .where(Campaign.campaign_id == UUID(started["campaign_id"]))
            .values(status="open", fired_at=sa.func.now())
        )
        await setup.commit()
        returned = (await _cells(setup, started["campaign_id"]))[2].task_id
        # Tile 0 open as `_free_abandoned` leaves an unreturned claim; tile 2 returned.
        await _hand_back(setup, started, ordinal=0, return_count=0)
        await _hand_back(setup, started, ordinal=2, last_failure="failed")
        join_run = await _other_run(client, setup, run)
        await setup.commit()

    reached, release = asyncio.Event(), asyncio.Event()
    original = campaigns._held_claim_generations

    async def paused(*args):
        """Hold the join once, after its preclaim and before its claim."""
        if not reached.is_set():
            reached.set()
            await release.wait()
        return await original(*args)

    monkeypatch.setattr(campaigns, "_held_claim_generations", paused)
    joining = asyncio.create_task(
        client.post(
            f"/campaigns/{started['campaign_id']}/joins",
            json=_range(join_run, 0, 2, "preclaim-then-claim"),
            headers=as_user(OTHER),
        )
    )
    try:
        await asyncio.wait_for(reached.wait(), 30)
        async with sessions() as probe:
            # Raises LockNotAvailableError while the preclaim still holds tile 2.
            await probe.execute(
                sa.select(CampaignTask.task_id)
                .where(
                    CampaignTask.campaign_id == UUID(started["campaign_id"]),
                    CampaignTask.task_id == returned,
                )
                .with_for_update(nowait=True)
            )
            await probe.rollback()
    finally:
        release.set()
    joined = await asyncio.wait_for(joining, 60)
    assert joined.status_code == 202, joined.text
    assert joined.json()["claimed"] == 2
    joined_group = UUID(joined.json()["group_id"])
    async with sessions() as check:
        cells = await _cells(check, started["campaign_id"])
        assert [c.group_id for c in cells] == [
            joined_group,
            UUID(started["group_id"]),
            joined_group,
        ]


async def test_a_score_between_a_joins_preclaim_and_claim_leaves_the_join_unrefused(
    client, api_app, isolated_engine, fake_catalogs, monkeypatch
) -> None:
    """Tile 2's own score lands after the preclaim with its follow queued: the claim
    restores it, so the join gets 202 for tile 0 instead of the bind fence's 409."""
    sessions = await _committed_sessions(api_app, isolated_engine, monkeypatch)
    async with sessions() as setup:
        dataset_id, run = await _bench(client, setup, fake_catalogs, count=3)
        await setup.commit()
    started = await _start(client, dataset_id, run, last=2)
    async with sessions() as setup:
        await setup.execute(
            sa.update(Campaign)
            .where(Campaign.campaign_id == UUID(started["campaign_id"]))
            .values(status="open", fired_at=sa.func.now())
        )
        await setup.commit()
        cells = await _cells(setup, started["campaign_id"])
        unclaimed, returned_job = cells[0].task_id, cells[2].job_id
        await _hand_back(setup, started, ordinal=0, return_count=0)
        await _hand_back(setup, started, ordinal=2, last_failure="failed")
        join_run = await _other_run(client, setup, run)
        await setup.commit()

    original = campaigns._held_claim_generations
    landed: list[Trial] = []

    async def scored_first(*args):
        """Commit tile 2's own score once, after the preclaim and before the claim."""
        if not landed:
            async with sessions() as writer:
                job_row = await writer.get(JobSubmission, returned_job)
                assert job_row is not None
                # Its follow is queued behind the drain, so tile 2 is still open.
                with monkeypatch.context() as patch:
                    patch.setattr(
                        campaign_cells,
                        "follow_jobs",
                        lambda *_a, **_k: asyncio.sleep(0, result=set()),
                    )
                    landed.append(
                        await _trial(writer, job_row, reward=0.7, configured=False)
                    )
                    await drain_score_queue(writer, rebuild=False)
                await writer.commit()
        return await original(*args)

    monkeypatch.setattr(campaigns, "_held_claim_generations", scored_first)
    joined = await client.post(
        f"/campaigns/{started['campaign_id']}/joins",
        json=_range(join_run, 0, 2, "score-before-claim"),
        headers=as_user(OTHER),
    )
    assert joined.status_code == 202, joined.text
    assert joined.json()["claimed"] == 1
    joined_group = UUID(joined.json()["group_id"])
    async with sessions() as check:
        first, _, last = await _cells(check, started["campaign_id"])
        assert first.group_id == joined_group
        assert (last.state, last.reward, last.trial_id) == (
            "finished",
            0.7,
            landed[0].trial_id,
        )
        assert (last.group_id, last.job_id) == (UUID(started["group_id"]), returned_job)
        charged = list(
            await check.scalars(
                sa.select(RunGroupJob.task_id).where(
                    RunGroupJob.group_id == joined_group
                )
            )
        )
        assert charged == [unclaimed]


async def test_a_sweep_restore_never_holds_its_tile_while_its_carry_waits_on_a_join(
    client, api_app, isolated_engine, fake_catalogs, monkeypatch
) -> None:
    """The sweep restores tile 2, then its carry inserts tile 0, which a join's claim
    inserted before waiting on tile 2; the sweep must not hold tile 2 through that."""
    sessions = await _committed_sessions(api_app, isolated_engine, monkeypatch)
    async with sessions() as setup:
        dataset_id, run = await _bench(client, setup, fake_catalogs, count=3)
        await setup.commit()
    started = await _start(client, dataset_id, run, first=1, last=2)
    async with sessions() as setup:
        await setup.execute(
            sa.update(Campaign)
            .where(Campaign.campaign_id == UUID(started["campaign_id"]))
            .values(status="open", fired_at=sa.func.now())
        )
        await setup.commit()
        unclaimed = await setup.scalar(
            sa.select(CanonicalDatasetTask.task_id).where(
                CanonicalDatasetTask.dataset_id == await _dataset_id(setup, started),
                CanonicalDatasetTask.ordinal == 0,
            )
        )
        returned_job = (await _cells(setup, started["campaign_id"]))[1].job_id
        await _hand_back(setup, started, ordinal=2, last_failure="failed")
        join_run = await _other_run(client, setup, run)
        await setup.commit()

    restored, release = asyncio.Event(), asyncio.Event()
    readopt = campaign_reconcile.readopt_open_returned

    async def holding(*args, **kwargs):
        """Hold the sweep once, right after its restore locked and finished tile 2."""
        found = await readopt(*args, **kwargs)
        restored.set()
        await release.wait()
        return found

    original = campaigns._held_claim_generations
    sweeping: list[asyncio.Task[int]] = []

    async def scored_then_swept(*args):
        """Once, after the join's preclaim: land tile 2's own score and an outside
        score on tile 0, then run the sweep to its held restore."""
        if not sweeping:
            async with sessions() as writer:
                job_row = await writer.get(JobSubmission, returned_job)
                assert job_row is not None
                with monkeypatch.context() as patch:
                    patch.setattr(
                        campaign_cells,
                        "follow_jobs",
                        lambda *_a, **_k: asyncio.sleep(0, result=set()),
                    )
                    await _trial(writer, job_row, reward=0.7, configured=False)
                    outside = await _plain_job(writer, unclaimed)
                    await _land(writer, outside, reward=0.4)
                    await drain_score_queue(writer, rebuild=False)
                await writer.commit()
            sweeping.append(asyncio.create_task(reconcile_campaigns(sweeper)))
            await asyncio.wait_for(restored.wait(), 30)
        return await original(*args)

    monkeypatch.setattr(campaign_reconcile, "readopt_open_returned", holding)
    monkeypatch.setattr(campaigns, "_held_claim_generations", scored_then_swept)
    with _deadlocks(isolated_engine) as deadlocks:
        async with sessions() as sweeper, sessions() as observer:
            joining = asyncio.create_task(
                client.post(
                    f"/campaigns/{started['campaign_id']}/joins",
                    json=_range(join_run, 0, 2, "claim-under-a-sweep"),
                    headers=as_user(OTHER),
                )
            )
            try:
                await asyncio.wait_for(restored.wait(), 60)
                await _finishes_or_waits(observer, joining)
            finally:
                release.set()
            joined, swept = await asyncio.wait_for(
                asyncio.gather(joining, *sweeping, return_exceptions=True), 60
            )
    assert not deadlocks, deadlocks
    assert not isinstance(swept, BaseException), swept
    assert not isinstance(joined, BaseException), joined
    assert joined.status_code == 202, joined.text
    async with sessions() as check:
        last = (await _cells(check, started["campaign_id"]))[-1]
        assert (last.state, last.reward) == ("finished", 0.7)
        assert last.group_id == UUID(started["group_id"])


async def test_a_join_never_claims_a_tile_the_sweep_freed_before_its_carry(
    client, api_app, isolated_engine, fake_catalogs, monkeypatch
) -> None:
    """A sweep frees a stray claim whose task was scored outside, and a join whose own
    carry saw it claimed claims next; the join must not pay to run that task."""
    sessions = await _committed_sessions(api_app, isolated_engine, monkeypatch)
    async with sessions() as setup:
        dataset_id, run = await _bench(client, setup, fake_catalogs, count=3)
        await setup.commit()
    started = await _start(client, dataset_id, run, last=0)
    async with sessions() as setup:
        await setup.execute(
            sa.update(Campaign)
            .where(Campaign.campaign_id == UUID(started["campaign_id"]))
            .values(status="open", fired_at=sa.func.now())
        )
        await setup.commit()
        stray = await _stray_claim(setup, started, age=ABANDONED_AFTER + timedelta(1))
        [freed] = [
            c for c in await _cells(setup, started["campaign_id"]) if c.ordinal == stray
        ]
        outsider = await _plain_job(setup, freed.task_id)
        outside = await _land(
            setup, outsider, reward=0.4, at=FINISHED - timedelta(hours=1)
        )
        await drain_score_queue(setup, rebuild=False)
        join_run = await _other_run(client, setup, run)
        await setup.commit()

    join_reached, join_release = asyncio.Event(), asyncio.Event()
    sweep_reached, sweep_release = asyncio.Event(), asyncio.Event()
    claim, carry = campaigns._claim_launch_bind, campaign_reconcile.adopt_scored

    async def join_paused(*args):
        """Hold the join after its own carry, which saw the stray tile claimed."""
        join_reached.set()
        await join_release.wait()
        return await claim(*args)

    async def sweep_paused(*args, **kwargs):
        """Hold the sweep after it freed the stray tile, before it carries."""
        sweep_reached.set()
        await sweep_release.wait()
        return await carry(*args, **kwargs)

    monkeypatch.setattr(campaigns, "_claim_launch_bind", join_paused)
    monkeypatch.setattr(campaign_reconcile, "adopt_scored", sweep_paused)
    joining = asyncio.create_task(
        client.post(
            f"/campaigns/{started['campaign_id']}/joins",
            json=_range(join_run, 0, 2, "claim-after-free"),
            headers=as_user(OTHER),
        )
    )
    try:
        await asyncio.wait_for(join_reached.wait(), 30)
        async with sessions() as sweeper:
            sweeping = asyncio.create_task(reconcile_campaigns(sweeper))
            try:
                await asyncio.wait_for(sweep_reached.wait(), 30)
                join_release.set()
                # The join claims while the sweep holds the freed tile uncommitted.
                await asyncio.wait({joining}, timeout=30)
                answered_first = joining.done()
            finally:
                join_release.set()
                sweep_release.set()
            joined, swept = await asyncio.wait_for(
                asyncio.gather(joining, sweeping, return_exceptions=True), 60
            )
    finally:
        join_release.set()
        sweep_release.set()
    assert not isinstance(swept, BaseException), swept
    assert not isinstance(joined, BaseException), joined
    assert joined.status_code == 202, joined.text
    # A join still running when the sweep was released never overlapped its hold.
    assert answered_first
    async with sessions() as check:
        [tile] = [
            c for c in await _cells(check, started["campaign_id"]) if c.ordinal == stray
        ]
        assert (tile.state, tile.trial_id) == ("finished", outside.trial_id)


async def test_a_late_score_release_holds_its_campaign_as_the_bind_fence_does(
    client, api_app, isolated_engine, fake_catalogs, monkeypatch
) -> None:
    """Both claim re-locks of a late-scored join run under a recorded campaign key
    share, so a family lock asked after either one raises."""
    sessions = await _committed_sessions(api_app, isolated_engine, monkeypatch)
    started, (job_id, _), join_run = await _open_with_returned(
        client, sessions, fake_catalogs
    )
    real_submit = campaigns_router.submit_group
    landed = False

    async def submit_then_score(*args, **kwargs):
        """Land the returned task's score on an independent connection mid-launch."""
        nonlocal landed
        group = await real_submit(*args, **kwargs)
        if not landed:
            async with sessions() as score_session:
                job_row = await score_session.get(JobSubmission, job_id)
                assert job_row is not None
                await _land(score_session, job_row, reward=0.75, configured=False)
                await drain_score_queue(score_session, rebuild=False)
                await score_session.commit()
            landed = True
        return group

    probes: list[bool] = []
    real_lock = campaigns._lock_generation_claims

    async def probed(session, *args, **kwargs):
        """Lock the claims, then ask for a family as a later step of that path could."""
        locked = await real_lock(session, *args, **kwargs)
        try:
            reach(session, "families", "probe")
        except LockOrderError:
            probes.append(True)
        else:
            probes.append(False)
        return locked

    monkeypatch.setattr(campaigns_router, "submit_group", submit_then_score)
    monkeypatch.setattr(campaigns, "_lock_generation_claims", probed)
    refused = await client.post(
        f"/campaigns/{started['campaign_id']}/joins",
        json=_range(join_run, 0, 2, "probe-key"),
        headers=as_user(OTHER),
    )
    assert refused.status_code == 409, refused.text
    # The bind fence's re-lock, then `_release_after_late_score`'s.
    assert probes == [True, True]


async def test_late_score_preserves_bound_pledges_newer_claims_and_other_refusals(
    client, api_app, isolated_engine, fake_catalogs, monkeypatch
) -> None:
    """Bound pledges and newer claim generations are never mutated by late scores or
    cleanup, and non-score launch refusals stay on the existing `_release` path."""
    sessions = await _committed_sessions(api_app, isolated_engine, monkeypatch)
    async with sessions() as setup:
        dataset_id, run = await _bench(client, setup, fake_catalogs, count=4)
        await setup.commit()
    started = await _start(client, dataset_id, run, last=1)
    async with sessions() as setup:
        await setup.execute(
            sa.update(Campaign)
            .where(Campaign.campaign_id == UUID(started["campaign_id"]))
            .values(status="open", fired_at=sa.func.now())
        )
        await setup.commit()
        cells = await _cells(setup, started["campaign_id"])
        first_job_id = cells[0].job_id
        second_job_id = cells[1].job_id
        await _hand_back(setup, started, ordinal=0, last_failure="failed")
        await _hand_back(setup, started, ordinal=1, last_failure="failed")
        join_run = await _other_run(client, setup, run)
        await setup.commit()

    # 1. Non-score refusal (mismatched effort) releases unbound claims via _release.
    mismatched = await client.post(
        f"/campaigns/{started['campaign_id']}/joins",
        json=_range({**join_run, "model_effort": "low"}, 0, 1, "bad-setup"),
        headers=as_user(OTHER),
    )
    assert mismatched.status_code == 409, mismatched.text
    async with sessions() as check:
        [c0, c1] = await _cells(check, started["campaign_id"])
        assert (c0.state, c1.state) == ("open", "open")

    # 2. Bound pledge on tile 0 is NOT overwritten when starter's late score lands.
    bound = await client.post(
        f"/campaigns/{started['campaign_id']}/joins",
        json=_range(join_run, 0, 0, "bound-key"),
        headers=as_user(OTHER),
    )
    assert bound.status_code == 202, bound.text
    bound_group = UUID(bound.json()["group_id"])
    async with sessions() as score_session:
        job_0 = await score_session.get(JobSubmission, first_job_id)
        assert job_0 is not None
        await _land(score_session, job_0, reward=1.0, configured=False)
        await drain_score_queue(score_session, rebuild=False)
        await score_session.commit()
    async with sessions() as check:
        [c0, _] = await _cells(check, started["campaign_id"])
        assert (c0.state, c0.group_id, c0.contributor_user_id) == (
            "claimed",
            bound_group,
            OTHER,
        )

    # 3. Newer claim stamp on tile 2 is NOT freed by _release_after_late_score.
    real_submit = campaigns_router.submit_group
    newer_stamp = datetime(2030, 1, 1, tzinfo=UTC)

    async def submit_with_late_score_and_newer_claim(*args, **kwargs):
        """Land tile 1's score and advance tile 2's claim generation mid-launch."""
        group = await real_submit(*args, **kwargs)
        async with sessions() as other_conn:
            job_1 = await other_conn.get(JobSubmission, second_job_id)
            assert job_1 is not None
            await _land(other_conn, job_1, reward=0.6, configured=False)
            await drain_score_queue(other_conn, rebuild=False)
            await other_conn.execute(
                sa.update(CampaignTask)
                .where(
                    CampaignTask.campaign_id == UUID(started["campaign_id"]),
                    CampaignTask.ordinal == 2,
                )
                .values(claimed_at=newer_stamp)
            )
            await other_conn.commit()
        return group

    with monkeypatch.context() as patch:
        patch.setattr(
            campaigns_router, "submit_group", submit_with_late_score_and_newer_claim
        )
        refused = await client.post(
            f"/campaigns/{started['campaign_id']}/joins",
            json=_range(join_run, 1, 2, "newer-gen-key"),
            headers=as_user(OTHER),
        )
    assert refused.status_code == 409, refused.text
    async with sessions() as check:
        [_, c1, c2] = await _cells(check, started["campaign_id"])
        assert (c1.state, c1.group_id, c1.reward) == (
            "finished",
            UUID(started["group_id"]),
            0.6,
        )
        assert (c2.state, c2.claimed_at) == ("claimed", newer_stamp)


async def test_returned_tile_outcomes_regrades_outsiders_and_all_restored(
    client, session, users, fake_catalogs, monkeypatch
) -> None:
    """Zero rewards, void runs, regrades, outsiders and all-restored live joins follow
    the returned-score rules."""
    # 1. Zero reward finishes, void without score stays open, regrade lineage restores.
    dataset_id, run = await _bench(client, session, fake_catalogs, count=3)
    started = await _start(client, dataset_id, run, last=2)
    await session.execute(
        sa.update(Campaign)
        .where(Campaign.campaign_id == UUID(started["campaign_id"]))
        .values(status="open", fired_at=sa.func.now())
    )
    await session.commit()
    cells = await _cells(session, started["campaign_id"])
    jobs = [await session.get(JobSubmission, cell.job_id) for cell in cells]
    await _hand_back(session, started, ordinal=0, last_failure="failed")
    await _hand_back(session, started, ordinal=1, last_failure="failed")
    await _hand_back(session, started, ordinal=2, last_failure="failed")

    await _land(session, jobs[0], reward=0.0, configured=False)
    await _land(session, jobs[1], reward=None, exception="RuntimeError")
    unscored_root = await _trial(
        session, jobs[2], reward=None, exception="VerifierError"
    )
    await drain_score_queue(session, rebuild=False)
    await session.commit()
    regrade_job = await _grading(session, jobs[2], unscored_root)
    regraded = await _land(session, regrade_job, reward=0.9, configured=False)

    [c0, c1, c2] = await _cells(session, started["campaign_id"])
    assert (c0.state, c0.reward) == ("finished", 0.0)
    assert (c1.state, c1.reward) == ("open", None)
    assert (c2.state, c2.reward, c2.trial_id) == ("finished", 0.9, regraded.trial_id)
    # A carried or regraded score from another judge finishes but is marked uncounted.
    assert c0.last_failure == c2.last_failure == campaign_cells.NOT_COMPARABLE

    # 2. Ineligible outsider (campaign_id=None) on c1's task is ignored here.
    outsider = await _plain_job(session, c1.task_id)
    await _land(session, outsider, reward=1.0, configured=False)
    [_, c1_after_outsider, _] = await _cells(session, started["campaign_id"])
    assert c1_after_outsider.state == "open"

    # 3. Live join where the only open task in range restores commits it before 409.
    with monkeypatch.context() as patch:
        patch.setattr(
            campaign_cells,
            "follow_jobs",
            lambda *_a, **_k: asyncio.sleep(0, result=set()),
        )
        await _trial(session, jobs[1], reward=0.4, configured=False)
        await drain_score_queue(session, rebuild=False)
        await session.commit()
    join_run = await _other_run(client, session, run)
    none_left = await client.post(
        f"/campaigns/{started['campaign_id']}/joins",
        json=_range(join_run, 0, 2, "all-restored"),
        headers=as_user(OTHER),
    )
    assert none_left.status_code == 409, none_left.text
    assert none_left.json()["detail"] == "this campaign is complete"
    [c0, c1_restored, c2] = await _cells(session, started["campaign_id"])
    assert (c1_restored.state, c1_restored.reward) == ("finished", 0.4)
    assert (await _fresh_campaign(session, started)).status == "complete"


async def test_two_attempt_returned_tiles_finish_on_the_mean_and_cancel_blocks_retry(
    client, session, users, fake_catalogs
) -> None:
    """A returned tile owing two attempts finishes only on both, at their mean, and a
    hand-back cancel stamps its job and blocks the automatic retry."""
    # 4. With n_attempts=2, one score leaves the tile open on the score and the join;
    # the second score finishes it at the mean of both.
    multi, multi_jobs = await _campaign(
        client, session, fake_catalogs, tasks=2, total=2, attempts=2
    )
    await _hand_back(session, multi, ordinal=0, last_failure="failed")
    await _land(session, multi_jobs[0], reward=0.4, configured=False)
    [m0, _] = await _cells(session, multi["campaign_id"])
    assert (m0.state, m0.reward) == ("open", None)
    await _land(session, multi_jobs[0], reward=0.8, configured=False)
    [m0_done, _] = await _cells(session, multi["campaign_id"])
    assert (m0_done.state, m0_done.reward) == ("finished", pytest.approx(0.6))

    # 5. Hand-back cancel stamps cancel_requested_at and blocks automatic retry.
    await session.refresh(multi_jobs[1])
    second_job_id, second_task_id = multi_jobs[1].job_id, multi_jobs[1].task_id
    cancelled = await client.post(
        f"/run-groups/{multi['group_id']}/cancel", headers=as_user(USER)
    )
    assert cancelled.status_code == 202, cancelled.text
    session.expire_all()
    slot_awaiting = await session.scalar(
        sa.select(awaiting_automatic_retry())
        .select_from(RunGroupAttemptSlot)
        .join(
            RunGroupAttemptCurrentExecution,
            RunGroupAttemptCurrentExecution.slot_id == RunGroupAttemptSlot.slot_id,
        )
        .join(
            RunGroupAttemptExecution,
            sa.and_(
                RunGroupAttemptExecution.slot_id
                == RunGroupAttemptCurrentExecution.slot_id,
                RunGroupAttemptExecution.attempt_number
                == RunGroupAttemptCurrentExecution.attempt_number,
            ),
        )
        .join(
            JobSubmission,
            JobSubmission.job_id == RunGroupAttemptCurrentExecution.job_id,
        )
        .where(
            RunGroupAttemptSlot.group_id == UUID(multi["group_id"]),
            RunGroupAttemptSlot.task_id == second_task_id,
        )
    )
    refreshed_job = await session.get(JobSubmission, second_job_id)
    assert refreshed_job is not None and refreshed_job.cancel_requested_at is not None
    assert bool(slot_awaiting) is False
