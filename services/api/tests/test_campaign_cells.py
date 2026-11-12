"""A campaign's cells following its real jobs through the score projection's drain."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import sqlalchemy as sa
from run_groups_api_support import USER
from test_campaigns_api import _bench, _other_run, _range, _start
from test_round_completion_api import OTHER, ROUND_DIGEST, _task_digest

from ge_api.db.tables import (
    Campaign,
    CampaignTask,
    Job,
    JobSubmission,
    RunGroupAttemptCurrentExecution,
    RunGroupAttemptExecution,
    RunGroupAttemptSlot,
    ScoreRefreshQueue,
    Trial,
    TrialOutcome,
    TrialReward,
)
from ge_api.db.tables.jobs import ADDITIONAL_GRADING, REPLACE_GRADING
from ge_api.services import campaign_cells
from ge_api.services.job_env import build_job_env
from ge_api.services.jobs import (
    CAMPAIGN_REGRADE_JUDGE_LOCKED,
    CAMPAIGN_REGRADE_LOCKED,
    campaign_regrade_refusal,
)
from ge_api.testing import as_user
from ge_core.harbor.attempt_outcome import TIMEOUT_ZERO_KEY
from ge_core.models.trial import CredentialSource, RewardStatus
from ge_core.ports.runner import RunStatus

FINISHED = datetime(2026, 9, 30, tzinfo=UTC)
HARNESS_VERSION = "0.156.1"
EVIDENCE = {"_ge_evidence_authority": "batch_attested"}
OTHER_JUDGE = {
    "env": {"REWARDKIT_JUDGE": "claude-code", "REWARDKIT_MODEL": "claude-opus-5-5"}
}
#: The check after the campaign's: these trials keep no agent result, so a regrade
#: the campaign admits stops here, and any other refusal fails the test.
PAST_THE_CAMPAIGN = "retained trial has no successful agent result"
SELF_HOSTED_JUDGE = {"REWARDKIT_JUDGE": "openai/sh-a08ef901-judge-model"}
#: A job with a registry failure the automatic scheduler may still replace.
RETRYABLE = {
    "failure_stage": "agent",
    "failure_reason": "rate_limit",
    "failure_retryable": True,
}


async def _cells(session, campaign_id) -> list[CampaignTask]:
    """Every row of a campaign in benchmark order, as committed."""
    return list(
        await session.scalars(
            sa.select(CampaignTask)
            .where(CampaignTask.campaign_id == UUID(str(campaign_id)))
            .order_by(CampaignTask.ordinal)
            .execution_options(populate_existing=True)
        )
    )


async def _campaign(client, session, fake_catalogs, *, tasks=2, attempts=1, total=6):
    """A running campaign, and its group's jobs in benchmark order; one with tasks
    left to pledge is fired as if its other tasks had since come back."""
    dataset_id, run = await _bench(client, session, fake_catalogs, count=total)
    started = await _start(
        client, dataset_id, {**run, "n_attempts": attempts}, last=tasks - 1
    )
    await session.execute(
        sa.update(Campaign)
        .where(
            Campaign.campaign_id == UUID(started["campaign_id"]),
            Campaign.status == "filling",
        )
        .values(status="open", fired_at=sa.func.now())
    )
    await session.commit()
    cells = await _cells(session, started["campaign_id"])
    jobs = [await session.get(JobSubmission, cell.job_id) for cell in cells]
    return started, jobs


def _evaluated(
    version: str = HARNESS_VERSION,
    source_build: bool = False,
    continues: bool = False,
) -> dict:
    """The stored document of one round's trials, as ingest writes it."""
    return {
        "model_provider": "openai",
        "model_name": "gpt-5.4-mini",
        "harness": "codex",
        "harness_version": version,
        "reasoning_effort": "high",
        "agent_options": {
            "reasoning_effort": "high",
            **({"continue_until_budget": True} if continues else {}),
        },
        "credential_source": CredentialSource.BYO_API_KEY.value,
        "environment": {"type": "docker", "source_build": source_build},
        "judge": {
            "backend": "task_default",
            "model": "task_default",
            "effort": "provider_default",
        },
    }


