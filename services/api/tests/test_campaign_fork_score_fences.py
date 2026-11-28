"""Real admissions and committed Library scores at campaign follow fences."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from uuid import UUID

import pytest
import sqlalchemy as sa
from run_groups_api_support import USER
from test_benchmark_sharing_authoring_locks import _wait_locked
from test_campaign_cells import _finish, _fresh_campaign, _trial
from test_campaign_closed_benchmark_follow import _close
from test_campaign_outside_score_events import _register_fork_return, _score_kept
from test_campaign_returned_scores import _committed_sessions
from test_campaigns_api import ADMIN, _bench, _start
from test_campaigns_custom_api import _publish
from test_custom_benchmarks_api import BODY, _create, _versions
from test_dataset_reads_api import CURATOR
from test_fork_run_returns import _fork
from test_round_completion_api import _own_api_key

from ge_api.db.tables import (
    Campaign,
    CampaignFollowAsk,
    CampaignTask,
    CanonicalDatasetTask,
    CustomBenchmark,
    JobSubmission,
    Task,
    TaskRunReturn,
    TrialOutcome,
    User,
)
from ge_api.services import campaign_cells, campaign_follow_asks, campaigns
from ge_api.services.campaign_follow_asks import finish_ask
from ge_api.services.evaluation_config import same_judge
from ge_api.testing import as_user, local_trial_dir, ship_local_run, write_bundle
from ge_core.models.credential import CredentialRole
from ge_core.ports.identity import Role

WRONG_ENV = {
    "REWARDKIT_JUDGE": "codex",
    "REWARDKIT_MODEL": "gpt-5.4-mini",
    "CODEX_MODEL_EFFORT": "high",
}
WRONG_JUDGE = {"backend": "codex", "model": "gpt-5.4-mini", "effort": "high"}


async def _admitted_job(client, session, task, run, *, user):
    """Submit an outside agent job through POST /jobs on its caller's credential."""
    response = await client.post(
        "/jobs",
        json={**run, "task_id": str(task.task_id)},
        headers=as_user(user),
    )
    assert response.status_code == 202, response.text
    job = await session.get_one(JobSubmission, UUID(response.json()["job_id"]))
    assert (job.task_id, job.submitted_by, job.retry_of_trial_id) == (
        task.task_id,
        user,
        None,
    )
    return job


async def _wrong_trial(session, job):
    """Land the setup and judge that the independent job or grading route admitted."""
    trial = await _trial(session, job, reward=0.75)
    trial.evaluation_config = {**trial.evaluation_config, "judge": WRONG_JUDGE}
    return trial


