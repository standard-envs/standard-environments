"""A campaign's open task finishes on a counted score its setup ran outside it, and a
campaign keeps one judge."""

from __future__ import annotations

from uuid import UUID

import pytest
import sqlalchemy as sa
from run_groups_api_support import USER, _children, _listed_codex
from test_campaign_cells import (
    OTHER_JUDGE,
    _finish,
    _fresh_campaign,
    _grading,
    _land,
    _trial,
)
from test_campaigns_api import OWN_JUDGE, _bench, _cells, _other_run, _range
from test_campaigns_api import _start as _start_library
from test_campaigns_convert_api import LIBRARY_ROUND, _plan_run
from test_campaigns_custom_api import (
    _community,
    _fail_and_return,
    _publish,
    _push_fix,
    _start,
)
from test_dataset_reads_api import CURATOR
from test_fork_run_returns import _fork
from test_round_completion_api import (
    OTHER,
    _completion_url,
    _own_api_key,
    _round_source,
)

from ge_api.db.tables import (
    Campaign,
    CampaignTask,
    CanonicalDatasetTask,
    CustomBenchmark,
    CustomBenchmarkTask,
    JobSubmission,
    RunGroup,
    RunGroupAttemptExecution,
    SkillOverlay,
    Task,
    Trial,
    TrialOutcome,
)
from ge_api.services.campaign_reconcile import reconcile_campaigns
from ge_api.testing import as_user
from ge_core.ports.runner import RunStatus

#: A judge record as a trial keeps one, other than the fixtures' task default.
OPUS_JUDGE = {"backend": "claude-code", "model": "claude-opus-5-5", "effort": "medium"}


async def _outside(
    client, session, source: dict, run: dict, task_ids, *, key: str = "outside"
) -> list[JobSubmission]:
    """A run group over `task_ids` launched on the benchmark outside any campaign, as
    Complete this round or a plain launch makes one; its jobs in that order."""
    created = await client.post(
        "/run-groups",
        json={
            **source,
            "selection": {
                "mode": "subset",
                "task_ids": [str(task_id) for task_id in task_ids],
            },
            "idempotency_key": key,
            "run": run,
        },
        headers=as_user(USER),
    )
    assert created.status_code == 202, created.text
    jobs = {job.task_id: job for job in await _children(session, created)}
    return [jobs[task_id] for task_id in task_ids]


async def _recorded(session, trial: Trial, **changes: object) -> None:
    """Rewrite what `trial` recorded about its setup, as another setup's run would."""
    trial.evaluation_config = {**trial.evaluation_config, **changes}
    await session.commit()


async def test_the_sweep_finishes_a_task_scored_outside_the_campaign(
    client, session, users, fake_catalogs
) -> None:
    """A run group on the benchmark scores an open task on the campaign's setup and
    judge: the tile finishes on that trial, credited to whoever ran it."""
    benchmark_id, run, tasks = await _community(client, session, fake_catalogs)
    started = await _start(client, benchmark_id, run)
    [job] = await _outside(
        client, session, {"custom_benchmark_id": benchmark_id}, run, [tasks[2]]
    )
    scored = (await _land(session, job, reward=0.5)).trial_id

    await reconcile_campaigns(session)

    tile = (await _cells(session, started["campaign_id"]))[2]
    assert (tile.state, tile.trial_id, tile.reward) == ("finished", scored, 0.5)
    assert (tile.contributor_user_id, tile.group_id, tile.claimed_at) == (
        USER,
        None,
        None,
    )
    assert (await _fresh_campaign(session, started)).finished_count == 1


async def test_a_two_attempt_campaign_leaves_a_task_scored_outside_open(
    client, session, users, fake_catalogs
) -> None:
    """One independent score cannot finish a tile that owes two attempts."""
    benchmark, run, tasks = await _community(client, session, fake_catalogs)
    started = await _start(client, benchmark, {**run, "n_attempts": 2})
    [job] = await _outside(
        client, session, {"custom_benchmark_id": benchmark}, run, [tasks[2]]
    )
    score = await _land(session, job, reward=0.5)

    outcome = await session.get_one(TrialOutcome, score.trial_id)
    assert (outcome.authoritative, outcome.eligible, outcome.score_reward) == (
        True,
        True,
        0.5,
    )
    campaign = await _fresh_campaign(session, started)
    assert campaign.setup["n_attempts"] == 2
    campaign_id = UUID(started["campaign_id"])
    group_id = UUID(started["group_id"])
    for task_id in tasks[:2]:
        claimed = await session.get_one(
            CampaignTask, (campaign_id, task_id), populate_existing=True
        )
        assert (claimed.state, claimed.group_id) == ("claimed", group_id)
    tile = await session.get_one(
        CampaignTask, (campaign_id, tasks[2]), populate_existing=True
    )
    assert (tile.state, tile.trial_id) == ("open", None)
    assert campaign.finished_count == 0


