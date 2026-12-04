"""Rebuild deduplicated historical compute usage with recorded uncertainty.
Run once after deploy: `uv run python -m ge_worker.usage_backfill`."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.analysis_targets import AnalysisStatus
from ge_api.db.tables import (
    Analysis,
    ComputeUsageAttempt,
    JobProviderPhase,
    JobSubmission,
    TaskQaSession,
)
from ge_core.adapters.batch_plugin_jobs import JOB_PREFIX as BATCH_JOB_PREFIX
from ge_core.adapters.cloud_run_jobs import JobShape
from ge_core.adapters.factory import gcp_worker_credentials
from ge_core.config import RunnerEnvironment
from ge_core.lanes import METERED_LANES
from ge_core.metering.payer import AttemptOutcome
from ge_core.metering.pricing import CLOUD_RUN_LANE
from ge_core.metering.shapes import machine_shape
from ge_core.metering.usage import UsageSource
from ge_worker.billing_sync import BILLING_START
from ge_worker.metering import (
    JOB_OUTCOMES,
    Launch,
    conversation_feature,
    feature_of,
    plugin_run_attempt_key,
    record_close,
    record_launch,
    task_qa_attempt_key,
)
from ge_worker.plugin_runs import plugin_run_jobs

logger = logging.getLogger(__name__)

_ANALYSIS_OUTCOMES = {
    AnalysisStatus.READY: AttemptOutcome.COMPLETED,
    AnalysisStatus.CANCELLED: AttemptOutcome.CANCELLED,
    AnalysisStatus.FAILED: AttemptOutcome.FAILED,
}


@dataclass
class BackfillCount:
    """How many records each source gave, written or already there."""

    phases: int = 0
    analyses: int = 0
    task_qa: int = 0


def _region(external_job_name: str) -> str | None:
    """The region in a Batch job's resource name (`.../locations/<region>/jobs/...`)."""
    parts = external_job_name.split("/")
    return parts[parts.index("locations") + 1] if "locations" in parts[:-1] else None


async def _record(
    session: AsyncSession,
    launch: Launch,
    *,
    running_at: datetime | None,
    ended_at: datetime,
    outcome: AttemptOutcome,
    failure_reason: str | None = None,
    machine_type: str | None = None,
    execution_name: str | None = None,
    approximations: tuple[str, ...] = (),
) -> None:
    """Write one rebuilt attempt and its close; both skip a key already held."""
    await record_launch(session, launch)
    await record_close(
        session,
        launch.attempt_key,
        running_at=running_at,
        ended_at=ended_at,
        outcome=outcome,
        failure_reason=failure_reason,
        machine_type=machine_type,
        execution_name=execution_name,
        approximations=approximations,
    )


async def backfill_jobs(session: AsyncSession, since: datetime, now: datetime) -> int:
    """One attempt per provider phase row of each finished metered-lane job."""
    rows = await session.execute(
        sa.select(JobSubmission, JobProviderPhase)
        .join(JobProviderPhase, JobProviderPhase.job_id == JobSubmission.job_id)
        .where(
            JobSubmission.environment.in_(sorted(METERED_LANES)),
            JobSubmission.submitted_at >= since,
            JobSubmission.finished_at.is_not(None),
        )
        .order_by(JobSubmission.submitted_at, JobProviderPhase.phase)
    )
    count = 0
    for job, phase in rows.tuples():
        flags = ["backfill"]
        machine = phase.machine_type
        if machine is None:
            machine = job.sandbox_machine_type
            flags.append("job_machine_type")
        shape = machine_shape(machine) if machine else None
        vcpus = shape.vcpus if shape else job.sandbox_vcpus
        memory = shape.memory_mib if shape else job.sandbox_memory_mib
        started = phase.created_at or phase.scheduled_at or job.submitted_at
        ended = phase.ended_at or job.finished_at or now
        job_outcome = JOB_OUTCOMES.get(job.status, AttemptOutcome.FAILED)
        if phase.running_at is None:
            outcome = AttemptOutcome.NEVER_STARTED
        elif phase.state == "SUCCEEDED":
            outcome = AttemptOutcome.COMPLETED
        else:
            outcome = job_outcome
        await _record(
            session,
            Launch(
                attempt_key=phase.external_job_name.rsplit("/", 1)[-1],
                user_id=job.submitted_by,
                organization_id=(
                    str(job.organization_id)
                    if job.organization_id is not None
                    else None
                ),
                feature=feature_of(job),
                lane=job.environment,
                subject_kind="job",
                subject_id=str(job.job_id),
                phase=phase.phase,
                machine_type=machine,
                region=_region(phase.external_job_name) or job.sandbox_region,
                provisioning_model=job.sandbox_provisioning_model or "STANDARD",
                vcpus=Decimal(vcpus) if vcpus else None,
                memory_mib=memory or None,
                boot_disk_gib=job.sandbox_disk_gib,
                started_at=started,
                source=UsageSource.BACKFILL,
                approximations=tuple(flags),
            ),
            running_at=phase.running_at,
            ended_at=ended,
            outcome=outcome,
            failure_reason=job.failure_reason
            if outcome is AttemptOutcome.FAILED
            else None,
            machine_type=phase.machine_type,
            approximations=tuple(flags),
        )
        count += 1
    return count


