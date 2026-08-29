"""Shared policy for selecting authoritative Harbor trials."""

from __future__ import annotations

import sqlalchemy as sa

from ge_api.db.tables import JobSubmission, Trial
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