async def _starting_gap(
    client,
    api_app,
    sessions,
    fake_catalogs,
    monkeypatch,
    tmp_path,
    *,
    returned=True,
    publish_holder=False,
):
    """Land a matching score after a real start's adoption and before activation."""
    async with sessions() as seed:
        dataset, run = await _bench(client, seed, fake_catalogs, count=2)
        parent = (
            await seed.scalars(
                sa.select(Task)
                .join(
                    CanonicalDatasetTask, CanonicalDatasetTask.task_id == Task.task_id
                )
                .where(
                    CanonicalDatasetTask.dataset_id == UUID(dataset),
                    CanonicalDatasetTask.ordinal == 1,
                )
            )
        ).one()
        fork = independent = None
        scored_task, scorer, own_key = parent, USER, run["credential_id"]
        if returned:
            fork = await _fork(seed, parent)
            scored_task, scorer = fork, CURATOR
            own_key = await _own_api_key(client, seed, scorer)
        bundle = write_bundle(
            tmp_path / "scored-task-bundle", name=scored_task.qualified_name
        )
        scored_task.archive_digest = (
            await api_app.state.services.storage.put_dir_layered(bundle)
        ).digest
        await seed.commit()
        source = await _admitted_job(
            client, seed, scored_task, {**run, "credential_id": own_key}, user=scorer
        )
        if fork is not None:
            assert (await seed.get_one(User, scorer)).role == Role.ADMIN
            assert fork.contributor_id == scorer
            independent = await _admitted_job(
                client,
                seed,
                parent,
                {**run, "env": WRONG_ENV, "judge_credential_id": run["credential_id"]},
                user=USER,
            )
            assert {row.name: row.value for row in independent.env} == WRONG_ENV
            await _register_fork_return(client, monkeypatch, fork.task_id, defer=False)
            assert await seed.get(TaskRunReturn, fork.task_id) is not None
        assert not (await seed.scalars(sa.select(CampaignFollowAsk))).all()

    holder_id = None
    if publish_holder:
        # Publish before the campaign opens: publishing queues the member families,
        # so a later publish runs a fenced drain that carries the original score.
        holder = await _create(
            client, {**BODY, "tasks": _versions([parent])}, user=ADMIN
        )
        holder_id = UUID(holder["benchmark_id"])
        await _publish(client, str(holder_id))

    claim_launch_bind = campaigns._claim_launch_bind
    landed = {}

    async def score_before_activation(session, join, principal, launch, locked):
        """Run the original claim/commit, adding the score before its real launch."""

        async def launch_after_score(body, campaign_id):
            """Commit score and retained evidence while the campaign is starting."""
            async with sessions() as scoring:
                campaign = await scoring.get_one(Campaign, campaign_id)
                assert campaign.status == "starting"
                assert (
                    await scoring.get(CampaignTask, (campaign_id, parent.task_id))
                    is None
                )
                job = await scoring.get_one(JobSubmission, source.job_id)
                original = await _trial(
                    scoring,
                    job,
                    reward=0.5,
                    payload={"agent_result": {"completed": True}},
                )
                folder = local_trial_dir(
                    tmp_path / "retained", job, original.trial_name
                )
                (folder / "agent").mkdir(parents=True)
                (folder / "agent" / "trajectory.json").write_text("[]")
                (folder / "artifacts").mkdir()
                (folder / "artifacts" / "manifest.json").write_text("[]")
                (folder / "config.json").write_text("{}")
                (folder / "result.json").write_text(json.dumps(original.harbor_payload))
                await ship_local_run(scoring, job, api_app.state.services.storage)
                await _finish(scoring, job)
                await _score_kept(scoring, original.trial_id)
                assert not (await scoring.scalars(sa.select(CampaignFollowAsk))).all()
                landed["original"] = original
            admitted = await client.post(
                f"/trials/{original.trial_id}/retry-grading",
                json={"env": WRONG_ENV, "judge_credential_id": own_key},
                headers=as_user(scorer),
            )
            assert admitted.status_code == 202, admitted.text
            landed["replacement_id"] = UUID(admitted.json()["job_id"])
            return await launch(body, campaign_id)

        return await claim_launch_bind(
            session, join, principal, launch_after_score, locked
        )

    with monkeypatch.context() as starting:
        starting.setattr(campaigns, "_claim_launch_bind", score_before_activation)
        started = await _start(client, dataset, run, last=0)
    async with sessions() as check:
        campaign = await _fresh_campaign(check, started)
        original = landed["original"]
        replacement = await check.get_one(JobSubmission, landed["replacement_id"])
        assert (replacement.retry_of_trial_id, replacement.source_agent_job_id) == (
            original.trial_id,
            source.job_id,
        )
        assert replacement.task_id == original.task_id == scored_task.task_id
        assert replacement.submitted_by == scorer
        assert replacement.credential_for(CredentialRole.JUDGE) == UUID(own_key)
        assert {row.name: row.value for row in replacement.env} == WRONG_ENV
        assert same_judge(campaign.setup["judge"], original.evaluation_config["judge"])
        assert not same_judge(campaign.setup["judge"], WRONG_JUDGE)
        await _score_kept(check, original.trial_id)
        assert (campaign.status, campaign.finished_count, campaign.fired_at) == (
            "filling",
            0,
            None,
        )
        assert (
            await check.get(CampaignTask, (campaign.campaign_id, parent.task_id))
            is None
        )
        if fork is not None:
            assert await check.get(TaskRunReturn, fork.task_id) is not None
        else:
            assert await check.get(TaskRunReturn, parent.task_id) is None
        assert not (await check.scalars(sa.select(CampaignFollowAsk))).all()
    return SimpleNamespace(
        started=started,
        key=(UUID(started["campaign_id"]), parent.task_id),
        parent=parent,
        fork=fork,
        independent=independent,
        original=original,
        replacement_id=landed["replacement_id"],
        dataset=UUID(dataset),
        holder_id=holder_id,
    )


