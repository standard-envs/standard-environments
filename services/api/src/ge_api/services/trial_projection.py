"""Two views of a trial: the submitter's, and everyone else's.

`trial_visible_to` widened *who* may read a benchmark task's trials. This
decides *what* they read, and the two are deliberately separate decisions --
conflating them is how a visibility change becomes a disclosure change without
anyone writing that down.

**What the public view withholds, and why each one.**

* `trial_uri` is an absolute `file:///` URL into the machine that ran the
  trial. The checked-in fixture reads
  `file:///Users/djb/Projects/datasets/jobs/...`, so the field publishes an
  operator's username and directory layout to every authenticated caller.
* `harbor_payload` is the whole `TrialResult`, which embeds that same URI plus
  `config.trials_dir` and the full agent configuration. The scrubber
  (`ge_core.scrubber`) masks *credentials* by shape; it does not touch paths,
  usernames, or configuration, and was never meant to.
* `submitted_by` names the person who ran it. A benchmark result is a fact
  about a task and an agent; who happened to run it is not part of the result,
  and publishing it turns a leaderboard into an activity feed.

Everything the ruling asks for survives: rewards, cost, token counts, agent and
model identity, timings, the exception type, and the digests that let a client
join the trial back to its task.
"""

from __future__ import annotations

import logging
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    REPLACE_GRADING,
    JobSubmission,
    Trial,
    TrialCriterionResult,
    TrialOutcome,
    TrialReward,
)
from ge_api.schemas import (
    AttemptFailureRead,
    GradingTaskVersionRead,
    TrialCriterionResultRead,
    TrialDetail,
    TrialRead,
    TrialRewardRead,
)
from ge_api.services.evaluation_config import retained_reasoning_effort
from ge_api.services.jobs import (
    GRADING_ACTIVE_REPLACEMENT,
    OWNER_REGRADES_THE_RUN,
    JobSubmissionRefused,
    grading_evidence_refusal,
    grading_replacement_is_active,
    grading_source_judge,
    judge_selectors_for_jobs,
    may_grade,
    regrade_root_trial,
    replacement_gradings,
)
from ge_api.services.regrade import (
    RegradeEligibilityUnavailable,
    default_regrade_choice,
    regrade_task_choices,
)
from ge_api.services.reward_rules import display_reward, reward_rows, row_of
from ge_api.services.task_storage import TaskStorageUnreachable
from ge_api.services.trial_policy import (
    authoritative_trial,
    complete_grade,
    evaluation_mode,
)
from ge_api.services.visibility import trial_visible_to
from ge_core.adapters.factory import Services
from ge_core.evaluation import (
    EVALUATION_MODE_KEY,
    UNAVAILABLE_REVIEW_AUTHORITIES,
    EvaluationMode,
    review_status,
)
from ge_core.harbor.attempt_outcome import (
    ATTEMPT_FAILURE_KEY,
    ATTEMPT_OUTCOME_KEY,
    NO_ANSWER,
    SCORE_REASON_KEY,
)
from ge_core.harbor.regrade_policy import agent_outputs_recorded
from ge_core.ports.identity import Principal
from ge_core.ports.runner import RunStatus

logger = logging.getLogger(__name__)

#: Set to null in the public view. Named once, here, so the list and detail
#: routes cannot drift apart on what "redacted" means.
REDACTED_FIELDS = ("trial_uri", "submitted_by")


def viewer_owns(trial: Trial, principal: Principal) -> bool:
    """An owner reads their trial; admin access excludes private skill evidence."""
    return trial.submitted_by == principal.user_id or (
        principal.is_admin and not trial.owner_only
    )


def trial_read(trial: Trial, principal: Principal) -> TrialRead:
    """One trial, redacted unless the caller owns it.

    Redaction happens here rather than at the query, because the *rows* are
    legitimately visible -- it is three fields on an otherwise public record
    that are not. Filtering them in SQL would mean a second `select()` per
    view and two places to forget.
    """
    read = TrialRead.model_validate(trial)
    _attach_attempt_outcome(read, trial)
    payload = trial.harbor_payload if isinstance(trial.harbor_payload, dict) else {}
    read.evaluation_mode = EvaluationMode(
        payload.get(EVALUATION_MODE_KEY, EvaluationMode.SCORED)
    )
    read.reasoning_effort = retained_reasoning_effort(payload)
    if viewer_owns(trial, principal):
        return read
    for field in REDACTED_FIELDS:
        setattr(read, field, None)
    if read.attempt_failure is not None:
        # The bounded detail may name the operator's own network; the code
        # and phase are enough for a public reader.
        read.attempt_failure = read.attempt_failure.model_copy(update={"message": None})
    read.redacted = True
    return read


