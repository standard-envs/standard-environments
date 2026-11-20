"""SQL predicates for the stored Batch handle contract."""

from typing import Any

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from ge_api.db.tables.jobs import JobSubmission, RunnerHandle
from ge_core.config import RunnerEnvironment
from ge_core.gcp_batch.handle import GcpBatchHandle, PhaseRecord

_PARKED_FIELD = "user_paused_at"
_PARKED_KEY = (
    GcpBatchHandle.model_fields[_PARKED_FIELD].serialization_alias or _PARKED_FIELD
)
_JOB_NAME_FIELD = "job_name"
_JOB_NAME_KEY = (
    PhaseRecord.model_fields[_JOB_NAME_FIELD].serialization_alias or _JOB_NAME_FIELD
)


def durable_batch_handle() -> sa.ColumnElement[Any]:
    """Read a job's committed Batch handle without relying on its projection."""
    batch = RunnerEnvironment.GCPBATCH.value
    stored = (
        sa.select(RunnerHandle.handle)
        .where(
            RunnerHandle.job_id == JobSubmission.job_id, RunnerHandle.provider == batch
        )
        .correlate(JobSubmission)
        .scalar_subquery()
    )
    return sa.cast(stored, JSONB)


def current_batch_handle() -> sa.ColumnElement[Any]:
    """Read the durable Batch handle or the job's last published reference."""
    projected = sa.case(
        (
            JobSubmission.environment == RunnerEnvironment.GCPBATCH.value,
            JobSubmission.external_ref,
        )
    )
    return sa.func.coalesce(durable_batch_handle(), sa.cast(projected, JSONB))


def batch_handle_parked(handle: sa.ColumnElement[Any]) -> sa.ColumnElement[bool]:
    """A Batch handle has confirmed that the trial is parked."""
    return handle[_PARKED_KEY].astext.is_not(None)


def batch_phase_job_name(
    handle: sa.ColumnElement[Any],
    phase: sa.SQLColumnExpression[str],
) -> sa.ColumnElement[str | None]:
    """The handle's current job for the named phase."""
    return handle[phase][_JOB_NAME_KEY].astext
