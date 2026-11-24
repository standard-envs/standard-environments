"""Outside-score writes reach campaign tiles through the real score drain."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from uuid import UUID

import pytest
import sqlalchemy as sa
from test_benchmark_sharing_authoring_locks import _wait_locked
from test_campaign_cells import (
    _cells,
    _fresh_campaign,
    _grading,
    _land,
    _plain_job,
    _trial,
)
from test_campaign_outside_scores import _outside
from test_campaign_reconcile import _hand_back, _stray_claim
from test_campaign_returned_scores import _committed_sessions
from test_campaigns_api import _bench, _other_run, _range
from test_campaigns_api import _start as _start_library
from test_campaigns_custom_api import _community
from test_campaigns_custom_api import _start as _start_community
from test_dataset_reads_api import CURATOR
from test_fork_run_returns import _fork
from test_round_completion_api import OTHER
from test_transaction_lock_order import _cross, _deadlocks

from ge_api.db.clock import database_now
from ge_api.db.tables import (
    CampaignFollowAsk,
    CampaignTask,
    CanonicalDatasetTask,
    JobSubmission,
    RunGroup,
    RunGroupAttemptExecution,
    Task,
    Trial,
    TrialOutcome,
)
from ge_api.services import campaign_cells, campaign_expiry, campaigns
from ge_api.services.campaign_follow_asks import drain_follow_asks, finish_ask
from ge_api.services.lock_order import lock_families
from ge_api.testing import as_user
from ge_core.ports.runner import RunStatus


async def _library(client, session, fake_catalogs) -> tuple[dict, Task]:
    """Start with the first pledge held and choose an untouched Library task."""
    dataset, run = await _bench(client, session, fake_catalogs, count=3)
    await session.commit()
    started = await _start_library(client, dataset, run, last=0)
    task = (
        await session.scalars(
            sa.select(Task)
            .join(CanonicalDatasetTask, CanonicalDatasetTask.task_id == Task.task_id)
            .where(
                CanonicalDatasetTask.dataset_id == UUID(dataset),
                CanonicalDatasetTask.ordinal == 1,
            )
        )
    ).one()
    assert (
        await session.get(CampaignTask, (UUID(started["campaign_id"]), task.task_id))
        is None
    )
    return started, task


async def _score_kept(session, trial_id: UUID) -> None:
    """Check the score was projected before inspecting the separate campaign write."""
    outcome = await session.get_one(TrialOutcome, trial_id)
    assert (outcome.authoritative, outcome.eligible) == (True, True)
    assert outcome.score_reward is not None


async def test_library_score_creates_a_tile_in_its_commit(
    client, session, users, fake_catalogs
) -> None:
    """A public outside job fills an absent Library tile within its score commit."""
    started, task = await _library(client, session, fake_catalogs)
    job = await _plain_job(session, task.task_id)
    trial = await _land(session, job, reward=0.5)
    await _score_kept(session, trial.trial_id)

    tile = await session.get(
        CampaignTask,
        (UUID(started["campaign_id"]), task.task_id),
        populate_existing=True,
    )
    assert tile is not None, "score commit did not create the Library tile"
    assert (tile.ordinal, tile.state, tile.trial_id, tile.group_id) == (
        1,
        "finished",
        trial.trial_id,
        None,
    )
    assert (await _fresh_campaign(session, started)).finished_count == 1


async def test_community_score_fills_only_a_shared_groups_open_tile(
    client, session, users, fake_catalogs
) -> None:
    """Only the shared Community group may fill a tile in its score commit."""
    benchmark, run, tasks = await _community(client, session, fake_catalogs)
    started = await _start_community(client, benchmark, run)
    source = {"custom_benchmark_id": benchmark}
    [private] = await _outside(client, session, source, run, [tasks[2]], key="private")
    group = (
        await session.scalars(
            sa.select(RunGroup)
            .join(
                RunGroupAttemptExecution,
                RunGroupAttemptExecution.group_id == RunGroup.group_id,
            )
            .where(RunGroupAttemptExecution.job_id == private.job_id)
        )
    ).one()
    assert group.campaign_id is None
    group.owner_only = True
    await session.commit()
    private_trial = await _land(session, private, reward=0.75)
    await _score_kept(session, private_trial.trial_id)

    [public] = await _outside(client, session, source, run, [tasks[3]], key="public")
    public_trial = await _land(session, public, reward=0.25)
    await _score_kept(session, public_trial.trial_id)

    tiles = await _cells(session, started["campaign_id"])
    assert (tiles[2].state, tiles[2].trial_id) == ("open", None)
    assert (tiles[3].state, tiles[3].trial_id) == ("finished", public_trial.trial_id)
    assert (await _fresh_campaign(session, started)).finished_count == 1


async def test_community_regrade_that_first_scores_fills_the_open_tile(
    client, session, users, fake_catalogs
) -> None:
    """A newly counted regrade uses its root run's shared Community group."""
    benchmark, run, tasks = await _community(client, session, fake_catalogs)
    started = await _start_community(client, benchmark, run)
    [job] = await _outside(
        client, session, {"custom_benchmark_id": benchmark}, run, [tasks[2]]
    )
    original = await _land(session, job, reward=None)
    assert (await _cells(session, started["campaign_id"]))[2].state == "open"

    regrade = await _grading(session, job, original)
    trial = await _land(session, regrade, reward=0.75)
    await _score_kept(session, trial.trial_id)

    tile = (await _cells(session, started["campaign_id"]))[2]
    assert (tile.state, tile.job_id, tile.trial_id) == (
        "finished",
        regrade.job_id,
        trial.trial_id,
    )
    assert (await _fresh_campaign(session, started)).finished_count == 1