async def _trial(
    session,
    job: JobSubmission,
    *,
    reward: float | None = 1.0,
    configured: bool = True,
    exception: str | None = None,
    payload: dict | None = None,
    at: datetime = FINISHED,
    digest: str = ROUND_DIGEST,
    version: str = HARNESS_VERSION,
    source_build: bool = False,
    continues: bool = False,
) -> Trial:
    """One trial of `job` as ingest lands it; `reward` None leaves it ungraded."""
    inventory = await session.get(Job, job.job_id)
    if inventory is None:
        inventory = Job(
            job_id=job.job_id,
            n_total_trials=0,
            n_completed_trials=0,
            harbor_payload={},
        )
        session.add(inventory)
    inventory.n_total_trials += 1
    inventory.n_completed_trials += 1
    await session.flush()
    trial = Trial(
        trial_id=uuid4(),
        job_id=job.job_id,
        trial_name=f"trial-{uuid4().hex[:12]}",
        finished_at=at,
        started_at=at - timedelta(minutes=5),
        task_id=job.task_id,
        task_name="task",
        task_digest=await _task_digest(session, job.task_id),
        agent_name="codex",
        model_name="gpt-5.4-mini",
        model_provider="openai",
        evaluation_config=_evaluated(version, source_build, continues)
        if configured
        else None,
        evaluation_config_digest=digest if configured else None,
        exception_type=exception,
        submitted_by=job.submitted_by,
        credential_source=CredentialSource.BYO_API_KEY,
        harbor_payload={**EVIDENCE, **(payload or {})},
    )
    session.add(trial)
    await session.flush()
    if reward is not None:
        session.add(
            TrialReward(
                trial_id=trial.trial_id,
                dimension="reward",
                value=reward,
                status=RewardStatus.SCORED,
            )
        )
        await session.flush()
    return trial


async def _grading(
    session,
    job: JobSubmission,
    trial: Trial,
    *,
    purpose: str = REPLACE_GRADING,
    judge: dict[str, str] | None = None,
) -> JobSubmission:
    """A grader rerun of `trial`, as `retry_grading_job` records one; it stays running
    until `_land` gives it a result."""
    grading = JobSubmission(
        job_id=uuid4(),
        kind="harbor_run",
        submitted_by=job.submitted_by,
        task_id=job.task_id,
        status=RunStatus.RUNNING,
        harbor_job_config={},
        estimated_usd=None,
        environment=job.environment,
        env=build_job_env(judge),
        grading_purpose=purpose,
        retry_of_trial_id=trial.trial_id,
        source_agent_job_id=job.job_id,
    )
    session.add(grading)
    await session.flush()
    return grading


async def _plain_job(session, task_id, *, by: str = USER) -> JobSubmission:
    """A running job outside any campaign, on `task_id`."""
    job = JobSubmission(
        job_id=uuid4(),
        kind="harbor_run",
        submitted_by=by,
        task_id=task_id,
        status=RunStatus.RUNNING,
        harbor_job_config={},
        estimated_usd=None,
    )
    session.add(job)
    await session.flush()
    return job


async def _finish(session, job: JobSubmission, status=RunStatus.SUCCEEDED, **failure):
    """Commit a job's terminal status, which ingest's trials always precede."""
    job.status = status
    job.terminal_status = status
    for name, value in failure.items():
        setattr(job, name, value)
    await session.commit()


async def _land(session, job: JobSubmission, status=RunStatus.SUCCEEDED, **trial):
    """Land one trial and the job's terminal status in one commit."""
    made = await _trial(session, job, **trial)
    await _finish(session, job, status)
    return made


