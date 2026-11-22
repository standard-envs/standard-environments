"""The one rule that fails a `harbor_run` job whose stored attempts all failed (166)."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, NamedTuple
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import JobSubmission, Trial, TrialReward
from ge_core.harbor.attempt_outcome import (
    ATTEMPT_FAILURE_KEY,
    classify_agent_record,
    exception_detail,
    grading_exception_reason,
    recorded_agent_failure,
)
from ge_core.harbor.regrade_policy import agent_outputs_recorded
from ge_core.retry_policy import (
    ATTEMPT_PHASE_STAGE,
    agent_failure_is_retryable,
    grading_failure_is_retryable,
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
    """The first stored attempt failure's classification, or None when a trial failed by
    an ordinary Harbor exception instead, which `stored_trials_failure` classifies."""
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
    trials = list(
        await session.scalars(
            sa.select(Trial)
            .where(Trial.job_id == job.job_id)
            .order_by(Trial.started_at, Trial.trial_id)
        )
    )
    if retry_failure_stage(job) == "grader":
        reason, detail = _grading_failure(trials)
        return JobFailure(
            "grader",
            reason,
            not trials
            or await _job_grading_failure_is_retryable(session, job.job_id, trials),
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
            "grader",
            reason,
            await _job_grading_failure_is_retryable(session, job.job_id, trials),
            detail,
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


async def _job_grading_failure_is_retryable(
    session: AsyncSession, job_id: UUID, trials: Sequence[Trial]
) -> bool:
    """Whether an errored LLM or agent reward, or a retryable exception, failed it."""
    reward_error = await session.scalar(
        sa.select(TrialReward.trial_id)
        .join(Trial, Trial.trial_id == TrialReward.trial_id)
        .where(
            Trial.job_id == job_id,
            TrialReward.status == "errored",
            TrialReward.kind.in_(("llm", "agent")),
        )
        .limit(1)
    )
    return reward_error is not None or any(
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