@pytest.mark.parametrize("replay", [False, True], ids=["commit", "family-only-ask"])
async def test_registering_a_fork_return_carries_its_existing_score(
    client, session, users, fake_catalogs, monkeypatch, replay
) -> None:
    """A parent-family event carries a score that the private fork already has."""
    started, parent = await _library(client, session, fake_catalogs)
    campaign_id = UUID(started["campaign_id"])
    key = (campaign_id, parent.task_id)
    fork = await _fork(session, parent)
    job = await _plain_job(session, fork.task_id, by=CURATOR)
    trial = await _land(session, job, reward=0.5)
    await _score_kept(session, trial.trial_id)
    assert await session.get(CampaignTask, key) is None

    async def fail_follow(*args, **kwargs):
        """Leave the committed registration's parent family in its durable ask."""
        raise RuntimeError("fork return follow failed")

    with monkeypatch.context() as failed:
        if replay:
            failed.setattr(campaign_cells, "follow_jobs", fail_follow)
        returned = await client.post(
            f"/forks/{fork.task_id}/return-runs", headers=as_user(CURATOR)
        )
    assert returned.status_code == 200, returned.text
    if replay:
        assert await session.get(CampaignTask, key) is None
        [ask] = await session.scalars(sa.select(CampaignFollowAsk))
        assert (ask.job_ids, ask.family_orgs, ask.family_names) == (
            [],
            [parent.org],
            [parent.name],
        )
        assert await finish_ask(session, ask.ask_id) == []
        await session.commit()
        assert await session.get(CampaignFollowAsk, ask.ask_id) is None

    tile = await session.get(CampaignTask, key, populate_existing=True)
    assert tile is not None, "the parent-family commit did not carry the fork score"
    assert (tile.ordinal, tile.state, tile.trial_id, tile.group_id) == (
        1,
        "finished",
        trial.trial_id,
        None,
    )
    assert (await _fresh_campaign(session, started)).finished_count == 1


async def test_a_failed_outside_follow_replays_the_committed_score(
    client, api_app, isolated_engine, fake_catalogs, monkeypatch
) -> None:
    """A retry finishes the outside tile from the jobs recorded by the score commit."""
    factory = await _committed_sessions(api_app, isolated_engine, monkeypatch)
    async with factory() as session:
        started, task = await _library(client, session, fake_catalogs)
        key = (UUID(started["campaign_id"]), task.task_id)
        job = await _plain_job(session, task.task_id)

        async def fail_follow(*args, **kwargs):
            """Fail the follow savepoint after the score has been projected."""
            raise RuntimeError("outside follow failed")

        with monkeypatch.context() as failed:
            failed.setattr(campaign_cells, "follow_jobs", fail_follow)
            trial = await _land(session, job, reward=0.5)

    async with factory() as observer:
        await _score_kept(observer, trial.trial_id)
        [ask] = await observer.scalars(sa.select(CampaignFollowAsk))
        assert job.job_id in ask.job_ids
        assert await observer.get(CampaignTask, key) is None

    assert await drain_follow_asks(factory) == (True, False)

    async with factory() as observer:
        tile = await observer.get(CampaignTask, key)
        assert tile is not None, "the retry did not carry the committed outside score"
        assert (tile.state, tile.trial_id) == ("finished", trial.trial_id)
        assert (await _fresh_campaign(observer, started)).finished_count == 1
        assert await observer.scalar(sa.select(CampaignFollowAsk.ask_id)) is None