async def backfill_analyses(
    session: AsyncSession,
    since: datetime,
    shape: JobShape | None,
    batch: JobShape | None = None,
) -> int:
    """One attempt per plugin run that started: a Cloud Run one at the job template's
    shape, a Batch one under its job id at the Batch lane's current machine."""
    rows = await session.scalars(
        sa.select(Analysis)
        .where(
            Analysis.started_at.is_not(None),
            Analysis.started_at >= since,
            Analysis.ended_at.is_not(None),
        )
        .order_by(Analysis.started_at)
    )
    count = 0
    for analysis in rows:
        assert analysis.started_at is not None and analysis.ended_at is not None
        key = plugin_run_attempt_key(str(analysis.analysis_id), analysis.execution)
        on_batch = key.startswith(BATCH_JOB_PREFIX)
        used = (batch or JobShape("", "", None, None)) if on_batch else shape
        flags = (
            "backfill",
            "current_lane_shape" if on_batch else "current_template_shape",
        )
        await _record(
            session,
            Launch(
                attempt_key=key,
                user_id=analysis.submitted_by,
                organization_id=(
                    str(analysis.organization_id)
                    if analysis.organization_id is not None
                    else None
                ),
                feature=analysis.producer.partition("@")[0],
                lane=RunnerEnvironment.GCPBATCH.value if on_batch else CLOUD_RUN_LANE,
                subject_kind="analysis",
                subject_id=str(analysis.analysis_id),
                machine_type=used.machine_type if used else None,
                region=(used.region or None) if used else None,
                provisioning_model="STANDARD",
                vcpus=used.vcpus if used else None,
                memory_mib=used.memory_mib if used else None,
                boot_disk_gib=used.boot_disk_gib if used else None,
                started_at=analysis.started_at,
                source=UsageSource.BACKFILL,
                approximations=flags,
            ),
            running_at=analysis.started_at,
            ended_at=analysis.ended_at,
            outcome=_ANALYSIS_OUTCOMES.get(analysis.status, AttemptOutcome.FAILED),
            execution_name=analysis.execution,
            approximations=flags,
        )
        count += 1
    return count