async def test_a_filling_campaign_completes_when_its_last_task_is_scored_outside(
    client, session, users, fake_catalogs
) -> None:
    """Every task given back and then scored outside leaves nothing to pledge, so the
    campaign completes without ever firing."""
    benchmark_id, run, tasks = await _community(client, session, fake_catalogs, count=3)
    started = await _start(client, benchmark_id, run)
    await _fail_and_return(session, UUID(started["group_id"]))
    assert (await _fresh_campaign(session, started)).status == "filling"
    source = {"custom_benchmark_id": benchmark_id}
    for job in await _outside(client, session, source, run, tasks):
        await _land(session, job, reward=1.0)

    await reconcile_campaigns(session)

    campaign = await _fresh_campaign(session, started)
    assert (campaign.status, campaign.finished_count, campaign.fired_at) == (
        "complete",
        3,
        None,
    )


async def _other_benchmark(client, session, benchmark_id: str, task_id: UUID) -> str:
    """Publish a second Community benchmark containing the same task."""
    original = await session.get_one(CustomBenchmark, UUID(benchmark_id))
    task = await session.get_one(Task, task_id)
    another = CustomBenchmark(
        owner_id=original.owner_id,
        name="Outside score on another benchmark",
        domain_keys=original.domain_keys,
        capability_keys=original.capability_keys,
        taxonomy_version=original.taxonomy_version,
    )
    session.add(another)
    await session.flush()
    session.add(
        CustomBenchmarkTask(
            benchmark_id=another.benchmark_id,
            ordinal=0,
            task_id=task_id,
            task_digest=task.digest,
        )
    )
    await session.commit()
    result = str(another.benchmark_id)
    await _publish(client, result)
    return result


async def _private_overlay(session) -> str:
    """Store an owner-only overlay so the real launch freezes group privacy."""
    overlay = SkillOverlay(
        owner_id=USER,
        manifest_digest="sha256:" + "d" * 64,
        folders=["benchmark-skill"],
        file_count=1,
        unpacked_bytes=80,
        label="Private benchmark skill",
        owner_only=True,
    )
    session.add(overlay)
    await session.commit()
    return str(overlay.overlay_id)


async def test_a_returned_task_scored_outside_drops_its_failure_reason(
    client, session, users, fake_catalogs
) -> None:
    """A task given back after a failed run shows why; an outside score that finishes
    it clears the reason, which a finished tile keeps for the not-counted mark only."""
    benchmark_id, run, tasks = await _community(client, session, fake_catalogs, count=3)
    started = await _start(client, benchmark_id, run)
    await _fail_and_return(session, UUID(started["group_id"]))
    given_back = await _cells(session, started["campaign_id"])
    assert [tile.last_failure is not None for tile in given_back] == [True, True, False]
    source = {"custom_benchmark_id": benchmark_id}
    for job in await _outside(client, session, source, run, tasks):
        await _land(session, job, reward=1.0)

    await reconcile_campaigns(session)

    tiles = await _cells(session, started["campaign_id"])
    assert [(tile.state, tile.last_failure) for tile in tiles] == [
        ("finished", None)
    ] * 3


