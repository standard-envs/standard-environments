"""Batch attempts reach the usage books at launch and close by phase or at terminal."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker

from ge_api.db.tables import ComputeUsageAttempt, ComputeUsageClose, JobSubmission
from ge_core.gcp_batch.testing import Harness
from ge_core.lanes import METERED_LANES
from ge_core.metering.payer import AttemptOutcome, Payer
from ge_core.ports.runner import (
    LaunchRecord,
    PhaseEnding,
    RunnerLaunchMetering,
    RunStatus,
)
from ge_worker import store
from ge_worker.metering import (
    JobUsageMeter,
    Launch,
    close_cloud_run,
    close_job_attempts,
    close_terminal_attempts,
    record_launch,
)

NOW = datetime(2026, 9, 14, 12, tzinfo=UTC)


async def _job(session, *, kind: str = "harbor_run") -> JobSubmission:
    """A gcpbatch job submitted by the dev contributor."""
    job = JobSubmission(
        job_id=uuid4(),
        kind=kind,
        status=RunStatus.RUNNING,
        environment="gcpbatch",
        submitted_by="dev-contributor",
        harbor_job_config={"n_attempts": 1, "agents": [{"name": "nop"}]},
        max_attempts=3,
    )
    session.add(job)
    await session.flush()
    return job


def _launch(job: JobSubmission, phase: str, attempt: int = 0) -> LaunchRecord:
    """The record the Batch runner sends for *phase* (as `_launch_record` builds it)."""
    suffix = f"-r{attempt}" if attempt else ""
    return LaunchRecord(
        job_id=job.job_id,
        attempt_key=f"ge-{job.job_id}-{phase}{suffix}",
        phase=phase,
        attempt=attempt,
        machine_type="n2-standard-4",
        region="us-east1",
        provisioning_model="STANDARD",
        boot_disk_gib=50,
    )


def _meter(session, job: JobSubmission) -> JobUsageMeter:
    """A meter writing through the test transaction."""
    sessions = async_sessionmaker(
        session.bind, expire_on_commit=False, join_transaction_mode="create_savepoint"
    )
    return JobUsageMeter(sessions, clock=lambda: NOW)


async def _closes(session, job: JobSubmission) -> dict[str, ComputeUsageClose]:
    """The job's closes keyed by attempt key."""
    rows = await session.execute(
        sa.select(ComputeUsageAttempt.attempt_key, ComputeUsageClose)
        .join(ComputeUsageClose)
        .where(ComputeUsageAttempt.subject_id == str(job.job_id))
    )
    return {key: close for key, close in rows.all()}






async def test_a_books_failure_never_fails_a_cloud_run_finish():
    """PR 1048 review: a `jobs.get` or database error is logged, not raised."""

    class Unreachable:
        """Cloud Run answers no execution read."""

        async def get(self, name):
            """Fail as a 503 would."""
            raise RuntimeError("Cloud Run 503")

    def down():
        """A session factory whose database is unreachable."""
        raise ConnectionError("database down")

    await close_cloud_run(down, Unreachable(), "plugin_run:x", "executions/x")  # type: ignore[arg-type]
    await close_cloud_run(down, Unreachable(), "plugin_run:x", "")  # type: ignore[arg-type]






















def test_every_metered_lane_runner_reports_its_launches(tmp_path):
    """The lane rows that meter compute are served by runners with the metering port."""
    assert {"gcpbatch"} == METERED_LANES
    assert isinstance(Harness(tmp_path).runner, RunnerLaunchMetering)






#: What the runner reads off the VM's usage.json and hands over with the ending.
USED = {
    "vm_memory_peak_mib": 5200,
    "vm_memory_total_mib": 7953,
    "trial_memory_peak_mib": 3072,
    "trial_cpu_peak_cores": 1.5,
    "oom_kills": 1,
    "disk_used_gib": 31,
    "disk_total_gib": 49,
    "limit_cpus": None,
    "limit_memory_mib": None,
    "samples": 40,
    "interval_seconds": 5.0,
}
TASK = "sha256:" + "ab" * 32


async def _measurements(session, job: JobSubmission) -> dict[str, object]:
    """The job's measurement rows keyed by attempt key."""
    from ge_api.db.tables import ComputeUsageMeasurement

    rows = await session.execute(
        sa.select(ComputeUsageAttempt.attempt_key, ComputeUsageMeasurement)
        .join(ComputeUsageMeasurement)
        .where(ComputeUsageAttempt.subject_id == str(job.job_id))
    )
    return {key: row for key, row in rows.all()}








async def _graded(session, job, phase: str, attempt: int, **used) -> None:
    """One closed attempt of *job*'s *phase* that measured *used*."""
    meter = _meter(session, job)
    await meter.launched(_launch(job, phase, attempt))
    suffix = f"-r{attempt}" if attempt else ""
    await meter.ended(
        PhaseEnding(
            attempt_key=f"ge-{job.job_id}-{phase}{suffix}",
            running_at=NOW,
            ended_at=NOW + timedelta(minutes=3),
            completed=True,
            usage={**USED, "oom_kills": 0, **used},
        )
    )