@pytest.mark.parametrize("returned", [True, False], ids=["returned-fork", "direct"])
async def test_unpublish_defers_an_unfenced_library_score(
    returned, client, api_app, isolated_engine, fake_catalogs, monkeypatch, tmp_path
) -> None:
    """A real unpublish defers an unfenced Library winner before it can become stale."""
    sessions = await _committed_sessions(api_app, isolated_engine, monkeypatch)
    scene = await _starting_gap(
        client,
        api_app,
        sessions,
        fake_catalogs,
        monkeypatch,
        tmp_path,
        returned=returned,
        publish_holder=True,
    )
    holder_id = scene.holder_id
    parent_family = (scene.parent.org, scene.parent.name)
    source = "returned-fork" if returned else "direct Library"
    stale = f"stale {source} score after unpublish"
    async with sessions() as check:
        assert not (
            await check.scalars(
                sa.select(Campaign).where(Campaign.custom_benchmark_id == holder_id)
            )
        ).all()
        await _score_kept(check, scene.original.trial_id)
        assert await check.get(CampaignTask, scene.key) is None
        assert not (await check.scalars(sa.select(CampaignFollowAsk))).all()

    prepared, release = asyncio.Event(), asyncio.Event()
    prepare = campaigns.prepare_library_follow_tiles
    async with sessions() as grader, sessions() as observer:

        async def pause_after_preparation(session, pairs):
            """Pause the close after its real preparation selects the old score."""
            rows = await prepare(session, pairs)
            if session is not grader and scene.key in rows:
                assert rows[scene.key]["trial_id"] == scene.original.trial_id
                prepared.set()
                await release.wait()
            return rows

        async def assert_deferred(session):
            """Require the committed ask and an untouched Library campaign."""
            benchmark = await session.get_one(
                CustomBenchmark, holder_id, populate_existing=True
            )
            assert (benchmark.visibility, benchmark.published_at) == ("private", None)
            tile = await session.get(CampaignTask, scene.key, populate_existing=True)
            assert tile is None, stale
            campaign = await _fresh_campaign(session, scene.started)
            assert (
                campaign.status,
                campaign.finished_count,
                campaign.score_so_far,
                campaign.fired_at,
            ) == ("filling", 0, None, None), stale
            [ask] = await session.scalars(sa.select(CampaignFollowAsk))
            assert (ask.job_ids, ask.campaign_ids) == ([], [])
            assert list(zip(ask.family_orgs, ask.family_names, strict=True)) == [
                parent_family
            ]
            return ask.ask_id

        monkeypatch.setattr(
            campaigns, "prepare_library_follow_tiles", pause_after_preparation
        )
        replacement = await grader.get_one(JobSubmission, scene.replacement_id)
        graded = await _wrong_trial(grader, replacement)
        closing = asyncio.create_task(_close(client, holder_id, "unpublish"))
        waiting = asyncio.create_task(prepared.wait())
        try:
            done, _ = await asyncio.wait(
                (closing, waiting), timeout=20, return_when=asyncio.FIRST_COMPLETED
            )
            assert done, "unpublish neither prepared its score nor committed its ask"
            if closing in done:
                await closing
                await assert_deferred(observer)
            else:
                assert prepared.is_set()
            await asyncio.wait_for(_finish(grader, replacement), 30)
            await _score_kept(observer, graded.trial_id)
            assert not (
                await observer.get_one(
                    TrialOutcome, scene.original.trial_id, populate_existing=True
                )
            ).authoritative
            assert await observer.get(CampaignTask, scene.key) is None
            release.set()
            await asyncio.wait_for(closing, 30)
        finally:
            release.set()
            for task in (closing, waiting):
                if not task.done():
                    task.cancel()
            await asyncio.gather(closing, waiting, return_exceptions=True)

        ask_id = await assert_deferred(observer)

    async with sessions() as replay:
        assert await finish_ask(replay, ask_id) == []
        await replay.commit()
    async with sessions() as check:
        await _score_kept(check, graded.trial_id)
        assert await check.get(CampaignTask, scene.key) is None
        campaign = await _fresh_campaign(check, scene.started)
        assert (
            campaign.status,
            campaign.finished_count,
            campaign.score_so_far,
            campaign.fired_at,
        ) == ("filling", 0, None, None)
        assert not (await check.scalars(sa.select(CampaignFollowAsk))).all()


