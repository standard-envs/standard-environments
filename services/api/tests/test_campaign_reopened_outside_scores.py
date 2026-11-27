"""A campaign follows a counted outside score when its own attempt gives a tile back."""

from uuid import UUID

import pytest
import sqlalchemy as sa
from run_groups_api_support import USER
from test_campaign_carried_follow import _members
from test_campaign_cells import _cells, _finish, _grading, _land
from test_campaign_outside_score_events import _score_kept
from test_campaign_outside_scores import _outside
from test_campaign_returned_scores import _committed_sessions
from test_campaigns_api import _range
from test_campaigns_convert_api import _plan_run, _standard_round
from test_campaigns_custom_api import _community, _push_fix, _start
from test_private_round_completion_api import _standard_url
from test_round_completion_api import OTHER, _own_api_key, _score

from ge_api.db.tables import (
    CustomBenchmark,
    JobSubmission,
    RunGroupAttemptCurrentExecution,
    RunGroupAttemptExecution,
    Trial,
)
from ge_api.testing import as_user
from ge_core.ports.runner import RunStatus


@pytest.mark.parametrize(
    "push_fix", [False, True], ids=["same-version", "pushed-version"]
)
async def test_a_cancelled_campaign_attempt_adopts_an_already_counted_outside_score(
    push_fix, client, api_app, isolated_engine, fake_catalogs, monkeypatch, tmp_path
) -> None:
    """The terminal commit carries the score at the tile's reopened task version."""
    sessions = await _committed_sessions(api_app, isolated_engine, monkeypatch)
    async with sessions() as seed:
        benchmark, run, tasks = await _community(client, seed, fake_catalogs, count=3)
        started = await _start(client, benchmark, run, last=0)
        original_task = tasks[0]
        scored_task = (
            await _push_fix(client, seed, tmp_path, original_task)
            if push_fix
            else original_task
        )
        [outside] = await _outside(
            client, seed, {"custom_benchmark_id": benchmark}, run, [scored_task]
        )
        outside_job_id = str(outside.job_id)
        trial = await _land(seed, outside, reward=0.75)
        await _score_kept(seed, trial.trial_id)
        outside_trial_id = str(trial.trial_id)

    viewer = as_user(USER)
    campaign_url = f"/campaigns/{started['campaign_id']}"
    before = await client.get(f"{campaign_url}/tasks", headers=viewer)
    assert before.status_code == 200, before.text
    held = before.json()["items"][0]
    assert (held["ordinal"], held["task_id"], held["state"], held["trial_id"]) == (
        0,
        str(original_task),
        "claimed",
        None,
    )

    cancel = await client.post(
        f"/run-groups/{started['group_id']}/cancel", headers=viewer
    )
    assert cancel.status_code == 202, cancel.text
    async with sessions() as worker:
        job = await worker.get_one(JobSubmission, UUID(held["job_id"]))
        assert job.cancel_requested_at is not None
        await _finish(worker, job, RunStatus.CANCELLED)

    after = await client.get(f"{campaign_url}/tasks", headers=viewer)
    assert after.status_code == 200, after.text
    tiles = after.json()["items"]
    reopened = tiles[0]
    assert (reopened["ordinal"], reopened["task_id"]) == (0, str(scored_task))
    if push_fix:
        assert str(original_task) not in {tile["task_id"] for tile in tiles}
    assert (
        reopened["state"],
        reopened["trial_id"],
        reopened["job_id"],
        reopened["reward"],
    ) == ("finished", outside_trial_id, outside_job_id, 0.75), (
        "the terminal commit did not adopt the outside score"
    )
    campaign = await client.get(campaign_url, headers=viewer)
    assert campaign.status_code == 200, campaign.text
    assert campaign.json()["finished_count"] == 1


