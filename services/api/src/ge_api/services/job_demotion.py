"""The one rule that fails a `harbor_run` job whose stored attempts all failed (166)."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Sequence
from typing import Any, NamedTuple
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import JobSubmission, Trial, TrialReward
from ge_api.services.run_visibility import HARBOR_RUN_KIND
from ge_core.harbor.attempt_outcome import (
    ATTEMPT_FAILURE_KEY,
    classify_agent_record,
    exception_detail,
    grading_exception_reason,
    recorded_agent_failure,
)
from ge_core.harbor.regrade_policy import agent_outputs_recorded
from ge_core.ports.runner import RunStatus
from ge_core.retry_policy import (
    ATTEMPT_PHASE_STAGE,
    agent_failure_is_retryable,
    grading_failure_is_retryable,
)

#: The columns a demotion writes, kept to put them back when a repair undoes the cause.
_DEMOTED = (
    "status",
    "terminal_status",
    "last_error",
    "terminal_error",
    "failure_stage",
    "failure_reason",
    "failure_retryable",
)


class JobFailure(NamedTuple):
    """A failed job's stage, reason, retryability, and Harbor's text when it has any."""

    stage: str
    reason: str
    retryable: bool
    error: str | None = None


def retry_failure_stage(job: JobSubmission, otherwise: str = "agent") -> str:
    """A grading-only job ran no agent, so every failure of it is a grading one."""
    return (
        "grader"
        if job.retry_of_trial_id is not None or job.source_agent_job_id is not None
        else otherwise
    )


def all_attempts_failed(outcomes: Sequence[tuple[Any, str | None]]) -> bool:
    """Whether every (attempt failure, exception type) row is a failed attempt."""
    return bool(outcomes) and all(
        isinstance(failure, dict) or exception_type is not None
        for failure, exception_type in outcomes
    )


def attempts_failure(
    job: JobSubmission, outcomes: Sequence[tuple[Any, str | None]]
) -> JobFailure | None:
    """The first attempt failure's classification, or None when a trial failed by an
    ordinary Harbor exception; call it only once `all_attempts_failed` held."""
    if not all(isinstance(failure, dict) for failure, _ in outcomes):
        return None
    first = outcomes[0][0]
    stage = ATTEMPT_PHASE_STAGE.get(str(first.get("phase")), "agent")
    return JobFailure(
        retry_failure_stage(job, stage),
        str(first.get("code") or "attempt_failed"),
        bool(first.get("retryable", False)),
        first.get("message") or first.get("code"),
    )


async def stored_trials_failure(
    session: AsyncSession, job: JobSubmission
) -> JobFailure:
    """A failed `harbor_run` job's classification, read from its stored trials alone."""
    return (await stored_trials_failures(session, [job]))[job.job_id]


async def stored_trials_failures(
    session: AsyncSession, jobs: Sequence[JobSubmission]
) -> dict[UUID, JobFailure]:
    """Each job's `stored_trials_failure`, from one read of their trials and one of
    their errored judge or agent rewards."""
    ids = sa.any_(sa.literal([job.job_id for job in jobs], sa.ARRAY(sa.Uuid)))
    trials: dict[UUID | None, list[Trial]] = defaultdict(list)
    for trial in await session.scalars(
        sa.select(Trial)
        .where(Trial.job_id == ids)
        .order_by(Trial.job_id, Trial.started_at, Trial.trial_id)
    ):
        trials[trial.job_id].append(trial)
    reward_errors = set(
        await session.scalars(
            sa.select(Trial.job_id)
            .join(TrialReward, Trial.trial_id == TrialReward.trial_id)
            .where(
                Trial.job_id == ids,
                TrialReward.status == "errored",
                TrialReward.kind.in_(("llm", "agent")),
            )
        )
    )
    return {
        job.job_id: _trials_failure(
            job, trials[job.job_id], job.job_id in reward_errors
        )
        for job in jobs
    }


async def jobs_with_stored_failures(
    session: AsyncSession, job_id: UUID | None = None
) -> list[UUID]:
    """Succeeded `harbor_run` jobs holding a stored failed attempt (what a backfill
    stopped before its demotion left), only *job_id* when one is given."""
    query = (
        sa.select(Trial.job_id)
        .join(JobSubmission, JobSubmission.job_id == Trial.job_id)
        .where(
            JobSubmission.kind == HARBOR_RUN_KIND,
            JobSubmission.status == RunStatus.SUCCEEDED,
            sa.func.jsonb_typeof(Trial.harbor_payload[ATTEMPT_FAILURE_KEY]) == "object",
        )
        .distinct()
    )
    if job_id is not None:
        query = query.where(Trial.job_id == job_id)
    return list(await session.scalars(query))


async def jobs_with_every_attempt_failed(
    session: AsyncSession, job_ids: Sequence[UUID]
) -> set[UUID]:
    """The jobs among *job_ids* whose every attempt failed, by the rule that demotes
    them; promotion reads the same answer, so the two never disagree."""
    outcomes = await _attempt_outcomes(session, job_ids)
    return {job_id for job_id in job_ids if all_attempts_failed(outcomes[job_id])}


