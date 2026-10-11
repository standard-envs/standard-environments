"""Shared policy for selecting authoritative Harbor trials."""

from __future__ import annotations

import sqlalchemy as sa

from ge_api.db.tables import (
    CLI_TASK_RUN,
    CliJobImport,
    Job,
    JobSubmission,
    Trial,
    TrialReward,
)
from ge_api.services.reward_policy import PREFERRED_REWARD_DIMENSION
from ge_core.harbor.attempt_outcome import (
    ATTEMPT_OUTCOME_KEY,
    NO_ANSWER,
    SCORE_REASON_KEY,
)
from ge_core.harbor.evidence import UNPROVEN_EVIDENCE_REASONS
from ge_core.models.trial import RewardStatus
from ge_core.ports.runner import RunStatus


def authoritative_trial(trial: type[Trial]) -> sa.ColumnElement[bool]:
    """Exclude a trial after a successful retry has produced a replacement trial,
    and a replacement trial once a later successful replacement of the same
    original exists (Codex PR 394: repeated regrades must not double-count)."""
    replacement_job = sa.orm.aliased(JobSubmission)
    replacement_trial = sa.orm.aliased(Trial)
    superseded = sa.exists(
        sa.select(1)
        .select_from(replacement_job)
        .join(replacement_trial, replacement_trial.job_id == replacement_job.job_id)
        .where(
            replacement_job.retry_of_trial_id == trial.trial_id,
            replacement_job.status == RunStatus.SUCCEEDED,
            replacement_job.purged_at.is_(None),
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
        )
        .correlate(trial)
    )
    return sa.and_(~superseded, ~outranked)


def counted_evidence(trial: type[Trial]) -> sa.ColumnElement[bool]:
    """Platform evidence that counts: attested, or refused only because the host did
    not prove isolation. Any other refusal is false; a trial with no stamp is NULL."""
    authority = trial.harbor_payload["_ge_evidence_authority"].astext
    reason = sa.func.coalesce(trial.harbor_payload["_ge_evidence_reason"].astext, "")
    return sa.or_(
        authority.in_(("host_attested", "batch_attested")),
        sa.and_(authority == "invalid", reason.in_(sorted(UNPROVEN_EVIDENCE_REASONS))),
    )


def timeout_grade_evidence(authority: object, reason: object) -> bool:
    """Keep the counted evidence policy and explicit legacy import compatibility."""
    return authority in ("host_attested", "batch_attested", "legacy_unverified") or (
        authority == "invalid"
        and isinstance(reason, str)
        and reason in UNPROVEN_EVIDENCE_REASONS
    )


def complete_grade() -> sa.ColumnElement[bool]:
    """A trial whose primary `reward` scored and none of whose dimensions errored."""
    primary_score = (
        sa.exists()
        .where(
            TrialReward.trial_id == Trial.trial_id,
            TrialReward.dimension == PREFERRED_REWARD_DIMENSION,
            TrialReward.status == RewardStatus.SCORED,
        )
        .correlate(Trial)
    )
    errored_grade = (
        sa.exists()
        .where(
            TrialReward.trial_id == Trial.trial_id,
            TrialReward.status == RewardStatus.ERRORED,
        )
        .correlate(Trial)
    )
    return sa.and_(primary_score, ~errored_grade)


def completed_graded_run(
    *, status: RunStatus | None = RunStatus.SUCCEEDED
) -> sa.ColumnElement[bool]:
    """Jobs with the selected status whose authoritative trials have complete grades;
    `None` skips the status, for a job still terminalizing (its row not yet final)."""
    imported_task_grade = (
        sa.exists()
        .where(
            CliJobImport.job_id == Trial.job_id,
            CliJobImport.source_trial_id == Trial.trial_id,
            CliJobImport.canonical_task_id == Trial.task_id,
            CliJobImport.projection_kind == CLI_TASK_RUN,
        )
        .correlate(Trial)
    )
    authority = Trial.harbor_payload["_ge_evidence_authority"].astext
    complete = sa.and_(
        Trial.finished_at.is_not(None),
        Trial.exception_type.is_(None),
        sa.func.coalesce(
            sa.or_(
                counted_evidence(Trial),
                sa.and_(authority == "legacy_unverified", imported_task_grade),
            ),
            False,
        ),
        Trial.harbor_payload[ATTEMPT_OUTCOME_KEY].astext.is_distinct_from("failed"),
        Trial.harbor_payload[SCORE_REASON_KEY].astext.is_distinct_from(NO_ANSWER),
        complete_grade(),
    )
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
    has_trial = sa.exists().where(*retained).correlate(JobSubmission)
    incomplete = sa.exists().where(*retained, ~complete).correlate(JobSubmission)
    return sa.and_(
        JobSubmission.status == status if status is not None else sa.true(),
        full_inventory,
        has_trial,
        ~incomplete,
    )