async def _replacement(session, job: JobSubmission, failed: Trial) -> JobSubmission:
    """A retry of `failed`'s slot, as the scheduler records one: a new job, a new
    execution and the current row moved to it, with no `run_group_jobs` row."""
    slot, attempt = (
        await session.execute(
            sa.select(
                RunGroupAttemptSlot.slot_id,
                RunGroupAttemptCurrentExecution.attempt_number,
            )
            .join(
                RunGroupAttemptCurrentExecution,
                RunGroupAttemptCurrentExecution.slot_id == RunGroupAttemptSlot.slot_id,
            )
            .where(RunGroupAttemptCurrentExecution.job_id == job.job_id)
            .limit(1)
        )
    ).one()
    origin = await session.scalar(
        sa.select(RunGroupAttemptExecution).where(
            RunGroupAttemptExecution.slot_id == slot,
            RunGroupAttemptExecution.attempt_number == attempt,
        )
    )
    origin.automatic_retry_decision = "scheduled"
    origin.automatic_retry_evaluated_at = FINISHED
    replacement = JobSubmission(
        job_id=uuid4(),
        kind="harbor_run",
        submitted_by=job.submitted_by,
        task_id=job.task_id,
        status=RunStatus.PENDING,
        harbor_job_config={},
        estimated_usd=None,
    )
    session.add(replacement)
    await session.flush()
    session.add(
        RunGroupAttemptExecution(
            slot_id=slot,
            group_id=origin.group_id,
            task_id=origin.task_id,
            attempt_number=attempt + 1,
            job_id=replacement.job_id,
            predecessor_attempt_number=attempt,
            predecessor_job_id=job.job_id,
            replaces_trial_id=failed.trial_id,
        )
    )
    await session.flush()
    await session.execute(
        sa.update(RunGroupAttemptCurrentExecution)
        .where(RunGroupAttemptCurrentExecution.slot_id == slot)
        .values(attempt_number=attempt + 1, job_id=replacement.job_id)
    )
    await session.commit()
    return replacement


async def _fresh_campaign(session, started: dict) -> Campaign:
    """The campaign row as committed."""
    return await session.scalar(
        sa.select(Campaign)
        .where(Campaign.campaign_id == UUID(started["campaign_id"]))
        .execution_options(populate_existing=True)
    )


async def test_a_scored_trial_finishes_its_task_in_that_commit(
    client, session, users, fake_catalogs
) -> None:
    """The cell carries the mean reward and the trial, and the counts move with it."""
    started, jobs = await _campaign(client, session, fake_catalogs)

    trial = await _land(session, jobs[0], reward=0.25)

    [first, second] = await _cells(session, started["campaign_id"])
    assert (first.state, first.reward) == ("finished", 0.25)
    assert first.trial_id == trial.trial_id
    assert first.finished_at == FINISHED
    assert first.last_failure is None
    assert second.state == "claimed"
    campaign = await _fresh_campaign(session, started)
    assert (campaign.finished_count, campaign.claimed_count) == (1, 1)
    assert campaign.score_so_far == 0.25
    assert campaign.config_digest == ROUND_DIGEST
    assert campaign.status == "open"


async def test_a_counted_regrade_keeps_the_campaigns_judge(
    client, session, users, fake_catalogs
) -> None:
    """The judge is the campaign's, so a counted regrade under another is refused; a
    CLI judge with no named model is refused first, as its trial carries no record."""
    _, jobs = await _campaign(client, session, fake_catalogs)
    trial = await _land(session, jobs[0], reward=0.25)
    url = f"/trials/{trial.trial_id}/retry-grading"

    moved = await client.post(url, json=OTHER_JUDGE, headers=as_user(USER))
    assert moved.status_code == 409, moved.text
    assert moved.json()["detail"] == CAMPAIGN_REGRADE_JUDGE_LOCKED
    kept = await client.post(url, json={}, headers=as_user(USER))
    assert kept.json()["detail"] == PAST_THE_CAMPAIGN, kept.text

    unnamed = {"env": {"REWARDKIT_JUDGE": "claude-code"}}
    refused = await client.post(url, json=unnamed, headers=as_user(USER))
    assert refused.status_code == 409, refused.text
    assert refused.json()["detail"] == "a campaign needs a named judge model"


async def test_a_regrade_lock_holds_after_the_cell_moves_to_the_regrade_job(
    client, session, users, fake_catalogs
) -> None:
    """A finished regrade moves the cell's job, so the lock finds its campaign from the
    agent job's run group, and a second regrade cannot leave the locked lane."""
    started, jobs = await _campaign(client, session, fake_catalogs)
    original = await _land(session, jobs[0], reward=0.25)
    regrade = await _grading(session, jobs[0], original)
    await _land(session, regrade, reward=0.75)
    [first, _] = await _cells(session, started["campaign_id"])
    assert first.job_id == regrade.job_id
    campaign = await _fresh_campaign(session, started)

    judge = campaign.setup["judge"]

    refusal = await campaign_regrade_refusal(session, jobs[0].job_id, judge, "other")

    assert refusal == CAMPAIGN_REGRADE_LOCKED
    assert (
        await campaign_regrade_refusal(
            session, jobs[0].job_id, judge, campaign.setup["lane"]
        )
        is None
    )


