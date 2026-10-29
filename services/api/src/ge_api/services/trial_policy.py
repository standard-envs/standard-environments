"""Shared policy for selecting authoritative Harbor trials."""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONPATH

from ge_api.db.tables import (
    Job,
    JobSubmission,
    Trial,
    TrialReward,
)
from ge_api.services.reward_policy import PREFERRED_REWARD_DIMENSION
from ge_core.evaluation import EVALUATION_MODE_KEY, OUTPUT_INTEGRITY, EvaluationMode
from ge_core.harbor.attempt_outcome import (
    ATTEMPT_OUTCOME_KEY,
    NO_ANSWER,
    SCORE_REASON_KEY,
)
from ge_core.models.trial import RewardStatus
from ge_core.ports.runner import RunStatus


def evaluation_mode(trial: type[Trial] = Trial) -> sa.ColumnElement[str]:
    """The immutable mode stamped by ingestion; pre-mode trials remain scored."""
    return sa.func.coalesce(
        trial.harbor_payload[EVALUATION_MODE_KEY].astext, EvaluationMode.SCORED.value
    )


def quality_scored(trial: type[Trial] = Trial) -> sa.ColumnElement[bool]:
    """Whether this trial may contribute a numeric quality score."""
    return evaluation_mode(trial) == EvaluationMode.SCORED.value


def authoritative_trial(trial: type[Trial]) -> sa.ColumnElement[bool]:
    """Exclude a trial once a successful, completely graded retry replaced it, and a
    replacement once a later one did; an errored regrade replaces nothing (PR 1135).
    An additional judge's grading neither replaces nor is ever counted itself."""
    replacement_job = sa.orm.aliased(JobSubmission)
    replacement_trial = sa.orm.aliased(Trial)
    superseded = sa.exists(
        sa.select(1)
        .select_from(replacement_job)
        .join(replacement_trial, replacement_trial.job_id == replacement_job.job_id)
        .where(
            replacement_job.retry_of_trial_id == trial.trial_id,
            replacement_job.replaces_grade,
            replacement_job.status == RunStatus.SUCCEEDED,
            replacement_job.purged_at.is_(None),
            complete_grade(replacement_trial),
        )
        .correlate(trial)
    )
    own_job = sa.orm.aliased(JobSubmission)
    later_job = sa.orm.aliased(JobSubmission)
    later_trial = sa.orm.aliased(Trial)
    outranked = sa.exists(
        sa.select(1)
        .select_from(own_job)
        .join(
            later_job,
            sa.and_(
                later_job.retry_of_trial_id == own_job.retry_of_trial_id,
                later_job.job_id != own_job.job_id,
                later_job.replaces_grade,
                later_job.status == RunStatus.SUCCEEDED,
                later_job.purged_at.is_(None),
                # Total order: a submitted_at tie breaks on job_id (Codex PR 397 r2).
                sa.or_(
                    later_job.submitted_at > own_job.submitted_at,
                    sa.and_(
                        later_job.submitted_at == own_job.submitted_at,
                        later_job.job_id > own_job.job_id,
                    ),
                ),
            ),
        )
        .join(later_trial, later_trial.job_id == later_job.job_id)
        .where(
            own_job.job_id == trial.job_id,
            own_job.retry_of_trial_id.is_not(None),
            complete_grade(later_trial),
        )
        .correlate(trial)
    )
    grading_job = sa.orm.aliased(JobSubmission)
    additional = (
        sa.exists()
        .where(
            grading_job.job_id == trial.job_id,
            grading_job.adds_grade,
        )
        .correlate(trial)
    )
    return sa.and_(~superseded, ~outranked, ~additional)


def outcome_class(
    trial: type[Trial],
    *,
    errored: sa.ColumnElement[bool],
    scored: sa.ColumnElement[bool],
) -> sa.ColumnElement[str]:
    """A trial's outcome by precedence: failed attempt, void (exception or an errored
    grade), scored, else unscored; run groups and stored outcomes share this rule."""
    return sa.case(
        (failed_attempt(trial), "failed"),
        (void_trial(trial, errored=errored), "void"),
        (sa.and_(scored, quality_scored(trial)), "scored"),
        else_="unscored",
    )


def failed_attempt(trial: type[Trial]) -> sa.ColumnElement[bool]:
    """The outcome class `failed`: the agent's own attempt failed."""
    return trial.harbor_payload[ATTEMPT_OUTCOME_KEY].astext == "failed"


def void_trial(
    trial: type[Trial], *, errored: sa.ColumnElement[bool]
) -> sa.ColumnElement[bool]:
    """The outcome class `void` once `failed` is ruled out: the trial raised, or a
    reward errored (*errored*)."""
    return sa.or_(trial.exception_type.is_not(None), errored)


def agent_output(trial: type[Trial]) -> sa.ColumnElement[bool]:
    """`agent_outputs_recorded` in SQL, the rule the trial Regrade checks: every step of
    a multi-step trial has a result, else the trial's own; none if it never came up."""

    def has(path: str) -> sa.ColumnElement[bool]:
        """Whether *path* matches anything in the trial's Harbor payload."""
        return sa.func.jsonb_path_exists(trial.harbor_payload, sa.cast(path, JSONPATH))

    return sa.case(
        (
            # Not `$.step_results[0]`: lax mode wraps a single-step `null` as an array.
            has('$ ? (@.step_results.type() == "array" && @.step_results.size() > 0)'),
            ~has(
                "$.step_results[*]"
                " ? (!(exists(@.agent_result)) || @.agent_result == null)"
            ),
        ),
        else_=has("$.agent_result ? (@ != null)"),
    )