async def demote_failed_jobs(
    session: AsyncSession, job_ids: Iterable[UUID]
) -> list[UUID]:
    """Fail each succeeded `harbor_run` job in *job_ids* whose trials all failed, as the
    terminal pass would have; read the committed rows, so run it after a commit."""
    jobs = list(
        await session.scalars(
            sa.select(JobSubmission)
            .where(
                JobSubmission.job_id
                == sa.any_(sa.literal(sorted(set(job_ids)), sa.ARRAY(sa.Uuid))),
                JobSubmission.kind == HARBOR_RUN_KIND,
                JobSubmission.status == RunStatus.SUCCEEDED,
            )
            .order_by(JobSubmission.job_id)
        )
    )
    if not jobs:
        return []
    outcomes = await _attempt_outcomes(session, [job.job_id for job in jobs])
    failed = [job for job in jobs if all_attempts_failed(outcomes[job.job_id])]
    failures: dict[UUID, JobFailure] = {}
    mixed = []
    for job in failed:
        if (failure := attempts_failure(job, outcomes[job.job_id])) is None:
            mixed.append(job)
        else:
            failures[job.job_id] = failure
    if mixed:
        failures.update(await stored_trials_failures(session, mixed))
    before = {
        job.job_id: {name: getattr(job, name) for name in _DEMOTED} for job in failed
    }
    for job in failed:
        failure = failures[job.job_id]
        job.status = job.terminal_status = RunStatus.FAILED
        job.last_error = job.terminal_error = failure.error
        job.failure_stage = failure.stage
        job.failure_reason = failure.reason
        job.failure_retryable = failure.retryable
    await session.flush()
    # The write waits for a repair holding the row, so one that committed first shows
    # here; one that runs later sees the job failed and promotes it. Review
    # (2026-11-22): `with_for_update(key_share=True)` emits FOR NO KEY UPDATE, which
    # this UPDATE conflicts with; the race test fails without the reread.
    again = await _attempt_outcomes(session, [job.job_id for job in failed])
    for job in failed:
        if not all_attempts_failed(again[job.job_id]):
            for name, value in before[job.job_id].items():
                setattr(job, name, value)
    await session.flush()
    return [job.job_id for job in failed if job.status == RunStatus.FAILED]


async def _attempt_outcomes(
    session: AsyncSession, job_ids: Sequence[UUID]
) -> dict[UUID, list[tuple[Any, str | None]]]:
    """Each job's (attempt failure, exception type) rows, one per trial, in order."""
    rows = await session.execute(
        sa.select(
            Trial.job_id,
            Trial.harbor_payload[ATTEMPT_FAILURE_KEY],
            Trial.exception_type,
        )
        .where(Trial.job_id == sa.any_(sa.literal(list(job_ids), sa.ARRAY(sa.Uuid))))
        .order_by(Trial.job_id, Trial.started_at, Trial.trial_id)
    )
    outcomes: dict[UUID, list[tuple[Any, str | None]]] = defaultdict(list)
    for job_id, failure, exception_type in rows:
        outcomes[job_id].append((failure, exception_type))
    return outcomes


def _trials_failure(
    job: JobSubmission, trials: Sequence[Trial], reward_error: bool
) -> JobFailure:
    """A failed job's classification from its *trials*; *reward_error* is whether a
    judge or agent reward errored."""
    if retry_failure_stage(job) == "grader":
        reason, detail = _grading_failure(trials)
        return JobFailure(
            "grader",
            reason,
            not trials or _grading_retryable(trials, reward_error),
            detail,
        )
    if not trials:
        return JobFailure("agent", "run_result_missing", False)
    failed_agent_trials = [
        trial for trial in trials if _trial_agent_execution_failed(trial)
    ]
    if not failed_agent_trials:
        reason, detail = _grading_failure(trials)
        return JobFailure(
            "grader", reason, _grading_retryable(trials, reward_error), detail
        )
    failures = [
        trial.harbor_payload.get(ATTEMPT_FAILURE_KEY) for trial in failed_agent_trials
    ]
    preagent_failures = [
        failure
        for trial in failed_agent_trials
        if trial.harbor_payload.get("agent_result") is None
        and trial.harbor_payload.get("agent_execution") is None
        and (failure := classify_agent_record(trial.harbor_payload)) is not None
    ]
    primary = min(
        preagent_failures,
        key=lambda failure: (failure.retryable, failure.code),
        default=None,
    )
    return JobFailure(
        "agent",
        primary.code if primary is not None else "agent_execution",
        all(failure.retryable for failure in preagent_failures)
        and agent_failure_is_retryable(
            trial.exception_type for trial in failed_agent_trials
        )
        and all(
            bool(failure.get("retryable", False))
            for failure in failures
            if isinstance(failure, dict)
        ),
    )


def _trial_agent_execution_failed(trial: Trial) -> bool:
    """A recorded agent-phase failure, or an agent run (any step's) with no result."""
    payload = trial.harbor_payload
    failure = payload.get(ATTEMPT_FAILURE_KEY)
    if isinstance(failure, dict):
        return recorded_agent_failure(payload) is not None
    return not agent_outputs_recorded(payload)


def _grading_retryable(trials: Sequence[Trial], reward_error: bool) -> bool:
    """Whether an errored LLM or agent reward, or a retryable exception, failed it."""
    return reward_error or any(
        grading_failure_is_retryable(trial.exception_type, reward_error=False)
        for trial in trials
    )


def _grading_failure(trials: Sequence[Trial]) -> tuple[str, str | None]:
    """A grader failure's reason and Harbor's text, from the first trial that recorded
    an exception; with none recorded the reason stays `grader_transport`."""
    for trial in trials:
        if trial.exception_type is None:
            # Review (2026-10-27): a timeout-zero trial stores no exception_type (none
            # in production), so it never sets last_error and the graded-timeout
            # backfill can still flip its job.
            continue
        # Review (2026-10-27): this text becomes `last_error`, which `run_read` shows
        # every viewer of a visible run; the principal ruled a public run's error is
        # meant to be read. Trial pages still blank attempt messages for non-owners.
        info = trial.harbor_payload.get("exception_info")
        detail = exception_detail(trial.exception_type, info)
        return grading_exception_reason(trial.exception_type), detail
    return "grader_transport", None
