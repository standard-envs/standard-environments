"""Shared policy for selecting authoritative Harbor trials."""

from __future__ import annotations

import sqlalchemy as sa

from ge_api.db.tables import JobSubmission, Trial, TrialReward
from ge_api.services.reward_policy import PREFERRED_REWARD_DIMENSION
from ge_core.harbor.attempt_outcome import (
    ATTEMPT_OUTCOME_KEY,
    NO_ANSWER,
    SCORE_REASON_KEY,
)
from ge_core.models.trial import RewardStatus
from ge_core.ports.runner import RunStatus


def authoritative_trial(trial: type[Trial]) -> sa.ColumnElement[bool]:
    """Exclude a trial after a successful retry has produced a replacement trial."""
    replacement_job = sa.orm.aliased(JobSubmission)
    replacement_trial = sa.orm.aliased(Trial)
    superseded = sa.exists(
        sa.select(1)
        .select_from(replacement_job)
        .join(replacement_trial, replacement_trial.job_id == replacement_job.job_id)
        .where(
            replacement_job.retry_of_trial_id == trial.trial_id,
            replacement_job.status == RunStatus.SUCCEEDED,
        )
        .correlate(trial)
    )
    return ~superseded


def completed_graded_run() -> sa.ColumnElement[bool]:
    """Successful jobs whose authoritative trials all carry complete primary grades."""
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
    complete = sa.and_(
        Trial.finished_at.is_not(None),
        Trial.exception_type.is_(None),
        sa.func.coalesce(
            Trial.harbor_payload["_ge_evidence_authority"].astext.in_(
                ("host_attested", "batch_attested")
            ),
            False,
        ),
        Trial.harbor_payload[ATTEMPT_OUTCOME_KEY].astext.is_distinct_from("failed"),
        Trial.harbor_payload[SCORE_REASON_KEY].astext.is_distinct_from(NO_ANSWER),
        primary_score,
        ~errored_grade,
    )
    retained = (Trial.job_id == JobSubmission.job_id, authoritative_trial(Trial))
    has_trial = sa.exists().where(*retained).correlate(JobSubmission)
    incomplete = sa.exists().where(*retained, ~complete).correlate(JobSubmission)
    return sa.and_(JobSubmission.status == RunStatus.SUCCEEDED, has_trial, ~incomplete)