def counted_evidence(trial: type[Trial]) -> sa.ColumnElement[bool]:
    """Every trial's grade counts except a cancelled ("absent") one; the attestation
    label is recorded and shown, never a gate (principal, 2026-10-19)."""
    return trial.harbor_payload["_ge_evidence_authority"].astext.is_distinct_from(
        "absent"
    )


def timeout_grade_evidence(authority: object) -> bool:
    """Whether a graded agent timeout counts: the same rule as `counted_evidence`."""
    return authority != "absent"


def complete_grade(trial: type[Trial] = Trial) -> sa.ColumnElement[bool]:
    """A trial whose primary `reward` scored and none of whose dimensions errored."""
    primary_score = (
        sa.exists()
        .where(
            TrialReward.trial_id == trial.trial_id,
            TrialReward.dimension
            == sa.case(
                (quality_scored(trial), PREFERRED_REWARD_DIMENSION),
                else_=OUTPUT_INTEGRITY,
            ),
            TrialReward.status == RewardStatus.SCORED,
            sa.or_(quality_scored(trial), TrialReward.value.in_((0.0, 1.0))),
        )
        .correlate(trial)
    )
    errored_grade = (
        sa.exists()
        .where(
            TrialReward.trial_id == trial.trial_id,
            TrialReward.status == RewardStatus.ERRORED,
        )
        .correlate(trial)
    )
    return sa.and_(primary_score, ~errored_grade)


def counted_trial(trial: type[Trial] = Trial) -> sa.ColumnElement[bool]:
    """A finished trial whose agent answered and whose grade is complete: the trials a
    score counts, each on its own whatever its siblings in the job did."""
    return sa.and_(
        quality_scored(trial),
        trial.finished_at.is_not(None),
        trial.exception_type.is_(None),
        counted_evidence(trial),
        trial.harbor_payload[ATTEMPT_OUTCOME_KEY].astext.is_distinct_from("failed"),
        trial.harbor_payload[SCORE_REASON_KEY].astext.is_distinct_from(NO_ANSWER),
        complete_grade(trial),
    )


def retained_output_trial(trial: type[Trial] = Trial) -> sa.ColumnElement[bool]:
    """Completed human output stays visible, including invalid or failed candidates."""
    return sa.and_(~quality_scored(trial), trial.finished_at.is_not(None))


def completed_output_run() -> sa.ColumnElement[bool]:
    """Display completed scored runs and retained human output independently."""
    human_output = (
        sa.exists()
        .where(
            Trial.job_id == JobSubmission.job_id,
            retained_output_trial(),
        )
        .correlate(JobSubmission)
    )
    return sa.or_(
        completed_graded_run(),
        sa.and_(
            JobSubmission.status.in_(
                (RunStatus.SUCCEEDED, RunStatus.FAILED, RunStatus.CANCELLED)
            ),
            human_output,
        ),
    )


def completed_graded_run(
    *, status: RunStatus | None = RunStatus.SUCCEEDED, every_trial: bool = False
) -> sa.ColumnElement[bool]:
    """Jobs of the selected status and full inventory holding a counted trial, or with
    `every_trial` whose authoritative trials all count; `None` skips the status."""
    complete = counted_trial(Trial)
    persisted_count = (
        sa.select(sa.func.count(Trial.trial_id))
        .where(Trial.job_id == JobSubmission.job_id)
        .correlate(JobSubmission)
        .scalar_subquery()
    )
    full_inventory = (
        sa.exists()
        .where(
            Job.job_id == JobSubmission.job_id,
            Job.n_total_trials > 0,
            Job.n_total_trials == persisted_count,
        )
        .correlate(JobSubmission)
    )
    retained = (Trial.job_id == JobSubmission.job_id, authoritative_trial(Trial))
    status_matches = JobSubmission.status == status if status is not None else sa.true()
    if not every_trial:
        counted = sa.exists().where(*retained, complete).correlate(JobSubmission)
        return sa.and_(status_matches, full_inventory, counted)
    has_trial = sa.exists().where(*retained).correlate(JobSubmission)
    incomplete = sa.exists().where(*retained, ~complete).correlate(JobSubmission)
    return sa.and_(status_matches, full_inventory, has_trial, ~incomplete)


def _errored_reward(trial: type[Trial]) -> sa.ColumnElement[bool]:
    """Whether some reward of *trial* errored."""
    return (
        sa.exists()
        .where(
            TrialReward.trial_id == trial.trial_id,
            TrialReward.status == RewardStatus.ERRORED,
        )
        .correlate(trial)
    )


def missing_trial(trial: type[Trial] = Trial) -> sa.ColumnElement[bool]:
    """A trial of outcome class `failed` or `void`: a round is missing it."""
    return sa.or_(
        failed_attempt(trial), void_trial(trial, errored=_errored_reward(trial))
    )


def rerunnable_trial(trial: type[Trial] = Trial) -> sa.ColumnElement[bool]:
    """A missing trial the agent must run again: its attempt failed, or it is void and
    the agent produced nothing; a void trial with agent output is regraded instead."""
    return sa.or_(
        failed_attempt(trial),
        sa.and_(missing_trial(trial), ~agent_output(trial)),
    )


def scored_attempt(trial: type[Trial] = Trial) -> sa.ColumnElement[bool]:
    """A trial whose agent finished and whose grade is complete: the outcome class
    `scored`, the only kind of trial another judge may grade."""
    return sa.and_(
        quality_scored(trial),
        trial.harbor_payload[ATTEMPT_OUTCOME_KEY].astext.is_distinct_from("failed"),
        trial.exception_type.is_(None),
        complete_grade(trial),
    )