async def test_a_regrade_of_an_added_grade_cannot_make_its_judge_count(
    client, session, users, fake_catalogs
) -> None:
    """A regrade with no picks inherits the requested grade's judge, so one added
    beside the count under another judge cannot become the campaign's count."""
    _, jobs = await _campaign(client, session, fake_catalogs)
    original = await _land(session, jobs[0], reward=0.25)
    added = await _grading(
        session,
        jobs[0],
        original,
        purpose=ADDITIONAL_GRADING,
        judge=OTHER_JUDGE["env"],
    )
    graded = await _land(session, added, reward=0.75)

    response = await client.post(
        f"/trials/{graded.trial_id}/retry-grading", json={}, headers=as_user(USER)
    )

    assert response.status_code == 409, response.text
    assert response.json()["detail"] == CAMPAIGN_REGRADE_JUDGE_LOCKED


async def test_a_regrade_of_a_trial_its_cell_gave_back_is_not_locked(
    client, session, users, fake_catalogs
) -> None:
    """A returned task no longer rests on that trial, so regrading it cannot hold the
    campaign's result, and nothing locks it, the lane included."""
    started, jobs = await _campaign(client, session, fake_catalogs)
    await _land(session, jobs[0], reward=None, exception="RuntimeError")
    [first, _] = await _cells(session, started["campaign_id"])
    assert (first.state, first.group_id) == ("open", None)

    refusal = await campaign_regrade_refusal(
        session, jobs[0].job_id, {"REWARDKIT_JUDGE": "claude-code"}, "other"
    )

    assert refusal is None


async def test_a_counted_regrade_keeps_a_named_judge(
    client, session, users, fake_catalogs
) -> None:
    """A named judge is the whole selection, so the same CLI with no model, or a
    self-hosted judge, is refused; only the campaign's judge, or the trial's own, may
    grade it."""
    started, jobs = await _campaign(client, session, fake_catalogs)
    trial = await _land(session, jobs[0], reward=0.25)
    campaign = await _fresh_campaign(session, started)
    locked = {"REWARDKIT_JUDGE": "claude-code", "REWARDKIT_MODEL": "claude-haiku-5-5"}
    campaign.setup = {**campaign.setup, "judge": locked}
    for row in build_job_env(locked):
        row.job_id = jobs[0].job_id
        session.add(row)
    await session.commit()
    url = f"/trials/{trial.trial_id}/retry-grading"

    unnamed = await client.post(
        url, json={"env": {"REWARDKIT_JUDGE": "claude-code"}}, headers=as_user(USER)
    )
    assert unnamed.json()["detail"] == "a campaign needs a named judge model"
    hosted = await client.post(
        url, json={"env": SELF_HOSTED_JUDGE}, headers=as_user(USER)
    )
    assert hosted.status_code == 409, hosted.text
    assert hosted.json()["detail"] == "a campaign cannot use a self-hosted judge"

    for other in (OTHER_JUDGE["env"], {**locked, "CLAUDE_CODE_MODEL_EFFORT": "high"}):
        moved = await client.post(url, json={"env": other}, headers=as_user(USER))
        assert moved.json()["detail"] == CAMPAIGN_REGRADE_JUDGE_LOCKED, moved.text
    for named in (locked, None):
        kept = await client.post(url, json={"env": named}, headers=as_user(USER))
        assert kept.json()["detail"] == PAST_THE_CAMPAIGN, kept.text


async def test_a_regrade_cannot_leave_the_lane_a_campaign_locked(
    client, session, users, fake_catalogs
) -> None:
    """The lane holds until the campaign publishes, on the campaign's own judge too."""
    started, jobs = await _campaign(client, session, fake_catalogs)
    await _land(session, jobs[0], reward=0.25)
    campaign = await _fresh_campaign(session, started)
    lane = campaign.setup["lane"]

    judge = campaign.setup["judge"]
    assert await campaign_regrade_refusal(session, jobs[0].job_id, judge, "other") == (
        CAMPAIGN_REGRADE_LOCKED
    )
    assert await campaign_regrade_refusal(session, jobs[0].job_id, judge, lane) is None