async def backfill_task_qa(
    session: AsyncSession, since: datetime, shape: JobShape | None
) -> int:
    """Close launched generations at terminal time, with legacy activity fallback."""
    rows = await session.execute(
        sa.select(TaskQaSession, ComputeUsageAttempt.started_at)
        .outerjoin(
            ComputeUsageAttempt,
            ComputeUsageAttempt.attempt_key
            == sa.func.concat(
                "task_qa:",
                sa.cast(TaskQaSession.session_id, sa.Text),
                ":",
                TaskQaSession.generation,
            ),
        )
        .where(
            TaskQaSession.generation > 0,
            # Execution names and pre-run records do not prove the container started.
            TaskQaSession.heartbeat_at.is_not(None),
            # A live generation is closed by its own finish, never at a heartbeat.
            TaskQaSession.status.not_in(("starting", "running")),
            TaskQaSession.created_at >= since,
        )
        .order_by(TaskQaSession.created_at)
    )
    count = 0
    for row, recorded_start in rows.tuples():
        key = task_qa_attempt_key(str(row.session_id), row.generation)
        started_at = recorded_start or row.created_at
        flags = (
            "backfill",
            "launch_to_terminal" if recorded_start else "session_start",
            "session_terminal_close" if row.execution_ended_at else "heartbeat_close",
            *(("current_template_shape",) if recorded_start is None else ()),
        )
        ended_at = row.execution_ended_at or row.heartbeat_at
        assert ended_at is not None
        await _record(
            session,
            Launch(
                attempt_key=key,
                user_id=row.owner_id,
                feature=conversation_feature(row.plugin),
                lane=CLOUD_RUN_LANE,
                subject_kind="task_qa_session",
                subject_id=str(row.session_id),
                machine_type=None,
                region=shape.region if shape else None,
                provisioning_model="STANDARD",
                vcpus=shape.vcpus if shape else None,
                memory_mib=shape.memory_mib if shape else None,
                started_at=started_at,
                source=UsageSource.BACKFILL,
                approximations=flags,
            ),
            running_at=started_at,
            ended_at=ended_at,
            outcome=AttemptOutcome.FAILED
            if row.status == "failed"
            else AttemptOutcome.COMPLETED,
            execution_name=row.execution,
            approximations=flags,
        )
        count += 1
    return count


async def backfill(
    sessions: async_sessionmaker[AsyncSession],
    *,
    now: datetime,
    shape: JobShape | None,
    since: datetime = BILLING_START,
    batch: JobShape | None = None,
) -> BackfillCount:
    """Rebuild every source's records since *since*, one transaction per source."""
    count = BackfillCount()
    async with sessions() as session, session.begin():
        count.phases = await backfill_jobs(session, since, now)
    async with sessions() as session, session.begin():
        count.analyses = await backfill_analyses(session, since, shape, batch)
    async with sessions() as session, session.begin():
        count.task_qa = await backfill_task_qa(session, since, shape)
    return count


async def current_shape(worker: Any, settings: Any) -> JobShape | None:
    """The plugin job's template now, read as live plugin runs read it; each record
    says so (`current_template_shape`). None when no plugin job is set."""
    if not worker.plugin_run_project:
        return None
    return await plugin_run_jobs(worker, await gcp_worker_credentials(settings)).shape()


def current_batch_shape(worker: Any, settings: Any) -> JobShape | None:
    """The Batch lane's machine and disk now, as a Batch plugin run starts on them; each
    record says so (`current_lane_shape`). None when no Batch lane is set."""
    batch = settings.gcpbatch
    if not batch.project:
        return None
    region = batch.region or worker.plugin_run_region
    return JobShape(
        "", region, None, None, lane=RunnerEnvironment.GCPBATCH.value,
        machine_type=batch.machine_type, boot_disk_gib=batch.boot_disk_gb,
    )  # fmt: skip


async def _main() -> None:
    """Backfill from the worker's own settings, then run one allocation pass."""
    from ge_api.db.session import dispose_engine, get_sessionmaker  # noqa: PLC0415
    from ge_core.config import get_settings  # noqa: PLC0415
    from ge_worker.settings import WorkerSettings  # noqa: PLC0415
    from ge_worker.usage_allocate import allocate_usage  # noqa: PLC0415

    settings = WorkerSettings()
    sessions = get_sessionmaker()
    shape = await current_shape(settings, get_settings())
    batch = current_batch_shape(settings, get_settings())
    now = datetime.now(UTC)
    try:
        count = await backfill(sessions, now=now, shape=shape, batch=batch)
        written = await allocate_usage(sessions, now=now)
    finally:
        await dispose_engine()
    print(f"backfilled {count}; allocation wrote {written} rows")  # noqa: T201


if __name__ == "__main__":
    asyncio.run(_main())
