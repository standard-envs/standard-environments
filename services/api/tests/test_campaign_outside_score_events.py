"""Outside-score writes reach campaign tiles through the real score drain."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest
import sqlalchemy as sa
from run_groups_api_support import USER, _children
from skill2env_support import add_generation
from sqlalchemy.dialects.postgresql import Insert
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession
from test_benchmark_sharing_authoring_locks import _wait_locked
from test_campaign_cells import (
    OTHER_JUDGE,
    _cells,
    _finish,
    _fresh_campaign,
    _grading,
    _land,
    _plain_job,
    _trial,
)
from test_campaign_close_lock_order import CAMPAIGN_LOCK, _statements
from test_campaign_closed_benchmark_follow import _close
from test_campaign_outside_scores import OPUS_JUDGE, _outside
from test_campaign_reconcile import _hand_back, _stray_claim
from test_campaign_returned_scores import (
    _committed_sessions,
    _outside_score_owed_to_the_sweep,
)
from test_campaigns_api import ADMIN, _bench, _other_run, _range
from test_campaigns_api import _start as _start_library
from test_campaigns_custom_api import _community, _publish
from test_campaigns_custom_api import _start as _start_community
from test_custom_benchmarks_api import BODY, _create, _versions
from test_dataset_reads_api import CURATOR
from test_fork_run_returns import _fork
from test_round_completion_api import OTHER, _own_api_key
from test_transaction_lock_order import _cross, _deadlocks

from ge_api.db.clock import database_now
from ge_api.db.tables import (
    CampaignFollowAsk,
    CampaignTask,
    CanonicalDatasetTask,
    JobSubmission,
    RunGroup,
    RunGroupAttemptExecution,
    ScoreRefreshQueue,
    Skill2EnvTaskOrigin,
    Task,
    TaskRunReturn,
    Trial,
    TrialOutcome,
)
from ge_api.db.tables.tasks import GENERATED_ORIGIN_UNAPPROVED
from ge_api.routers import forks
from ge_api.services import (
    campaign_cells,
    campaign_expiry,
    campaign_follow_asks,
    campaigns,
    score_projection,
)
from ge_api.services.campaign_follow_asks import drain_follow_asks, finish_ask
from ge_api.services.evaluation_config import same_judge
from ge_api.services.lock_order import lock_families
from ge_api.testing import as_user
from ge_core.models.review import ReviewState
from ge_core.ports.runner import RunStatus


async def _library(
    client, session, fake_catalogs, *, count: int = 3
) -> tuple[dict, Task]:
    """Start with the first pledge held and choose an untouched Library task."""
    dataset, run = await _bench(client, session, fake_catalogs, count=count)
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


@pytest.mark.parametrize("fenced", [True, False], ids=["inline", "deferred"])
async def test_a_close_follows_a_library_score_with_a_source_fence(
    fenced, client, session, users, fake_catalogs, monkeypatch
) -> None:
    """A fenced close locks both campaigns before insert, otherwise replay carries."""
    dataset, run = await _bench(client, session, fake_catalogs, count=3)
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
    await session.commit()
    started = await _start_library(client, dataset, run, last=0)
    holder = await _create(client, {**BODY, "tasks": _versions([task])}, user=ADMIN)
    holder_id = holder["benchmark_id"]
    await _publish(client, holder_id)
    ending = await _start_community(client, holder_id, run, last=0) if fenced else None

    key = (UUID(started["campaign_id"]), task.task_id)
    job = await _plain_job(session, task.task_id)
    trial = await _outside_score_owed_to_the_sweep(
        session, monkeypatch, job, reward=0.75
    )
    await _score_kept(session, trial.trial_id)
    assert await session.get(CampaignTask, key) is None
    assert (await _fresh_campaign(session, started)).finished_count == 0

    old_asks = set(await session.scalars(sa.select(CampaignFollowAsk.ask_id)))
    family = (task.org, task.name)
    if fenced:
        session.add(
            ScoreRefreshQueue(
                task_org=family[0], task_name=family[1], job_id=job.job_id
            )
        )
    with monkeypatch.context() as close, _statements(session) as seen:
        # The real close projects and takes the fence before it locks campaigns.
        close.setitem(session.info, "score_projector", False)
        await _close(client, UUID(holder_id), "unpublish")

    inserts = [
        index
        for index, (sql, _) in enumerate(seen)
        if sql.startswith("INSERT INTO campaign_tasks") and "AS scored_tiles" in sql
    ]
    if ending is not None:
        assert (await _fresh_campaign(session, ending)).status == "ended"
        expected = sorted([key[0], UUID(ending["campaign_id"])])
        [insert_at] = inserts
        [(lock_at, lock_sql, campaign_ids)] = [
            (index, sql, [UUID(str(value)) for value in array])
            for index, (sql, parameters) in enumerate(seen)
            if (match := CAMPAIGN_LOCK.match(sql)) and match[1] == "FOR UPDATE"
            for array in parameters
            if isinstance(array, list | tuple)
            and set(map(str, array)) == set(map(str, expected))
        ]
        [source_at] = [
            index
            for index, (sql, parameters) in enumerate(seen)
            if "pg_advisory_xact_lock" in sql
            and [f"score:{family[0]}/{family[1]}"] in parameters
        ]
        assert source_at < lock_at < insert_at
        assert campaign_ids == expected
        assert "ORDER BY campaigns.campaign_id FOR UPDATE" in lock_sql
    else:
        assert not inserts
        assert await session.get(CampaignTask, key) is None
        assert (await _fresh_campaign(session, started)).finished_count == 0
        [ask] = await session.scalars(
            sa.select(CampaignFollowAsk).where(
                CampaignFollowAsk.ask_id.not_in(old_asks)
            )
        )
        assert (ask.job_ids, ask.campaign_ids) == ([], [])
        assert list(zip(ask.family_orgs, ask.family_names, strict=True)) == [family]
        assert await finish_ask(session, ask.ask_id) == []
        await session.commit()

    tile = await session.get_one(CampaignTask, key)
    assert (tile.state, tile.trial_id, tile.reward) == (
        "finished",
        trial.trial_id,
        0.75,
    )
    campaign = await _fresh_campaign(session, started)
    assert (campaign.finished_count, campaign.score_so_far) == (1, 0.75)


async def test_a_library_tile_materialized_during_preparation_is_locked_then_reread(
    client, api_app, isolated_engine, fake_catalogs, monkeypatch
) -> None:
    """A conflicting insert locks the new open tile before the existing-row follow."""
    sessions = await _committed_sessions(api_app, isolated_engine, monkeypatch)
    async with sessions() as scores:
        started, task = await _library(client, scores, fake_catalogs)
        key = (UUID(started["campaign_id"]), task.task_id)
        job = await _plain_job(scores, task.task_id)
        prepare = campaigns.prepare_library_follow_tiles
        insert = campaigns.insert_follow_tiles
        probes = []

        async def materialize_after_read(session, pairs):
            """Commit the competing row after the scoring transaction saw it absent."""
            prepared = await prepare(session, pairs)
            if key in prepared:
                async with sessions() as other:
                    other.add(
                        CampaignTask(
                            campaign_id=key[0],
                            task_id=key[1],
                            ordinal=1,
                            task_name=task.qualified_name,
                            **campaigns.open_cell(await database_now(other)),
                        )
                    )
                    await other.commit()
            return prepared

        async def probe_conflict(session, rows):
            """Observe the conflict before the existing-tile follow reads it."""
            inserted = await insert(session, rows)
            tile = await session.get_one(CampaignTask, key, populate_existing=True)
            state = None
            async with sessions() as observer:
                try:
                    await observer.scalar(
                        sa.select(CampaignTask.task_id)
                        .where(
                            CampaignTask.campaign_id == key[0],
                            CampaignTask.task_id == key[1],
                        )
                        .with_for_update(nowait=True)
                    )
                except DBAPIError as exc:
                    state = getattr(exc.orig, "sqlstate", None)
            probes.append((key in inserted, tile.state, tile.trial_id, state))
            return inserted

        monkeypatch.setattr(
            campaigns, "prepare_library_follow_tiles", materialize_after_read
        )
        monkeypatch.setattr(campaigns, "insert_follow_tiles", probe_conflict)
        trial = await _land(scores, job, reward=0.75)
        await _score_kept(scores, trial.trial_id)

    assert probes == [(False, "open", None, "55P03")]
    async with sessions() as check:
        tile = await check.get_one(CampaignTask, key)
        assert (tile.state, tile.trial_id) == ("finished", trial.trial_id)


async def test_community_score_from_a_group_with_an_unapproved_sibling_stays_hidden(
    client, session, users, fake_catalogs
) -> None:
    """A retained group stays hidden even when the scored task itself is readable."""
    benchmark, run, tasks = await _community(client, session, fake_catalogs)
    await _publish(client, benchmark, published=False)
    generation = await add_generation(session, ADMIN)
    pending = await session.get_one(Task, tasks[-1])
    pending.state = ReviewState.DRAFT
    pending.generated_origin = GENERATED_ORIGIN_UNAPPROVED
    session.add(
        Skill2EnvTaskOrigin(
            task_id=pending.task_id,
            digest=pending.digest,
            generation_id=generation.generation_id,
            evidence_digest="sha256:" + "b" * 64,
            validated_at=datetime.now(UTC),
        )
    )
    await session.commit()

    created = await client.post(
        "/run-groups",
        json={
            "custom_benchmark_id": benchmark,
            "selection": {
                "mode": "subset",
                "task_ids": [str(tasks[2]), str(pending.task_id)],
            },
            "idempotency_key": "made-while-private",
            "run": {**run, "credential_id": await _own_api_key(client, session, ADMIN)},
        },
        headers=as_user(ADMIN),
    )
    assert created.status_code == 202, created.text
    jobs = {job.task_id: job for job in await _children(session, created)}
    assert jobs.keys() == {tasks[2], pending.task_id}

    edited = await client.put(
        f"/custom-benchmarks/{benchmark}/tasks",
        json={
            "task_ids": [str(task_id) for task_id in tasks[:-1]],
            "expected_task_ids": [str(task_id) for task_id in tasks],
        },
        headers=as_user(ADMIN),
    )
    assert edited.status_code == 200, edited.text
    await _publish(client, benchmark)
    group_id = created.json()["group_id"]
    assert not (await session.get_one(RunGroup, UUID(group_id))).owner_only
    hidden = await client.get(f"/run-groups/{group_id}", headers=as_user(USER))
    assert hidden.status_code == 404, hidden.text
    started = await _start_community(client, benchmark, run)

    hidden_trial = await _land(session, jobs[tasks[2]], reward=0.75)
    await _score_kept(session, hidden_trial.trial_id)
    [visible] = await _outside(
        client, session, {"custom_benchmark_id": benchmark}, run, [tasks[3]]
    )
    visible_trial = await _land(session, visible, reward=0.25)
    await _score_kept(session, visible_trial.trial_id)

    tiles = await _cells(session, started["campaign_id"])
    assert (tiles[2].state, tiles[2].trial_id) == ("open", None)
    assert (tiles[3].state, tiles[3].trial_id) == ("finished", visible_trial.trial_id)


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


async def _register_fork_return(client, monkeypatch, fork_id, *, defer: bool) -> None:
    """Register a real return and optionally preserve its failed follow ask."""

    async def fail_follow(*args, **kwargs):
        """Leave the committed registration's parent family in its durable ask."""
        raise RuntimeError("fork return follow failed")

    with monkeypatch.context() as failed:
        if defer:
            failed.setattr(campaign_cells, "follow_jobs", fail_follow)
        returned = await client.post(
            f"/forks/{fork_id}/return-runs", headers=as_user(CURATOR)
        )
    assert returned.status_code == 200, returned.text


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

    await _register_fork_return(client, monkeypatch, fork.task_id, defer=replay)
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