@pytest.mark.parametrize(
    "mismatch",
    [
        "_another_judge",
        "_another_judge_level",
        "_another_model",
        "_another_reasoning",
        "_another_release",
        "_private_run",
        "_another_benchmark",
        "_unindexed_bytes",
    ],
)
async def test_a_score_of_another_setup_or_place_leaves_the_task_open(
    client, session, users, fake_catalogs, mismatch
) -> None:
    """Only a shared score on the campaign's own setup fills the open tile."""
    benchmark_id, run, tasks = await _community(client, session, fake_catalogs)
    own_judge = {
        "backend": "claude-code",
        "model": OWN_JUDGE["REWARDKIT_MODEL"],
        "effort": "medium",
    }
    if mismatch == "_another_judge_level":
        run = {**run, "env": OWN_JUDGE}
    started = await _start(client, benchmark_id, run)
    source = {"custom_benchmark_id": benchmark_id}
    [fitting] = await _outside(client, session, source, run, [tasks[3]], key="fits")
    good = await _trial(session, fitting, reward=0.5)
    if mismatch == "_another_judge_level":
        good.evaluation_config = {**good.evaluation_config, "judge": own_judge}
    await _finish(session, fitting)

    different = dict(run)
    config: dict[str, object] = {}
    if mismatch == "_another_judge":
        different["env"] = OTHER_JUDGE["env"]
        config["judge"] = OPUS_JUDGE
    elif mismatch == "_another_judge_level":
        different["env"] = {**OWN_JUDGE, "CLAUDE_CODE_MODEL_EFFORT": "high"}
        config["judge"] = {**own_judge, "effort": "high"}
    elif mismatch == "_another_model":
        await _listed_codex(
            session,
            run["credential_id"],
            slugs=[("gpt-5.4-mini", ["high"]), ("gpt-5.5", ["high"])],
        )
        await session.commit()
        different["models"] = ["openai/gpt-5.5"]
        config["model_name"] = "gpt-5.5"
    elif mismatch == "_another_reasoning":
        different["agent_options"] = {"reasoning_effort": "low"}
        config.update(reasoning_effort="low", agent_options=different["agent_options"])
    elif mismatch == "_another_release":
        different["harness_versions"] = {"codex": "0.155.0"}
        config["harness_version"] = "0.155.0"
    elif mismatch == "_private_run":
        different["skill_overlay_id"] = await _private_overlay(session)
    elif mismatch == "_another_benchmark":
        source = {
            "custom_benchmark_id": await _other_benchmark(
                client, session, benchmark_id, tasks[2]
            )
        }
    [job] = await _outside(client, session, source, different, [tasks[2]])
    trial = await _trial(session, job, reward=0.5)
    if mismatch == "_private_run":
        overlay = job.harbor_job_config["skill_overlay"]
        config["agent_options"] = {
            **trial.evaluation_config["agent_options"],
            "skill_overlay": overlay["manifest_digest"],
        }
        trial.owner_only = True
    trial.evaluation_config = {**trial.evaluation_config, **config}
    if mismatch == "_unindexed_bytes":
        trial.task_digest = "sha256:" + "0" * 64
    await _finish(session, job)
    outcome = await session.get_one(TrialOutcome, trial.trial_id)
    assert outcome.authoritative and outcome.score_reward == 0.5
    if mismatch == "_private_run":
        group = (
            await session.scalars(
                sa.select(RunGroup)
                .join(
                    RunGroupAttemptExecution,
                    RunGroupAttemptExecution.group_id == RunGroup.group_id,
                )
                .where(RunGroupAttemptExecution.job_id == job.job_id)
            )
        ).one()
        assert group.owner_only

    tiles = await _cells(session, started["campaign_id"])
    assert (tiles[2].state, tiles[2].trial_id) == ("open", None)
    assert tiles[3].state == "finished"


@pytest.mark.parametrize(
    ("stored", "continued"),
    [(True, False), (None, True), (False, True)],
    ids=["retired-on", "none", "retired-off"],
)
async def test_a_score_run_with_other_continuation_finishes_the_task(
    client, session, users, fake_catalogs, stored, continued
) -> None:
    """Continuation is each task's own setting, so a score fits whether or not its
    task continued, and a campaign stored with the retired lock ignores that lock."""
    benchmark_id, run, tasks = await _community(client, session, fake_catalogs)
    started = await _start(client, benchmark_id, run)
    campaign = await _fresh_campaign(session, started)
    assert "continue_until_budget" not in campaign.setup
    if stored is not None:
        # No start can name it now; rows written before 2026-11-12 still carry it.
        campaign.setup = {**campaign.setup, "continue_until_budget": stored}
        await session.flush()
    source = {"custom_benchmark_id": benchmark_id}
    [job] = await _outside(client, session, source, run, [tasks[2]])
    trial = await _land(session, job, reward=0.5)
    scored, options = trial.trial_id, trial.evaluation_config["agent_options"]
    assert "continue_until_budget" not in options
    if continued:
        # The landing fixture records no continuation, so write it as a trial does.
        await _recorded(
            session, trial, agent_options={**options, "continue_until_budget": True}
        )

    await reconcile_campaigns(session)

    tile = (await _cells(session, started["campaign_id"]))[2]
    assert (tile.state, tile.trial_id) == ("finished", scored)


