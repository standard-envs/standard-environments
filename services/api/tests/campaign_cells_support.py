"""Helpers other tests import, kept after STA-107 deleted this file's tests."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import sqlalchemy as sa
from campaigns_api_support import _bench, _start
from run_groups_api_support import USER
from test_round_completion_api import ROUND_DIGEST, _task_digest

from ge_api.db.tables import (
    Campaign,
    CampaignTask,
    Job,
    JobSubmission,
    RunGroupAttemptCurrentExecution,
    RunGroupAttemptExecution,
    RunGroupAttemptSlot,
    Trial,
    TrialReward,
)
from ge_api.db.tables.jobs import REPLACE_GRADING
from ge_api.services.job_env import build_job_env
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