async def attach_evaluation_modes(
    session: AsyncSession, reads: list[TrialRead]
) -> None:
    """Attach immutable modes and technical readiness to a page in one bounded read."""
    if not reads:
        return
    rows = await session.execute(
        sa.select(
            Trial.trial_id,
            evaluation_mode().label("mode"),
            Trial.harbor_payload["_ge_evidence_authority"]
            .astext.in_(UNAVAILABLE_REVIEW_AUTHORITIES)
            .label("evidence_invalid"),
            TrialReward.dimension,
            TrialReward.value,
            TrialReward.status,
        )
        .outerjoin(TrialReward, TrialReward.trial_id == Trial.trial_id)
        .where(
            Trial.trial_id
            == sa.any_(sa.literal([read.trial_id for read in reads], sa.ARRAY(sa.Uuid)))
        )
    )
    grouped: dict[UUID, list[Any]] = {}
    modes: dict[UUID, str] = {}
    for row in rows:
        modes[row.trial_id] = row.mode
        grouped.setdefault(row.trial_id, []).append(row)
    for read in reads:
        read.evaluation_mode = EvaluationMode(
            modes.get(read.trial_id, EvaluationMode.SCORED)
        )
        rewards = grouped.get(read.trial_id, [])
        read.review_status = review_status(
            read.evaluation_mode,
            {row.dimension: row.value for row in rewards},
            finished=read.finished_at is not None,
            failed=(
                read.exception_type is not None
                or read.attempt_outcome == "failed"
                or read.score_reason == "no_answer"
            ),
            errored=any(row.status == "errored" for row in rewards),
            evidence_invalid=any(row.evidence_invalid for row in rewards),
        )
        if read.evaluation_mode == EvaluationMode.HUMAN_PREFERENCE:
            read.reward_dimension, read.reward, read.solved = None, None, None


def _attach_attempt_outcome(read: TrialRead, trial: Trial) -> None:
    """The platform's attempt classification rides in the payload projection."""
    payload = trial.harbor_payload if isinstance(trial.harbor_payload, dict) else {}
    if payload.get(SCORE_REASON_KEY) == NO_ANSWER:
        read.score_reason = "no_answer"
    if payload.get(ATTEMPT_OUTCOME_KEY) != "failed":
        return
    failure = payload.get(ATTEMPT_FAILURE_KEY)
    read.attempt_outcome = "failed"
    if isinstance(failure, dict):
        try:
            read.attempt_failure = AttemptFailureRead.model_validate(failure)
        except ValueError:
            read.attempt_failure = None


async def visible_trial(
    session: AsyncSession, principal: Principal, trial_id: UUID
) -> Trial:
    """Use the list visibility predicate, hiding missing and unauthorized IDs alike."""
    trial = await session.scalar(
        sa.select(Trial).where(Trial.trial_id == trial_id, trial_visible_to(principal))
    )
    if trial is None:
        raise HTTPException(status_code=404, detail=f"no trial {trial_id}")
    return trial