async def test_a_run_that_ended_with_no_score_leaves_the_task_open(
    client, session, users, fake_catalogs
) -> None:
    """A run that broke did not score, so its task still runs in the campaign."""
    benchmark_id, run, tasks = await _community(client, session, fake_catalogs)
    started = await _start(client, benchmark_id, run)
    source = {"custom_benchmark_id": benchmark_id}
    broke, scored = await _outside(client, session, source, run, tasks[2:4])
    await _land(session, broke, reward=None, exception="RuntimeError")
    await _land(session, scored, reward=0.5)

    await reconcile_campaigns(session)

    tiles = await _cells(session, started["campaign_id"])
    assert [tile.state for tile in tiles[2:4]] == ["open", "finished"]


async def test_a_score_on_the_version_a_fix_replaced_finishes_the_task(
    client, session, users, fake_catalogs, tmp_path
) -> None:
    """A task that already ran counts though a fix replaced its version, as the
    leaderboard counts it; where the fix ran too, its score is the one kept."""
    benchmark_id, run, tasks = await _community(client, session, fake_catalogs)
    started = await _start(client, benchmark_id, run)
    source = {"custom_benchmark_id": benchmark_id}
    before, replaced = await _outside(client, session, source, run, tasks[2:4])
    fixes = [await _push_fix(client, session, tmp_path, task) for task in tasks[2:4]]
    earlier = (await _land(session, before, reward=0.25)).trial_id
    [rerun] = await _outside(client, session, source, run, fixes[1:], key="rerun")
    # Both versions of the second task score in one commit after the fix is pinned.
    await _trial(session, replaced, reward=0.0)
    replaced.status = replaced.terminal_status = RunStatus.SUCCEEDED
    fixed = (await _land(session, rerun, reward=1.0)).trial_id

    await reconcile_campaigns(session)

    tiles = await _cells(session, started["campaign_id"])
    assert (tiles[2].task_id, tiles[2].state, tiles[2].trial_id) == (
        fixes[0],
        "finished",
        earlier,
    )
    assert (tiles[3].task_id, tiles[3].trial_id, tiles[3].reward) == (
        fixes[1],
        fixed,
        1.0,
    )


async def test_a_finished_tile_keeps_its_score_when_a_fix_replaces_its_version(
    client, session, users, fake_catalogs, tmp_path
) -> None:
    """The leaderboard still counts a run of the version a fix replaced, so the sweep
    leaves the tile finished on it."""
    benchmark_id, run, tasks = await _community(client, session, fake_catalogs)
    started = await _start(client, benchmark_id, run)
    [job] = await _outside(
        client, session, {"custom_benchmark_id": benchmark_id}, run, [tasks[2]]
    )
    scored = (await _land(session, job, reward=0.5)).trial_id
    await reconcile_campaigns(session)

    fixed = await _push_fix(client, session, tmp_path, tasks[2])
    assert fixed != tasks[2]
    await reconcile_campaigns(session)

    tile = (await _cells(session, started["campaign_id"]))[2]
    assert (tile.task_id, tile.state, tile.trial_id) == (tasks[2], "finished", scored)


async def test_a_library_task_nobody_holds_finishes_on_a_public_score(
    client, session, users, fake_catalogs
) -> None:
    """A dataset campaign keeps no row for an unclaimed task; a public score of its
    setup writes that row finished."""
    dataset_id, run = await _bench(client, session, fake_catalogs)
    started = await _start_library(client, dataset_id, run)
    task_id = await session.scalar(
        sa.select(CanonicalDatasetTask.task_id).where(
            CanonicalDatasetTask.dataset_id == UUID(dataset_id),
            CanonicalDatasetTask.ordinal == 2,
        )
    )
    [job] = await _outside(client, session, {"dataset_id": dataset_id}, run, [task_id])
    scored = (await _land(session, job, reward=0.5)).trial_id

    await reconcile_campaigns(session)

    [tile] = [
        cell
        for cell in await _cells(session, started["campaign_id"])
        if cell.task_id == task_id
    ]
    assert (tile.state, tile.ordinal, tile.trial_id) == ("finished", 2, scored)