async def test_a_started_job_runs_its_cell(
    client, session, users, fake_catalogs
) -> None:
    """A tile moves from claimed to running with its job, and the recount follows."""
    started, jobs = await _campaign(client, session, fake_catalogs)

    jobs[0].status = RunStatus.RUNNING
    await session.commit()

    [first, second] = await _cells(session, started["campaign_id"])
    assert (first.state, second.state) == ("running", "claimed")
    campaign = await _fresh_campaign(session, started)
    assert (campaign.running_count, campaign.claimed_count) == (1, 1)


async def test_a_graded_timeout_is_a_finished_task(
    client, session, users, fake_catalogs
) -> None:
    """AE2: the grader's zero counts, so nobody runs the task again."""
    started, jobs = await _campaign(client, session, fake_catalogs)

    await _land(session, jobs[0], reward=0.0, payload={TIMEOUT_ZERO_KEY: True})

    [first, _] = await _cells(session, started["campaign_id"])
    assert (first.state, first.reward, first.return_count) == ("finished", 0.0, 0)


async def test_a_void_trial_with_no_retry_returns_the_task(
    client, session, users, fake_catalogs
) -> None:
    """AE2: the task reopens with its failure named and nobody on it."""
    started, jobs = await _campaign(client, session, fake_catalogs)

    await _land(
        session,
        jobs[0],
        RunStatus.FAILED,
        reward=None,
        exception="TaskImageBuildError",
    )

    [first, _] = await _cells(session, started["campaign_id"])
    assert (first.state, first.return_count) == ("open", 1)
    assert first.last_failure == "void"
    assert first.contributor_user_id is None
    assert first.contributor_ref is None
    assert first.group_id is None
    assert first.job_id is None
    assert first.reward is None


async def test_a_failure_awaiting_its_retry_stays_running(
    client, session, users, fake_catalogs
) -> None:
    """AE2: the scheduler has not decided, so the task still belongs to this group."""
    started, jobs = await _campaign(client, session, fake_catalogs)
    await _trial(session, jobs[0], reward=None, exception="RateLimitError")

    await _finish(session, jobs[0], RunStatus.FAILED, **RETRYABLE)

    [first, _] = await _cells(session, started["campaign_id"])
    assert first.state == "running"
    assert first.return_count == 0


async def test_a_replacement_that_scores_finishes_the_cell(
    client, session, users, fake_catalogs
) -> None:
    """The retry's commit finishes the task, and the trial it replaced never counts."""
    started, jobs = await _campaign(client, session, fake_catalogs)
    failed = await _trial(session, jobs[0], reward=None, exception="RateLimitError")
    await _finish(session, jobs[0], RunStatus.FAILED, **RETRYABLE)
    replacement = await _replacement(session, jobs[0], failed)
    [waiting, _] = await _cells(session, started["campaign_id"])
    assert (waiting.state, waiting.job_id) == ("running", replacement.job_id)

    trial = await _land(session, replacement, reward=0.5)

    [first, _] = await _cells(session, started["campaign_id"])
    assert (first.state, first.reward) == ("finished", 0.5)
    assert (first.job_id, first.trial_id) == (replacement.job_id, trial.trial_id)
    assert first.return_count == 0


async def test_a_task_waits_for_every_attempt_and_takes_their_mean(
    client, session, users, fake_catalogs
) -> None:
    """R15: two scores of two attempts finish the task at their mean."""
    started, jobs = await _campaign(client, session, fake_catalogs, attempts=2)
    await _trial(session, jobs[0], reward=1.0)
    jobs[0].status = RunStatus.RUNNING
    await session.commit()
    [partway, _] = await _cells(session, started["campaign_id"])
    assert partway.state == "running"

    await _land(session, jobs[0], reward=0.5, at=FINISHED + timedelta(minutes=1))

    [first, _] = await _cells(session, started["campaign_id"])
    assert (first.state, first.reward) == ("finished", 0.75)
    assert first.finished_at == FINISHED + timedelta(minutes=1)


