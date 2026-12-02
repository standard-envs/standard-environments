"""The backfill rebuilds pre-metering compute as ordinary, flagged usage records."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker

from ge_api.db.tables import (
    ComputeBillLine,
    ComputeUsageAmount,
    ComputeUsageAttempt,
    ComputeUsageClose,
    JobProviderPhase,
    JobSubmission,
    TaskQaSession,
    User,
)
from ge_core.adapters.cloud_run_jobs import JobShape
from ge_core.metering.cost_classes import CostClass
from ge_core.metering.payer import AttemptOutcome
from ge_core.metering.usage import UsageSource
from ge_core.models.user import Role
from ge_core.ports.runner import RunStatus
from ge_worker.usage_allocate import allocate_usage
from ge_worker.usage_backfill import backfill

SEPT = datetime(2026, 9, 14, 16, tzinfo=UTC)
NOW = datetime(2026, 10, 18, tzinfo=UTC)
SHAPE = JobShape("ge-plugin-run", "us-east1", Decimal(2), 8192)


@pytest.fixture
async def sessions(isolated_engine):
    """Sessions on the isolated test database, with the contributor who ran things."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as session, session.begin():
        session.add(
            User(user_id="dev-contributor", role=Role.CONTRIBUTOR, is_active=True)
        )
    return factory


async def _september_job(sessions) -> JobSubmission:  # noqa: ANN001
    """A finished gcpbatch job whose phase rows predate their machine type column."""
    job_id = uuid4()
    async with sessions() as session, session.begin():
        job = JobSubmission(
            job_id=job_id,
            kind="harbor_run",
            status=RunStatus.SUCCEEDED,
            environment="gcpbatch",
            submitted_by="dev-contributor",
            harbor_job_config={"n_attempts": 1, "agents": [{"name": "nop"}]},
            max_attempts=3,
            sandbox_machine_type="n2-standard-4",
            sandbox_region="us-east1",
            submitted_at=SEPT,
            finished_at=SEPT + timedelta(minutes=40),
        )
        session.add(job)
        await session.flush()
        for phase, start, minutes in (("agent", 0, 25), ("grader", 26, 10)):
            session.add(
                JobProviderPhase(
                    job_id=job_id,
                    phase=phase,
                    provider="gcpbatch",
                    external_job_name=(
                        f"projects/p/locations/us-east1/jobs/ge-{job_id}-{phase}"
                    ),
                    state="SUCCEEDED",
                    created_at=SEPT + timedelta(minutes=start),
                    running_at=SEPT + timedelta(minutes=start + 1),
                    ended_at=SEPT + timedelta(minutes=start + 1 + minutes),
                )
            )
        return job


async def _counts(sessions) -> tuple[int, int]:  # noqa: ANN001
    """How many attempts and closes the books hold."""
    async with sessions() as session:
        attempts = await session.scalar(
            sa.select(sa.func.count(ComputeUsageAttempt.attempt_id))
        )
        closes = await session.scalar(
            sa.select(sa.func.count(ComputeUsageClose.attempt_id))
        )
    return int(attempts or 0), int(closes or 0)


















async def test_the_template_is_read_as_the_batch_worker_account(monkeypatch) -> None:
    """Production run, 2026-10-18: the VM's own account got `run.jobs.get` denied on
    `ge-plugin-run`; the shape is read as the account live plugin runs use."""
    from types import SimpleNamespace

    from ge_worker import usage_backfill

    seen: dict[str, object] = {}

    async def credentials(settings: object) -> str:
        """The impersonated Batch worker account."""
        return "batch-worker"

    class _Jobs:
        """The plugin job, answering its template shape."""

        async def shape(self) -> JobShape:
            """The recorded shape."""
            return SHAPE

    def jobs(worker: object, creds: object) -> _Jobs:
        """Note the credentials the job is called with."""
        seen["credentials"] = creds
        return _Jobs()

    monkeypatch.setattr(usage_backfill, "gcp_worker_credentials", credentials)
    monkeypatch.setattr(usage_backfill, "plugin_run_jobs", jobs)

    worker = SimpleNamespace(plugin_run_project="general-envs-poc-20260824")
    assert await usage_backfill.current_shape(worker, object()) == SHAPE
    assert seen == {"credentials": "batch-worker"}












@pytest.mark.parametrize(
    ("execution", "key"),
    [
        (
            "projects/p/locations/us-east1/jobs/ge-plugin-batch-abc",
            "ge-plugin-batch-abc",
        ),
        ("ge-plugin-batch-abc", "ge-plugin-batch-abc"),
        (
            "projects/p/locations/us-east1/jobs/ge-plugin-run/executions/x-1",
            "plugin_run:a1",
        ),
        (None, "plugin_run:a1"),
    ],
    ids=["batch-name", "batch-id", "cloud-run", "none"],
)
def test_a_batch_plugin_run_is_keyed_by_its_batch_job(execution, key) -> None:
    """Batch labels its VM `batch-job-id` with the job's id, which bill lines match on,
    as a trial's are; a Cloud Run execution keeps its run's key (PR 1773 review)."""
    from ge_worker.metering import plugin_run_attempt_key

    assert plugin_run_attempt_key("a1", execution) == key