async def test_a_library_task_finishes_on_a_returned_forks_score(
    client, session, users, fake_catalogs
) -> None:
    """The Library leaderboard counts a returned fork's run on its parent task, so the
    campaign finishes that task on it; until an admin returns the fork it stays open."""
    dataset_id, run = await _bench(client, session, fake_catalogs)
    started = await _start_library(client, dataset_id, run)
    parent = await session.scalar(
        sa.select(Task)
        .join(CanonicalDatasetTask, CanonicalDatasetTask.task_id == Task.task_id)
        .where(
            CanonicalDatasetTask.dataset_id == UUID(dataset_id),
            CanonicalDatasetTask.ordinal == 2,
        )
    )
    parent_id = parent.task_id
    fork = await _fork(session, parent)
    fork_id = fork.task_id
    own_key = await _own_api_key(client, session, CURATOR)
    await session.commit()
    launched = await client.post(
        "/jobs",
        json={**run, "task_id": str(fork_id), "credential_id": own_key},
        headers=as_user(CURATOR),
    )
    assert launched.status_code == 202, launched.text
    job = await session.get_one(JobSubmission, UUID(launched.json()["job_id"]))
    scored = (await _land(session, job, reward=0.5)).trial_id

    await reconcile_campaigns(session)
    cells = await _cells(session, started["campaign_id"])
    assert parent_id not in {cell.task_id for cell in cells}

    returned = await client.post(
        f"/forks/{fork_id}/return-runs", headers=as_user(CURATOR)
    )
    assert returned.status_code == 200, returned.text
    await reconcile_campaigns(session)

    [tile] = [
        cell
        for cell in await _cells(session, started["campaign_id"])
        if cell.task_id == parent_id
    ]
    assert (tile.state, tile.ordinal, tile.trial_id) == ("finished", 2, scored)


async def test_a_join_does_not_claim_a_task_scored_outside(
    client, session, users, fake_catalogs
) -> None:
    """A score that landed since the last sweep is read before the claim, so the
    joiner's range takes only the task nobody ran."""
    benchmark_id, run, tasks = await _community(client, session, fake_catalogs)
    started = await _start(client, benchmark_id, run)
    [job] = await _outside(
        client, session, {"custom_benchmark_id": benchmark_id}, run, [tasks[2]]
    )
    await _land(session, job, reward=0.5)

    joined = await client.post(
        f"/campaigns/{started['campaign_id']}/joins",
        json=_range(await _other_run(client, session, run), 2, 3, "join"),
        headers=as_user(OTHER),
    )

    assert joined.status_code == 202, joined.text
    assert joined.json()["claimed"] == 1
    tiles = await _cells(session, started["campaign_id"])
    assert [tile.state for tile in tiles[2:4]] == ["finished", "claimed"]


async def test_a_start_begins_with_the_tasks_its_setup_already_scored(
    client, session, users, fake_catalogs
) -> None:
    """A task this setup scored before the campaign existed starts finished, and the
    starter's range claims only the rest."""
    benchmark_id, run, tasks = await _community(client, session, fake_catalogs)
    [job] = await _outside(
        client, session, {"custom_benchmark_id": benchmark_id}, run, [tasks[0]]
    )
    scored = (await _land(session, job, reward=0.5)).trial_id

    started = await _start(client, benchmark_id, run)

    assert started["claimed"] == 2
    tiles = await _cells(session, started["campaign_id"])
    assert (tiles[0].state, tiles[0].trial_id) == ("finished", scored)
    assert [tile.state for tile in tiles[1:4]] == ["claimed", "claimed", "open"]


async def test_a_start_whose_range_is_already_scored_pledges_the_next_open_tasks(
    client, session, users, fake_catalogs
) -> None:
    """A start asks for a number of tasks; when its own range is already scored it
    pledges that many of the next open ones, so the form's first range still starts."""
    benchmark_id, run, tasks = await _community(client, session, fake_catalogs)
    source = {"custom_benchmark_id": benchmark_id}
    for job in await _outside(client, session, source, run, tasks[:2]):
        await _land(session, job, reward=0.5)

    started = await _start(client, benchmark_id, run)

    assert started["claimed"] == 2
    tiles = await _cells(session, started["campaign_id"])
    assert [tile.state for tile in tiles[:5]] == [
        "finished",
        "finished",
        "claimed",
        "claimed",
        "open",
    ]