async def test_a_task_short_of_its_attempts_returns_whole(
    client, session, users, fake_catalogs
) -> None:
    """AE3: two scores of three do not finish it, and neither stays on the cell."""
    started, jobs = await _campaign(client, session, fake_catalogs, attempts=3)
    await _trial(session, jobs[0], reward=1.0)
    await _trial(session, jobs[0], reward=1.0)
    await _trial(session, jobs[0], reward=None, exception="RuntimeError")
    jobs[0].status = RunStatus.RUNNING
    await session.commit()
    [still, _] = await _cells(session, started["campaign_id"])
    assert still.state == "running"

    await _finish(session, jobs[0])

    [first, _] = await _cells(session, started["campaign_id"])
    assert (first.state, first.return_count) == ("open", 1)
    assert first.last_failure == "void"
    assert first.reward is None
    assert first.finished_at is None


async def test_a_scored_trial_no_round_can_hold_still_finishes_its_task(
    client, session, users, fake_catalogs
) -> None:
    """With no stored configuration the leaderboard cannot count it, so the task is
    finished on its score and marked, never handed back to be run again."""
    started, jobs = await _campaign(client, session, fake_catalogs)

    trial = await _land(session, jobs[0], reward=1.0, configured=False)

    [first, _] = await _cells(session, started["campaign_id"])
    assert (first.state, first.reward) == ("finished", 1.0)
    assert first.trial_id == trial.trial_id
    assert first.group_id == UUID(started["group_id"])
    assert (first.last_failure, first.return_count) == ("not_comparable", 0)
    campaign = await _fresh_campaign(session, started)
    assert (campaign.finished_count, campaign.score_so_far) == (1, 1.0)
    assert campaign.config_digest is None


async def test_the_mark_clears_when_the_leaderboard_can_count_the_trial(
    client, session, users, fake_catalogs
) -> None:
    """A backfilled record reaches the tile through the same drain as any score."""
    started, jobs = await _campaign(client, session, fake_catalogs)
    trial = await _land(session, jobs[0], reward=1.0, configured=False)

    trial.evaluation_config = _evaluated()
    trial.evaluation_config_digest = ROUND_DIGEST
    await session.commit()

    [first, _] = await _cells(session, started["campaign_id"])
    assert (first.state, first.last_failure) == ("finished", None)
    campaign = await _fresh_campaign(session, started)
    assert campaign.config_digest == ROUND_DIGEST


async def test_a_failed_run_still_returns_its_task(
    client, session, users, fake_catalogs
) -> None:
    """Only a score fills a task: a run that ends with none comes back as before."""
    started, jobs = await _campaign(client, session, fake_catalogs)

    await _land(session, jobs[0], reward=None, exception="RuntimeError")

    [first, _] = await _cells(session, started["campaign_id"])
    assert (first.state, first.return_count, first.reward) == ("open", 1, None)


async def test_error_text_never_reaches_the_board(
    client, session, users, fake_catalogs
) -> None:
    """Every viewer reads `last_failure`, so it holds a label and no run's words."""
    started, jobs = await _campaign(client, session, fake_catalogs)
    secret = "sk-live-do-not-show"

    await _trial(session, jobs[0], reward=None, exception=secret)
    await _finish(
        session,
        jobs[0],
        RunStatus.FAILED,
        terminal_error=secret,
        last_error=secret,
    )

    [first, _] = await _cells(session, started["campaign_id"])
    assert first.last_failure == "void"


async def test_a_cancelled_job_with_no_trial_returns_the_task(
    client, session, users, fake_catalogs
) -> None:
    """A give-back lands no trial, so the step cannot sit behind the trial check."""
    started, jobs = await _campaign(client, session, fake_catalogs)

    await _finish(session, jobs[0], RunStatus.CANCELLED)

    [first, _] = await _cells(session, started["campaign_id"])
    assert (first.state, first.last_failure) == ("open", "cancelled")


async def test_a_score_after_a_return_clears_the_last_failure(
    client, session, users, fake_catalogs
) -> None:
    """The label says why a task last came back, so the next score clears it."""
    dataset_id, run = await _bench(client, session, fake_catalogs)
    started = await _start(client, dataset_id, run)
    [cell, _] = await _cells(session, started["campaign_id"])
    await _finish(
        session, await session.get(JobSubmission, cell.job_id), RunStatus.CANCELLED
    )
    joined = await client.post(
        f"/campaigns/{started['campaign_id']}/joins",
        json=_range(await _other_run(client, session, run), 0, 0, "join"),
        headers=as_user(OTHER),
    )
    assert joined.status_code == 202, joined.text
    [held, _] = await _cells(session, started["campaign_id"])
    assert held.last_failure == "cancelled"

    await _land(session, await session.get(JobSubmission, held.job_id), reward=0.5)

    [first, _] = await _cells(session, started["campaign_id"])
    assert (first.state, first.last_failure) == ("finished", None)