async def test_a_fork_scored_after_registration_fills_its_live_parent_tile(
    client, session, users, fake_catalogs, monkeypatch
) -> None:
    """The fork's first score commit reaches its parent through an earlier return."""
    started, parent = await _library(client, session, fake_catalogs, count=2)
    key = (UUID(started["campaign_id"]), parent.task_id)
    fork = await _fork(session, parent)
    await _register_fork_return(client, monkeypatch, fork.task_id, defer=False)
    returned = await session.get_one(TaskRunReturn, fork.task_id)
    assert (returned.parent_org, returned.parent_name) == (parent.org, parent.name)
    assert (await _fresh_campaign(session, started)).status == "filling"
    assert await session.get(CampaignTask, key) is None
    assert not (await session.scalars(sa.select(CampaignFollowAsk))).all()

    job = await _plain_job(session, fork.task_id, by=CURATOR)
    trial = await _land(session, job, reward=0.5)
    await _score_kept(session, trial.trial_id)

    tile = await session.get(CampaignTask, key, populate_existing=True)
    assert tile is not None, "fork score commit did not carry its registered return"
    assert (tile.ordinal, tile.state, tile.trial_id, tile.group_id, tile.reward) == (
        1,
        "finished",
        trial.trial_id,
        None,
        0.5,
    )
    assert (await _fresh_campaign(session, started)).finished_count == 1