async def test_a_mixed_outside_follow_and_an_ordered_join_do_not_deadlock(
    client, api_app, isolated_engine, fake_catalogs, monkeypatch
) -> None:
    """A join owns the lower insert before the score can take the upper tile."""
    factory = await _committed_sessions(api_app, isolated_engine, monkeypatch)
    async with factory() as setup:
        dataset, run = await _bench(client, setup, fake_catalogs, count=3)
        other = await _other_run(client, setup, run)
        await setup.commit()
    started = await _start_library(client, dataset, run, first=1, last=2)
    campaign_id = UUID(started["campaign_id"])
    async with factory() as setup:
        await _hand_back(setup, started, ordinal=2)
        task_ids = (
            await setup.scalars(
                sa.select(CanonicalDatasetTask.task_id)
                .where(
                    CanonicalDatasetTask.dataset_id == UUID(dataset),
                    CanonicalDatasetTask.ordinal.in_((0, 2)),
                )
                .order_by(CanonicalDatasetTask.ordinal)
            )
        ).all()
        assert len(task_ids) == 2
        assert await setup.get(CampaignTask, (campaign_id, task_ids[0])) is None
        await setup.execute(
            sa.text("""
            CREATE FUNCTION test_pause_outside_join() RETURNS trigger
            LANGUAGE plpgsql AS $$
            BEGIN
              IF NEW.join_key = 'outside-order-join' AND NEW.ordinal = 2 THEN
                PERFORM pg_advisory_xact_lock(4730051);
              END IF;
              RETURN NEW;
            END;
            $$
        """)
        )
        await setup.execute(
            sa.text("""
            CREATE TRIGGER test_pause_outside_join
            BEFORE INSERT ON campaign_tasks
            FOR EACH ROW EXECUTE FUNCTION test_pause_outside_join()
        """)
        )
        await setup.commit()

    entering = asyncio.Event()
    claim = campaigns._claim
    pids = []

    async def observe_claim(session, join, principal, **kwargs):
        """Record the join's backend before entering its real ordered upsert."""
        if join.key == "outside-order-join":
            pids.append(await session.scalar(sa.text("SELECT pg_backend_pid()")))
            entering.set()
        return await claim(session, join, principal, **kwargs)

    monkeypatch.setattr(campaigns, "_claim", observe_claim)

    async def join():
        """Launch from the actual join route across the sparse Library range."""
        return await client.post(
            f"/campaigns/{campaign_id}/joins",
            json=_range(other, 0, 2, "outside-order-join"),
            headers=as_user(OTHER),
        )

    with _deadlocks(isolated_engine) as deadlocks:
        async with factory() as gate, factory() as scores, factory() as observer:
            await gate.execute(sa.text("SELECT pg_advisory_xact_lock(4730051)"))
            writer_pid = await scores.scalar(sa.text("SELECT pg_backend_pid()"))
            trials = []
            for task_id in task_ids:
                job = await _plain_job(scores, task_id)
                trials.append(await _trial(scores, job, reward=0.5))
                job.status = job.terminal_status = RunStatus.SUCCEEDED

            joining = asyncio.create_task(join())
            scoring = None
            try:
                await asyncio.wait_for(entering.wait(), 20)
                [join_pid] = pids
                await _wait_locked(observer, join_pid, joining)
                await observer.rollback()
                scoring = asyncio.create_task(scores.commit())
                await _wait_locked(observer, writer_pid, scoring)
                await gate.commit()
                joined, _ = await asyncio.wait_for(asyncio.gather(joining, scoring), 30)
            finally:
                for pending in (joining, scoring):
                    if pending is not None and not pending.done():
                        pending.cancel()
                await asyncio.gather(
                    *(pending for pending in (joining, scoring) if pending is not None),
                    return_exceptions=True,
                )

    assert not deadlocks, deadlocks
    assert joined.status_code == 202, joined.text
    assert joined.json()["claimed"] == 2
    group_id = UUID(joined.json()["group_id"])
    async with factory() as check:
        tiles = {cell.ordinal: cell for cell in await _cells(check, campaign_id)}
        assert [(tiles[i].state, tiles[i].group_id) for i in (0, 2)] == [
            ("claimed", group_id),
            ("claimed", group_id),
        ]
        for trial in trials:
            await _score_kept(check, trial.trial_id)
        groups = await check.scalars(
            sa.select(RunGroup.group_id).where(RunGroup.campaign_id == campaign_id)
        )
        assert set(groups) == {UUID(started["group_id"]), group_id}
        assert (await _fresh_campaign(check, started)).finished_count == 0