async def test_any_number_of_cells_fits_one_read(session) -> None:
    """A sweep over a whole benchmark stays under asyncpg's bind limit."""
    pairs = [(uuid4(), uuid4()) for _ in range(8_200)]

    assert await campaign_cells._attempts(session, pairs) == {}


async def test_a_failed_job_with_no_trial_returns_the_task(
    client, session, users, fake_catalogs
) -> None:
    """A run that never came up still gives its task back, under a fixed label."""
    started, jobs = await _campaign(client, session, fake_catalogs)

    await _finish(session, jobs[0], RunStatus.FAILED)

    [first, _] = await _cells(session, started["campaign_id"])
    assert (first.state, first.last_failure) == ("open", "failed")


async def test_a_group_that_lost_its_cell_changes_nothing_on_it(
    client, session, users, fake_catalogs
) -> None:
    """A late run of the first group leaves the task with whoever holds it now."""
    dataset_id, run = await _bench(client, session, fake_catalogs)
    started = await _start(client, dataset_id, run)
    [cell, _] = await _cells(session, started["campaign_id"])
    lost = await session.get(JobSubmission, cell.job_id)
    await _finish(session, lost, RunStatus.CANCELLED)
    other = await _other_run(client, session, run)
    joined = await client.post(
        f"/campaigns/{started['campaign_id']}/joins",
        json=_range(other, 0, 0, "join"),
        headers=as_user(OTHER),
    )
    assert joined.status_code == 202, joined.text

    await _trial(session, lost, reward=1.0)
    await session.commit()
    await campaign_cells.follow_jobs(session, [lost.job_id])
    await session.commit()

    [first, _] = await _cells(session, started["campaign_id"])
    assert first.state == "claimed"
    assert str(first.group_id) == joined.json()["group_id"]
    assert first.reward is None


async def test_a_later_regrade_moves_the_reward_and_the_score(
    client, session, users, fake_catalogs
) -> None:
    """A grader rerun reaches the cell through its agent job, not a slot of its own."""
    started, jobs = await _campaign(client, session, fake_catalogs)
    original = await _land(session, jobs[0], reward=0.25)
    regrade = await _grading(session, jobs[0], original)

    made = await _land(session, regrade, reward=0.75)

    [first, _] = await _cells(session, started["campaign_id"])
    assert (first.state, first.reward) == ("finished", 0.75)
    assert first.trial_id == made.trial_id
    campaign = await _fresh_campaign(session, started)
    assert campaign.score_so_far == 0.75


async def test_the_last_task_completes_the_campaign_in_that_commit(
    client, session, users, fake_catalogs
) -> None:
    """R18: no sweep needed; the commit that scores the last task flips the status."""
    started, jobs = await _campaign(client, session, fake_catalogs, total=2)
    await _land(session, jobs[0], reward=1.0)
    assert (await _fresh_campaign(session, started)).status == "open"

    await _land(session, jobs[1], reward=0.5)

    campaign = await _fresh_campaign(session, started)
    assert campaign.status == "complete"
    assert campaign.completed_at is not None
    assert campaign.finished_count == campaign.task_total == 2
    assert campaign.score_so_far == 0.75


async def test_an_ended_campaign_never_completes(
    client, session, users, fake_catalogs
) -> None:
    """Running tasks finish as public trials, and the status stays ended."""
    started, jobs = await _campaign(client, session, fake_catalogs, total=2)
    await session.execute(
        sa.update(Campaign)
        .where(Campaign.campaign_id == UUID(started["campaign_id"]))
        .values(status="ended")
    )
    await session.commit()

    await _land(session, jobs[0], reward=1.0)
    await _land(session, jobs[1], reward=1.0)

    campaign = await _fresh_campaign(session, started)
    assert campaign.status == "ended"
    assert campaign.finished_count == 2