async def test_parent_only_event_carries_a_fork_score_under_the_library_owner_lock(
    client, session, users, fake_catalogs, monkeypatch
) -> None:
    """Withdrawing another return lets a parent-only drain carry the remaining score."""
    started, parent = await _library(client, session, fake_catalogs, count=2)
    key = (UUID(started["campaign_id"]), parent.task_id)
    fork = await _fork(session, parent)
    withdrawn = await _fork(
        session, parent, seed="withdrawn-fork", name=f"{fork.name}-2"
    )
    await session.commit()
    await _register_fork_return(client, monkeypatch, withdrawn.task_id, defer=False)
    trial = await _land(
        session, await _plain_job(session, fork.task_id, by=CURATOR), reward=0.5
    )
    await _score_kept(session, trial.trial_id)
    await _register_fork_return(client, monkeypatch, fork.task_id, defer=True)
    assert await session.get(CampaignTask, key) is None
    old_asks = set(await session.scalars(sa.select(CampaignFollowAsk.ask_id)))
    assert len(old_asks) == 1

    with _statements(session) as seen:
        response = await client.delete(
            f"/forks/{withdrawn.task_id}/return-runs", headers=as_user(CURATOR)
        )
    assert response.status_code == 204, response.text
    assert await session.get(TaskRunReturn, withdrawn.task_id) is None
    campaign = await _fresh_campaign(session, started)
    locks = {
        lock
        for sql, args in seen
        if "pg_advisory_xact_lock" in sql
        for keys in args
        if isinstance(keys, list | tuple)
        for lock in keys
    }
    assert f"analyze-judge:{campaign.dataset_id}" in locks
    assert f"score:{fork.org}/{fork.name}" not in locks
    tile = await session.get(CampaignTask, key, populate_existing=True)
    assert tile is not None, (
        "the owner-locked parent commit did not carry the fork score"
    )
    assert (tile.state, tile.trial_id, campaign.finished_count) == (
        "finished",
        trial.trial_id,
        1,
    )
    assert set(await session.scalars(sa.select(CampaignFollowAsk.ask_id))) == old_asks