async def test_a_moved_carried_tile_still_refuses_its_wrong_round_regrade(
    client, session, users, fake_catalogs, tmp_path
) -> None:
    """Reopening onto a pushed fix keeps the refusal of the replaced tile's regrade."""
    benchmark_id, run, tasks = await _community(client, session, fake_catalogs, count=2)
    old_task = tasks[0]
    version = "0.155.0"
    jobs = await _outside(
        client,
        session,
        {"custom_benchmark_id": benchmark_id},
        {**run, "harness_versions": {"codex": version}},
        tasks,
    )
    job = jobs[0]
    await _score(session, job, harness_version=version)
    await _own_api_key(client, session, OTHER)
    benchmark = await session.get_one(CustomBenchmark, UUID(benchmark_id))
    url, params = _standard_url(benchmark)
    converted = await client.post(
        "/campaigns",
        json=_range(
            await _plan_run(client, url, params),
            0,
            1,
            "convert",
            custom_benchmark_id=benchmark_id,
            round=_standard_round(params),
        ),
        headers=as_user(OTHER),
    )
    assert converted.status_code == 202, converted.text
    campaign_id = converted.json()["campaign_id"]
    before, _ = await _cells(session, campaign_id)
    assert (before.task_id, before.state, before.job_id, before.group_id) == (
        old_task,
        "finished",
        job.job_id,
        None,
    )
    original = await session.get_one(Trial, before.trial_id)
    original_id = original.trial_id
    fixed_task = await _push_fix(client, session, tmp_path, old_task)
    _, members = await _members(session, campaign_id)
    assert (fixed_task in members, old_task in members) == (True, False)
    pinned, _ = await _cells(session, campaign_id)
    assert (pinned.task_id, pinned.trial_id) == (old_task, original_id)

    replacement = await _grading(session, job, original)
    rejected = await _land(
        session,
        replacement,
        reward=0.75,
        version=version,
        digest="sha256:" + "6" * 64,
    )
    await _score_kept(session, rejected.trial_id)

    tiles = await _cells(session, campaign_id)
    reopened = tiles[0]
    assert (reopened.ordinal, reopened.task_id) == (0, fixed_task)
    assert old_task not in {tile.task_id for tile in tiles}
    assert (
        reopened.state,
        reopened.trial_id,
        reopened.job_id,
        reopened.reward,
    ) == ("open", None, None, None), "the moved tile adopted the refused regrade"


async def _slot_regrade(
    session, job: JobSubmission, trial: Trial, task_id: UUID
) -> JobSubmission:
    """The group Regrade of *trial* on *task_id* as the press records it: a grading
    job on that version, made the slot's current execution under the slot's task."""
    regrade = await _grading(session, job, trial)
    regrade.task_id = task_id
    slot, attempt, group_id, slot_task = (
        await session.execute(
            sa.select(
                RunGroupAttemptExecution.slot_id,
                RunGroupAttemptExecution.attempt_number,
                RunGroupAttemptExecution.group_id,
                RunGroupAttemptExecution.task_id,
            ).where(RunGroupAttemptExecution.job_id == job.job_id)
        )
    ).one()
    session.add(
        RunGroupAttemptExecution(
            slot_id=slot,
            group_id=group_id,
            task_id=slot_task,
            attempt_number=attempt + 1,
            job_id=regrade.job_id,
            predecessor_attempt_number=attempt,
            predecessor_job_id=job.job_id,
        )
    )
    await session.flush()
    await session.execute(
        sa.update(RunGroupAttemptCurrentExecution)
        .where(RunGroupAttemptCurrentExecution.slot_id == slot)
        .values(attempt_number=attempt + 1, job_id=regrade.job_id)
    )
    await session.commit()
    return regrade


async def test_a_slot_regrade_on_a_moved_tiles_fix_fills_it_at_its_score(
    client, session, users, fake_catalogs, tmp_path
) -> None:
    """A returned tile moved onto a pushed fix takes the joiner's Regrade of its kept
    output on that fix in the regrade's own score commit, before anyone claims it."""
    benchmark_id, run, tasks = await _community(client, session, fake_catalogs, count=2)
    started = await _start(client, benchmark_id, run, last=0)
    held, _ = await _cells(session, started["campaign_id"])
    job = await session.get_one(JobSubmission, held.job_id)
    failed = await _land(
        session,
        job,
        RunStatus.FAILED,
        reward=None,
        exception="GraderTransportError",
    )
    returned, _ = await _cells(session, started["campaign_id"])
    assert (returned.task_id, returned.state) == (tasks[0], "open")
    fixed = await _push_fix(client, session, tmp_path, tasks[0])
    moved, _ = await _cells(session, started["campaign_id"])
    assert (moved.task_id, moved.state) == (fixed, "open")

    regrade = await _slot_regrade(session, job, failed, fixed)
    graded = await _land(session, regrade, reward=0.75)
    await _score_kept(session, graded.trial_id)

    filled, _ = await _cells(session, started["campaign_id"])
    assert (filled.task_id, filled.state, filled.trial_id, filled.reward) == (
        fixed,
        "finished",
        graded.trial_id,
        0.75,
    ), "the regrade's score commit left the moved tile open"