async def test_job_only_replay_fences_every_returned_fork_candidate_family(
    client, api_app, isolated_engine, fake_catalogs, monkeypatch, tmp_path
) -> None:
    """A parent job-only ask fences the returned fork that is its sole fitting score."""
    sessions = await _committed_sessions(api_app, isolated_engine, monkeypatch)
    scene = await _starting_gap(
        client, api_app, sessions, fake_catalogs, monkeypatch, tmp_path
    )
    follow = campaign_cells.follow_jobs

    async def fail_parent_follow(session, job_ids, *args, **kwargs):
        """Retain the real parent score's job-only ask without losing its projection."""
        if scene.independent.job_id in job_ids:
            raise RuntimeError("retain parent job-only follow")
        return await follow(session, job_ids, *args, **kwargs)

    async with sessions() as scores:
        job = await scores.get_one(JobSubmission, scene.independent.job_id)
        parent_trial = await _wrong_trial(scores, job)
        with monkeypatch.context() as failed:
            failed.setattr(campaign_cells, "follow_jobs", fail_parent_follow)
            await _finish(scores, job)
        await _score_kept(scores, parent_trial.trial_id)
        [ask] = await scores.scalars(sa.select(CampaignFollowAsk))
        assert (ask.job_ids, ask.family_orgs, ask.family_names, ask.campaign_ids) == (
            [job.job_id],
            [],
            [],
            [],
        )
        assert await scores.get(CampaignTask, scene.key) is None

    requested = []
    lock = campaign_follow_asks.lock_families

    async def record_family_request(session, families):
        """Record the actual replay fence and take every lock it requested."""
        requested.append(set(families))
        await lock(session, families)

    async with sessions() as replay, sessions() as observer:
        await _score_kept(observer, parent_trial.trial_id)
        await _score_kept(observer, scene.original.trial_id)
        assert await observer.get(CampaignTask, scene.key) is None
        with monkeypatch.context() as watched:
            watched.setattr(
                campaign_follow_asks, "lock_families", record_family_request
            )
            await finish_ask(replay, ask.ask_id)
            await replay.commit()
        tile = await observer.get_one(CampaignTask, scene.key, populate_existing=True)
        assert (tile.state, tile.trial_id) == ("finished", scene.original.trial_id)
    assert requested == [
        {(scene.parent.org, scene.parent.name), (scene.fork.org, scene.fork.name)}
    ], "unfenced returned fork"