async def test_wrong_judge_regrade_adopts_the_alternate_outside_score_immediately(
    client, session, users, fake_catalogs, monkeypatch
) -> None:
    """A lost fork carry is replaced by an independent matching score in that follow."""
    started, parent = await _library(client, session, fake_catalogs, count=2)
    key = (UUID(started["campaign_id"]), parent.task_id)
    fork = await _fork(session, parent)
    fork_job = await _plain_job(session, fork.task_id, by=CURATOR)
    carried = await _land(session, fork_job, reward=0.5)
    await _score_kept(session, carried.trial_id)
    await _register_fork_return(client, monkeypatch, fork.task_id, defer=False)

    tile = await session.get_one(CampaignTask, key, populate_existing=True)
    assert (tile.state, tile.trial_id) == ("finished", carried.trial_id)

    independent_job = await _plain_job(session, parent.task_id)
    alternate = await _land(session, independent_job, reward=0.75)
    await _score_kept(session, alternate.trial_id)
    tile = await session.get_one(CampaignTask, key, populate_existing=True)
    assert (tile.state, tile.trial_id) == ("finished", carried.trial_id)

    replacement = await _grading(session, fork_job, carried, judge=OTHER_JUDGE["env"])
    wrong_judge = await _trial(session, replacement, reward=0.25)
    wrong_judge.evaluation_config = {
        **wrong_judge.evaluation_config,
        "judge": OPUS_JUDGE,
    }
    await _finish(session, replacement)

    await _score_kept(session, wrong_judge.trial_id)
    original_outcome = await session.get_one(
        TrialOutcome, carried.trial_id, populate_existing=True
    )
    assert not original_outcome.authoritative
    campaign = await _fresh_campaign(session, started)
    assert same_judge(campaign.setup["judge"], alternate.evaluation_config["judge"])
    assert not same_judge(
        campaign.setup["judge"], wrong_judge.evaluation_config["judge"]
    )
    assert wrong_judge.evaluation_config == {
        **alternate.evaluation_config,
        "judge": OPUS_JUDGE,
    }
    tile = await session.get_one(CampaignTask, key, populate_existing=True)
    assert (tile.state, tile.job_id, tile.trial_id, tile.reward, tile.group_id) == (
        "finished",
        independent_job.job_id,
        alternate.trial_id,
        0.75,
        None,
    )
    assert (await _fresh_campaign(session, started)).finished_count == 1