async def load_trial_detail(
    session: AsyncSession, principal: Principal, services: Services, trial_id: UUID
) -> TrialDetail:
    """Load authorized scores, criteria, retry eligibility and retained metadata."""
    trial = await visible_trial(session, principal, trial_id)
    rewards = await session.scalars(
        sa.select(TrialReward)
        .where(TrialReward.trial_id == trial_id)
        .order_by(TrialReward.dimension)
    )
    detail = TrialDetail.model_validate(trial_read(trial, principal))
    detail.rewards = [TrialRewardRead.model_validate(row) for row in rewards]
    criterion_results = await session.scalars(
        sa.select(TrialCriterionResult)
        .where(TrialCriterionResult.trial_id == trial_id)
        .order_by(
            TrialCriterionResult.dimension,
            TrialCriterionResult.criterion_id,
        )
    )
    detail.criterion_results = [
        TrialCriterionResultRead.model_validate(row) for row in criterion_results
    ]
    # Detail and list summaries use the same reward selection policy.
    rule = row_of(await reward_rows(session, [trial.task_id]), trial.task_id)
    detail.reward_dimension, detail.reward = display_reward(
        ((reward.dimension, reward.value) for reward in detail.rewards), rule
    )
    detail.solved = await session.scalar(
        sa.select(TrialOutcome.solved).where(TrialOutcome.trial_id == trial.trial_id)
    )
    await attach_evaluation_modes(session, [detail])
    detail.judge = (
        (await judge_selectors_for_jobs(session, [trial.job_id])).get(trial.job_id)
        if trial.job_id is not None
        else None
    )
    source_job = (
        await session.get(JobSubmission, trial.job_id)
        if trial.job_id is not None
        else None
    )
    detail.can_analyze = (
        not detail.redacted
        and trial.finished_at is not None
        and source_job is not None
        and source_job.output_dir is not None
        and source_job.purged_at is None
    )
    if trial.submitted_by == principal.user_id:
        # A replacement trial regrades the attempt at its lineage root, so
        # its eligibility and replacement history are the root's.
        try:
            root = await regrade_root_trial(session, trial)
        except JobSubmissionRefused as exc:
            root = trial
            detail.grading_retry_reason = str(exc)
        # Retry grading is a replace, which only the run's owner may send (`may_grade`).
        if detail.grading_retry_reason is None and not await may_grade(
            session, root, principal, REPLACE_GRADING
        ):
            detail.grading_retry_reason = OWNER_REGRADES_THE_RUN
        root_job = (
            source_job
            if root is trial
            else (
                await session.get(JobSubmission, root.job_id)
                if root.job_id is not None
                else None
            )
        )
        # Evidence and eligibility are the root's; the grading settings a
        # regrade keeps are this trial's own job (Codex PR 397 r2).
        detail.grading_source_judge = await grading_source_judge(session, source_job)
        retry_job = await session.scalar(replacement_gradings(root.trial_id).limit(1))
        if retry_job is not None:
            detail.grading_retry_job_id = retry_job.job_id
            detail.grading_retry_job_status = str(retry_job.status)
            if grading_replacement_is_active(retry_job):
                detail.grading_retry_reason = GRADING_ACTIVE_REPLACEMENT
        if root is trial:
            # Only the original names a regrade: the one the leaderboards count, so a
            # pending, failed, errored, purged or outranked regrade is never shown.
            detail.grading_retry_trial_id = await session.scalar(
                sa.select(Trial.trial_id)
                .join(JobSubmission, JobSubmission.job_id == Trial.job_id)
                .where(
                    JobSubmission.retry_of_trial_id == trial.trial_id,
                    JobSubmission.status == RunStatus.SUCCEEDED,
                    JobSubmission.purged_at.is_(None),
                    authoritative_trial(Trial),
                    complete_grade(),
                )
                .order_by(Trial.trial_id.desc())
                .limit(1)
            )
        if detail.grading_retry_reason is None:
            # Any retained trial is regradable (principal, 2026-09-15); what
            # went wrong last time is on `attempt_failure`, not a gate here.
            if not agent_outputs_recorded(root.harbor_payload):
                detail.grading_retry_reason = "agent execution did not complete"
            elif (refusal := grading_evidence_refusal(root_job, root)) is not None:
                detail.grading_retry_reason = refusal
            else:
                try:
                    choices = await regrade_task_choices(
                        session, root, principal=principal, storage=services.storage
                    )
                except (RegradeEligibilityUnavailable, TaskStorageUnreachable):
                    logger.warning(
                        "grading retry eligibility unavailable for trial %s",
                        trial.trial_id,
                        exc_info=True,
                    )
                    detail.grading_retry_reason = (
                        "grading retry eligibility is temporarily unavailable"
                    )
                else:
                    chosen = default_regrade_choice(choices, root)
                    detail.grading_task_versions = [
                        GradingTaskVersionRead(
                            task_id=choice.task.task_id,
                            version=choice.task.version,
                            refusal=choice.refusal,
                            default=choice is chosen,
                        )
                        for choice in choices
                    ]
                    if chosen is None:
                        detail.grading_retry_reason = "task evidence is unavailable"
                    else:
                        detail.grading_retry_reason = chosen.refusal
                        detail.grading_retryable = chosen.refusal is None
    if not detail.redacted and (source_job is None or source_job.purged_at is None):
        detail.harbor_payload = trial.harbor_payload
    return detail