async def test_parent_score_commit_serializes_returned_fork_wrong_judge_regrade(
    client,
    api_app,
    isolated_engine,
    fake_catalogs,
    monkeypatch,
    tmp_path,
    record_property,
) -> None:
    """A real inline follow either fences the grade or refuses a stale finished tile."""
    sessions = await _committed_sessions(api_app, isolated_engine, monkeypatch)
    scene = await _starting_gap(
        client, api_app, sessions, fake_catalogs, monkeypatch, tmp_path
    )
    prepared, release = asyncio.Event(), asyncio.Event()
    prepare = campaigns.prepare_library_follow_tiles
    async with sessions() as scores, sessions() as grader, sessions() as observer:

        async def pause_after_preparation(session, pairs):
            """Pause only the parent writer after its real fitting-score preparation."""
            rows = await prepare(session, pairs)
            if session is scores and scene.key in rows:
                prepared.set()
                await release.wait()
            return rows

        monkeypatch.setattr(
            campaigns, "prepare_library_follow_tiles", pause_after_preparation
        )
        writer_pid = await scores.scalar(sa.select(sa.func.pg_backend_pid()))
        grader_pid = await grader.scalar(sa.select(sa.func.pg_backend_pid()))
        parent_job = await scores.get_one(JobSubmission, scene.independent.job_id)
        parent_trial = await _wrong_trial(scores, parent_job)
        replacement = await grader.get_one(JobSubmission, scene.replacement_id)
        graded = await _wrong_trial(grader, replacement)
        writing = asyncio.create_task(_finish(scores, parent_job))
        grading = None
        serialized = False
        try:
            await asyncio.wait_for(prepared.wait(), 20)
            grading = asyncio.create_task(_finish(grader, replacement))
            try:
                await _wait_locked(observer, grader_pid, grading)
            except AssertionError:
                if not grading.done():
                    raise
                await grading
                await _score_kept(observer, graded.trial_id)
                assert not (
                    await observer.get_one(TrialOutcome, scene.original.trial_id)
                ).authoritative
                assert await observer.get(CampaignTask, scene.key) is None
                assert await observer.get(TrialOutcome, parent_trial.trial_id) is None
            else:
                blocker = await observer.scalar(
                    sa.text(
                        "SELECT CASE WHEN objid::bigint = "
                        "(hashtext(:owner)::bigint & 4294967295) "
                        "THEN :owner ELSE :fork END FROM pg_locks "
                        "WHERE pid = :grader AND NOT granted "
                        "AND locktype = 'advisory' AND objid::bigint IN ("
                        "hashtext(:owner)::bigint & 4294967295, "
                        "hashtext(:fork)::bigint & 4294967295) "
                        "AND :writer = ANY(pg_blocking_pids(:grader))"
                    ).bindparams(
                        writer=writer_pid,
                        grader=grader_pid,
                        owner=f"analyze-judge:{scene.dataset}",
                        fork=f"score:{scene.fork.org}/{scene.fork.name}",
                    )
                )
                serialized = blocker is not None
                assert serialized, (
                    "grade waited on neither the shared owner nor the fork family"
                )
                record_property("returned_fork_regrade_blocker", blocker)
                print(f"returned-fork regrade blocker: {blocker}")
            release.set()
            await asyncio.wait_for(asyncio.gather(writing, grading), 30)
        finally:
            release.set()
            active = [task for task in (writing, grading) if task is not None]
            for task in active:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*active, return_exceptions=True)

    async with sessions() as check:
        await _score_kept(check, parent_trial.trial_id)
        await _score_kept(check, graded.trial_id)
        assert not (
            await check.get_one(TrialOutcome, scene.original.trial_id)
        ).authoritative
        tile = await check.get(CampaignTask, scene.key)
        campaign = await _fresh_campaign(check, scene.started)
        assert tile is None or (tile.state, tile.trial_id) == ("open", None), (
            "a stale returned-fork score persisted as finished"
        )
        assert (campaign.finished_count, campaign.score_so_far) == (0, None)
        if serialized:
            assert (campaign.status, campaign.fired_at is not None) in {
                ("open", True),
                ("filling", False),
            }
        else:
            assert (campaign.status, campaign.fired_at) == ("filling", None), (
                "stale returned-fork score fired the campaign"
            )
        assert not (await check.scalars(sa.select(CampaignFollowAsk))).all()