async def test_a_parent_replay_fences_a_returned_forks_replacement_grade(
    client, api_app, isolated_engine, fake_catalogs, monkeypatch
) -> None:
    """Replay holds the source family's key through the insert and recount."""
    sessions = await _committed_sessions(api_app, isolated_engine, monkeypatch)
    async with sessions() as seed:
        started, parent = await _library(client, seed, fake_catalogs, count=2)
        key = (UUID(started["campaign_id"]), parent.task_id)
        fork = await _fork(seed, parent)
        job = await _plain_job(seed, fork.task_id, by=CURATOR)
        original = await _land(seed, job, reward=0.5)
        await _score_kept(seed, original.trial_id)
        await _register_fork_return(client, monkeypatch, fork.task_id, defer=True)
        [ask] = await seed.scalars(sa.select(CampaignFollowAsk))
        assert (ask.job_ids, ask.family_orgs, ask.family_names) == (
            [],
            [parent.org],
            [parent.name],
        )
        assert await seed.get(CampaignTask, key) is None
        assert (await _fresh_campaign(seed, started)).fired_at is None

    prepared, release = asyncio.Event(), asyncio.Event()
    prepare = campaigns.prepare_library_follow_tiles
    async with sessions() as replay, sessions() as grader, sessions() as observer:

        async def pause_after_preparation(session, pairs):
            """Hold replay after selecting the stored grade and before writing it."""
            rows = await prepare(session, pairs)
            if session is replay and key in rows:
                prepared.set()
                await release.wait()
            return rows

        async def replay_ask() -> None:
            """Run the retained ask through its real follow and recount."""
            await finish_ask(replay, ask.ask_id)
            await replay.commit()

        monkeypatch.setattr(
            campaigns, "prepare_library_follow_tiles", pause_after_preparation
        )
        grader_pid = await grader.scalar(sa.select(sa.func.pg_backend_pid()))
        replay_pid = await replay.scalar(sa.select(sa.func.pg_backend_pid()))
        replacement = await _grading(
            grader,
            await grader.get_one(JobSubmission, job.job_id),
            await grader.get_one(Trial, original.trial_id),
            judge=OTHER_JUDGE["env"],
        )
        graded = await _trial(grader, replacement, reward=0.75)
        graded.evaluation_config = {**graded.evaluation_config, "judge": OPUS_JUDGE}
        replaying = asyncio.create_task(replay_ask())
        grading = None
        waited_on_fork = False
        try:
            await asyncio.wait_for(prepared.wait(), 20)
            grading = asyncio.create_task(_finish(grader, replacement))
            try:
                await _wait_locked(observer, grader_pid, grading)
            except AssertionError:
                if not grading.done():
                    raise
                await grading
                assert not (
                    await observer.get_one(TrialOutcome, original.trial_id)
                ).authoritative
                assert await observer.get(CampaignTask, key) is None
            else:
                waited_on_fork = bool(
                    await observer.scalar(
                        sa.text(
                            "SELECT wait_event = 'advisory'"
                            " AND :replay = ANY(pg_blocking_pids(pid))"
                            " FROM pg_stat_activity WHERE pid = :grader"
                        ).bindparams(replay=replay_pid, grader=grader_pid)
                    )
                )
            release.set()
            await asyncio.wait_for(asyncio.gather(replaying, grading), 30)
        finally:
            release.set()
            active = [task for task in (replaying, grading) if task is not None]
            for unfinished in active:
                if not unfinished.done():
                    unfinished.cancel()
            await asyncio.gather(*active, return_exceptions=True)

    async with sessions() as check:
        await _score_kept(check, graded.trial_id)
        tile = await check.get_one(CampaignTask, key)
        assert (tile.state, tile.trial_id) == ("open", None)
        assert await check.get(CampaignFollowAsk, ask.ask_id) is None
        assert waited_on_fork