async def test_a_score_waits_for_expiry_to_open_an_unbound_claim(
    client, api_app, isolated_engine, fake_catalogs, monkeypatch
) -> None:
    """A score arriving after expiry's read carries the tile once expiry commits."""
    factory = await _committed_sessions(api_app, isolated_engine, monkeypatch)
    async with factory() as seed:
        started, task = await _library(client, seed, fake_catalogs)
        campaign_id = UUID(started["campaign_id"])
        await _stray_claim(seed, started, age=timedelta(minutes=16))
        claimed = await seed.get_one(CampaignTask, (campaign_id, task.task_id))
        assert claimed.state == "claimed" and claimed.group_id is None

    passed_carry, release = asyncio.Event(), asyncio.Event()
    adopt = campaign_expiry.adopt_scored

    async def hold_expiry_after_read(*args, **kwargs):
        """Hold expiry's real tile lock after its carry misses the new score."""
        adopted = await adopt(*args, **kwargs)
        assert not adopted
        passed_carry.set()
        await release.wait()
        return adopted

    monkeypatch.setattr(campaign_expiry, "adopt_scored", hold_expiry_after_read)
    with _deadlocks(isolated_engine) as deadlocks:
        async with factory() as expiry, factory() as scores, factory() as observer:
            writer_pid = await scores.scalar(sa.text("SELECT pg_backend_pid()"))
            job = await _plain_job(scores, task.task_id)
            trial = await _trial(scores, job, reward=0.5)
            job.status = job.terminal_status = RunStatus.SUCCEEDED

            async def expire() -> None:
                """Process the real deadline through expiry's per-campaign commit."""
                await campaign_expiry.expire_due_campaigns(
                    expiry, await database_now(expiry)
                )

            await _cross(
                expire, scores.commit, passed_carry, release, observer, writer_pid
            )

    assert not deadlocks, deadlocks
    async with factory() as check:
        await _score_kept(check, trial.trial_id)
        tile = await check.get_one(CampaignTask, (campaign_id, task.task_id))
        assert (tile.state, tile.group_id, tile.trial_id) == (
            "finished",
            None,
            trial.trial_id,
        )
        assert (await _fresh_campaign(check, started)).finished_count == 1


async def test_a_replayed_outside_score_waits_for_its_familys_regrade(
    client, api_app, isolated_engine, fake_catalogs, monkeypatch
) -> None:
    """Replay waits for the score family and reads the new authoritative grade."""
    factory = await _committed_sessions(api_app, isolated_engine, monkeypatch)
    async with factory() as seed:
        started, task = await _library(client, seed, fake_catalogs)
        key = (UUID(started["campaign_id"]), task.task_id)
        family = (task.org, task.name)
        job = await _plain_job(seed, task.task_id)

        async def fail_follow(*args, **kwargs):
            """Fail the follow savepoint and retain the original score's ask."""
            raise RuntimeError("outside follow failed")

        with monkeypatch.context() as failed:
            failed.setattr(campaign_cells, "follow_jobs", fail_follow)
            original = await _land(seed, job, reward=0.5)
        await _score_kept(seed, original.trial_id)
        [ask_id] = await seed.scalars(sa.select(CampaignFollowAsk.ask_id))

    with _deadlocks(isolated_engine) as deadlocks:
        async with factory() as grading, factory() as replay, factory() as observer:
            regrade = await _grading(
                grading,
                await grading.get_one(JobSubmission, job.job_id),
                await grading.get_one(Trial, original.trial_id),
            )
            newer = await _trial(grading, regrade, reward=0.75, version="0.155.0")
            regrade.status = regrade.terminal_status = RunStatus.SUCCEEDED
            await lock_families(grading, [family])
            replay_pid = await replay.scalar(sa.text("SELECT pg_backend_pid()"))

            async def finish() -> None:
                """Consume the persisted ask in a separate transaction."""
                await finish_ask(replay, ask_id)
                await replay.commit()

            replaying = asyncio.create_task(finish())
            try:
                await _wait_locked(observer, replay_pid, replaying)
                await grading.commit()
                await asyncio.wait_for(replaying, 20)
            finally:
                if not replaying.done():
                    replaying.cancel()
                await asyncio.gather(replaying, return_exceptions=True)

    assert not deadlocks, deadlocks
    async with factory() as check:
        await _score_kept(check, newer.trial_id)
        assert await check.get(CampaignTask, key) is None
        assert await check.get(CampaignFollowAsk, ask_id) is None
        assert (await _fresh_campaign(check, started)).finished_count == 0