async def test_a_commit_of_many_jobs_recounts_each_campaign_once(
    client, session, users, fake_catalogs, monkeypatch
) -> None:
    """The recount runs after the drain's loop, not per family or per job."""
    started, jobs = await _campaign(client, session, fake_catalogs, tasks=4)
    recount = campaign_cells.recount_campaigns
    calls: list[set[UUID]] = []

    async def counted(session, campaign_ids):
        """Record what each drain recounted."""
        calls.append(set(campaign_ids))
        await recount(session, campaign_ids)

    monkeypatch.setattr(campaign_cells, "recount_campaigns", counted)
    for job in jobs:
        job.status = RunStatus.RUNNING

    await session.commit()

    assert calls == [{UUID(started["campaign_id"])}]


async def test_a_job_outside_any_campaign_pays_one_read(
    client, session, users, fake_catalogs
) -> None:
    """The drain step's ceiling: one query for a plain run, and nothing written."""
    _started, jobs = await _campaign(client, session, fake_catalogs)
    plain = await _plain_job(session, jobs[0].task_id)
    await session.commit()
    statements: list[str] = []

    def record(_conn, _cursor, statement, *_rest) -> None:
        """Keep every statement the step sends."""
        statements.append(statement)

    engine = (await session.connection()).sync_engine
    sa.event.listen(engine, "before_cursor_execute", record)
    try:
        await campaign_cells.follow_queued_jobs(session, [plain.job_id])
    finally:
        sa.event.remove(engine, "before_cursor_execute", record)

    reads = [
        s for s in statements if not s.lstrip().startswith(("SAVEPOINT", "RELEASE"))
    ]
    assert len(reads) == 1, reads


async def test_projecting_a_lineage_twice_changes_nothing(
    client, session, users, fake_catalogs
) -> None:
    """A redelivery lands on the same row: same stamp, same counts, no return."""
    started, jobs = await _campaign(client, session, fake_catalogs)
    await _land(session, jobs[0], reward=0.5)
    [before, _] = await _cells(session, started["campaign_id"])
    stamp, return_count = before.updated_at, before.return_count
    campaign_stamp = (await _fresh_campaign(session, started)).updated_at

    await campaign_cells.follow_queued_jobs(session, [jobs[0].job_id])
    await session.commit()

    [after, _] = await _cells(session, started["campaign_id"])
    assert (after.updated_at, after.return_count) == (stamp, return_count)
    campaign = await _fresh_campaign(session, started)
    assert campaign.updated_at == campaign_stamp


async def test_a_job_outside_any_campaign_costs_one_query(
    client, session, users, fake_catalogs
) -> None:
    """Every commit of every run pays for this step, so the miss stays a single read."""
    await _campaign(client, session, fake_catalogs)
    statements: list[str] = []

    def record(_conn, _cursor, statement, *_rest) -> None:
        """Keep each statement but the savepoint's own."""
        if "SAVEPOINT" not in statement:
            statements.append(statement)

    engine = (await session.connection()).engine.sync_engine
    sa.event.listen(engine, "before_cursor_execute", record)
    try:
        await campaign_cells.follow_queued_jobs(session, [uuid4()])
    finally:
        sa.event.remove(engine, "before_cursor_execute", record)

    assert len(statements) == 1


async def test_a_failing_campaign_step_never_costs_the_score(
    client, session, users, fake_catalogs, monkeypatch
) -> None:
    """The outcome commits, its queue row clears, and the cell waits for the sweep."""
    started, jobs = await _campaign(client, session, fake_catalogs)

    async def broken(*_args, **_kwargs):
        """Stand in for any failure inside the campaign step."""
        raise RuntimeError("campaign step failed")

    monkeypatch.setattr(campaign_cells, "recompute_cells", broken)

    trial = await _land(session, jobs[0], reward=1.0)

    outcome = await session.scalar(
        sa.select(TrialOutcome).where(TrialOutcome.trial_id == trial.trial_id)
    )
    assert outcome is not None and outcome.score_reward == 1.0
    assert not await session.scalar(
        sa.select(sa.func.count())
        .select_from(ScoreRefreshQueue)
        .where(ScoreRefreshQueue.job_id == jobs[0].job_id)
    )
    [first, _] = await _cells(session, started["campaign_id"])
    assert first.state == "claimed"