async def test_a_return_crossing_replay_lock_planning_keeps_the_original_ask(
    client, api_app, isolated_engine, fake_catalogs, monkeypatch
) -> None:
    """A fork registered after the planning read must wait for a newly fenced replay."""
    sessions = await _committed_sessions(api_app, isolated_engine, monkeypatch)
    async with sessions() as seed:
        started, parent = await _library(client, seed, fake_catalogs, count=2)
        key = (UUID(started["campaign_id"]), parent.task_id)
        fork = await _fork(seed, parent)
        job = await _plain_job(seed, fork.task_id, by=CURATOR)
        trial = await _land(seed, job, reward=0.5)
        await _score_kept(seed, trial.trial_id)
        await _register_fork_return(client, monkeypatch, fork.task_id, defer=True)
        [ask_id] = await seed.scalars(sa.select(CampaignFollowAsk.ask_id))
        undone = await client.delete(
            f"/forks/{fork.task_id}/return-runs", headers=as_user(CURATOR)
        )
        assert undone.status_code == 204, undone.text
        assert await seed.get(TaskRunReturn, fork.task_id) is None

    lock = campaign_follow_asks.lock_families

    async def register_before_lock(session, families):
        """Commit a new return between the original ask's read and its family locks."""
        assert families == {(parent.org, parent.name)}
        await _register_fork_return(client, monkeypatch, fork.task_id, defer=True)
        await lock(session, families)

    with monkeypatch.context() as crossed:
        crossed.setattr(campaign_follow_asks, "lock_families", register_before_lock)
        drained = await drain_follow_asks(sessions)
    async with sessions() as check:
        assert await check.get(TaskRunReturn, fork.task_id) is not None
        assert await check.get(CampaignTask, key) is None
        assert (await _fresh_campaign(check, started)).fired_at is None
        assert await check.get(CampaignFollowAsk, ask_id) is not None
    assert drained == (True, True)

    assert await drain_follow_asks(sessions) == (True, False)
    async with sessions() as check:
        tile = await check.get_one(CampaignTask, key)
        assert (tile.state, tile.trial_id) == ("finished", trial.trial_id)
        assert (await _fresh_campaign(check, started)).finished_count == 1
        assert await check.get(CampaignFollowAsk, ask_id) is None