async def test_a_start_on_a_setup_that_scored_every_task_is_refused(
    client, session, users, fake_catalogs
) -> None:
    """Nothing is left to run, so no campaign is made."""
    benchmark_id, run, tasks = await _community(client, session, fake_catalogs, count=2)
    source = {"custom_benchmark_id": benchmark_id}
    for job in await _outside(client, session, source, run, tasks):
        await _land(session, job, reward=1.0)

    refused = await client.post(
        "/campaigns",
        json=_range(run, 0, 1, "start", custom_benchmark_id=benchmark_id),
        headers=as_user(USER),
    )

    assert refused.status_code == 409, refused.text
    assert "no open task" in refused.json()["detail"]
    assert await session.scalar(sa.select(sa.func.count(Campaign.campaign_id))) == 0


async def test_a_join_on_another_judge_or_level_is_refused(
    client, session, users, fake_catalogs
) -> None:
    """The judge and its reasoning level are the campaign's, locked like its model."""
    dataset_id, run = await _bench(client, session, fake_catalogs)
    started = await _start_library(client, dataset_id, {**run, "env": OWN_JUDGE})
    other = await _other_run(client, session, run)
    url = f"/campaigns/{started['campaign_id']}/joins"

    for key, env in (
        ("model", OTHER_JUDGE["env"]),
        ("level", {**OWN_JUDGE, "CLAUDE_CODE_MODEL_EFFORT": "high"}),
    ):
        refused = await client.post(
            url,
            json=_range({**other, "env": env}, 2, 3, key),
            headers=as_user(OTHER),
        )
        assert refused.status_code == 409, refused.text
        assert "judge differ" in refused.json()["detail"]

    kept = await client.post(
        url,
        json=_range({**other, "env": OWN_JUDGE}, 2, 3, "kept"),
        headers=as_user(OTHER),
    )
    assert kept.status_code == 202, kept.text


async def test_a_convert_carries_only_tasks_its_judge_graded(
    client, session, users, fake_catalogs
) -> None:
    """A round's task graded by another judge than the campaign locks stays open, and
    the converter's range claims it with the missing one."""
    dataset_id, _, _ = await _round_source(client, session, fake_catalogs)
    await _own_api_key(client, session, OTHER)
    run = await _plan_run(client, _completion_url(dataset_id))

    converted = await client.post(
        "/campaigns",
        json=_range(
            {**run, "env": OWN_JUDGE},
            0,
            1,
            "convert",
            dataset_id=str(dataset_id),
            round=LIBRARY_ROUND,
        ),
        headers=as_user(OTHER),
    )

    assert converted.status_code == 202, converted.text
    assert converted.json()["claimed"] == 2
    tiles = await _cells(session, converted.json()["campaign_id"])
    assert {tile.state for tile in tiles} == {"claimed"}


async def test_a_carried_tile_reopens_when_another_judge_regrades_its_trial(
    client, session, users, fake_catalogs
) -> None:
    """A grade by a judge the campaign did not lock cannot hold its tile."""
    benchmark_id, run, tasks = await _community(client, session, fake_catalogs)
    started = await _start(client, benchmark_id, run)
    [job] = await _outside(
        client, session, {"custom_benchmark_id": benchmark_id}, run, [tasks[2]]
    )
    scored_id = (await _land(session, job, reward=0.5)).trial_id
    await reconcile_campaigns(session)
    assert (await _cells(session, started["campaign_id"]))[2].state == "finished"
    await session.refresh(job)
    scored = await session.get(Trial, scored_id)

    regrade = await _grading(session, job, scored, judge=OTHER_JUDGE["env"])
    regraded = await _trial(session, regrade, reward=0.75)
    regraded.evaluation_config = {**regraded.evaluation_config, "judge": OPUS_JUDGE}
    await _finish(session, regrade)

    tile = (await _cells(session, started["campaign_id"]))[2]
    assert (tile.state, tile.trial_id) == ("open", None)