@pytest.mark.parametrize(
    "return_first", [False, True], ids=["grade-first", "return-first"]
)
async def test_fork_return_and_replacement_grade_follow_the_fork_family_lock(
    client, api_app, isolated_engine, fake_catalogs, monkeypatch, return_first
) -> None:
    """A return and a replacement grade serialize at the fork's score-family key."""
    sessions = await _committed_sessions(api_app, isolated_engine, monkeypatch)
    async with sessions() as setup:
        started, parent = await _library(client, setup, fake_catalogs, count=2)
        key = (UUID(started["campaign_id"]), parent.task_id)
        fork = await _fork(setup, parent)
        job = await _plain_job(setup, fork.task_id, by=CURATOR)
        original = await _land(setup, job, reward=0.5)
        await _score_kept(setup, original.trial_id)
        fork_id, job_id, trial_id = fork.task_id, job.job_id, original.trial_id
        campaign = await _fresh_campaign(setup, started)
        assert (campaign.status, campaign.fired_at, campaign.claimed_count) == (
            "filling",
            None,
            1,
        )
        assert await setup.get(CampaignTask, key) is None

    reached, release = asyncio.Event(), asyncio.Event()
    return_pid = asyncio.get_running_loop().create_future()
    return_session = None
    return_runs = forks.return_runs
    execute = AsyncSession.execute
    project = score_projection._project_and_mark

    async def record_return(session, *args):
        """Identify the backend running the real return request."""
        nonlocal return_session
        return_session = session
        return_pid.set_result(await session.scalar(sa.select(sa.func.pg_backend_pid())))
        return await return_runs(session, *args)

    async def pause_return_carry(session, statement, *args, **kwargs):
        """Pause the return after its carry has read the original vote."""
        if (
            return_first
            and session is return_session
            and isinstance(statement, Insert)
            and statement.table.name == CampaignTask.__tablename__
        ):
            reached.set()
            await release.wait()
        return await execute(session, statement, *args, **kwargs)

    async with sessions() as grader, sessions() as observer:

        async def pause_grade_projection(session, *args):
            """Pause after the grading commit took its real score-family lock."""
            if not return_first and session is grader:
                reached.set()
                await release.wait()
            return await project(session, *args)

        monkeypatch.setattr(forks, "return_runs", record_return)
        monkeypatch.setattr(AsyncSession, "execute", pause_return_carry)
        monkeypatch.setattr(
            score_projection, "_project_and_mark", pause_grade_projection
        )

        grader_pid = await grader.scalar(sa.select(sa.func.pg_backend_pid()))
        job = await grader.get_one(JobSubmission, job_id)
        original = await grader.get_one(Trial, trial_id)
        replacement = await _grading(grader, job, original, judge=OTHER_JUDGE["env"])
        graded = await _trial(grader, replacement, reward=0.75)
        graded.evaluation_config = {**graded.evaluation_config, "judge": OPUS_JUDGE}

        async def register():
            """Send the public route through the original service and commit hook."""
            return await client.post(
                f"/forks/{fork_id}/return-runs", headers=as_user(CURATOR)
            )

        holding = asyncio.create_task(
            register() if return_first else _finish(grader, replacement)
        )
        crossing = None
        blocked = False
        try:
            await asyncio.wait_for(reached.wait(), 20)
            crossing = asyncio.create_task(
                _finish(grader, replacement) if return_first else register()
            )
            returning = holding if return_first else crossing
            pid = await asyncio.wait_for(return_pid, 20)
            waiter = grader_pid if return_first else pid
            blocker = pid if return_first else grader_pid
            try:
                await _wait_locked(observer, waiter, crossing)
            except AssertionError:
                if not crossing.done():
                    raise
            else:
                # Grader queues only the fork family; this advisory PID pins its key.
                waited_on = await observer.scalar(
                    sa.text(
                        "SELECT wait_event = 'advisory'"
                        " AND :blocker = ANY(pg_blocking_pids(pid))"
                        " FROM pg_stat_activity WHERE pid = :waiter"
                    ).bindparams(blocker=blocker, waiter=waiter)
                )
                blocked = bool(waited_on)
            release.set()
            await asyncio.wait_for(asyncio.gather(holding, crossing), 30)
            response = returning.result()
            assert response.status_code == 200, response.text
        finally:
            release.set()
            active = [task for task in (holding, crossing) if task is not None]
            for unfinished in active:
                if not unfinished.done():
                    unfinished.cancel()
            await asyncio.gather(*active, return_exceptions=True)

    async with sessions() as check:
        assert not (await check.get_one(TrialOutcome, trial_id)).authoritative
        await _score_kept(check, graded.trial_id)
        tile = await check.get(CampaignTask, key)
        campaign = await _fresh_campaign(check, started)
        if return_first:
            assert tile is not None
            assert (tile.state, tile.trial_id) == ("open", None)
            assert campaign.fired_at is not None
        else:
            assert (campaign.status, campaign.fired_at, tile is None) == (
                "filling",
                None,
                True,
            )
        assert blocked, "the second writer never waited on the fork score-family lock"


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
