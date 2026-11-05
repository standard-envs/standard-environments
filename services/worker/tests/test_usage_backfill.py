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


async def test_a_september_job_gives_one_attempt_per_phase(sessions) -> None:
    """Two phase rows are two attempts under the live Batch job keys, flagged as
    sized from the job's machine type."""
    job = await _september_job(sessions)

    count = await backfill(sessions, now=NOW, shape=SHAPE)

    assert count.phases == 2
    async with sessions() as session:
        rows = (
            (
                await session.execute(
                    sa.select(ComputeUsageAttempt, ComputeUsageClose)
                    .join(ComputeUsageClose)
                    .order_by(ComputeUsageAttempt.started_at)
                )
            )
            .tuples()
            .all()
        )
    assert [a.attempt_key for a, _ in rows] == [
        f"ge-{job.job_id}-agent",
        f"ge-{job.job_id}-grader",
    ]
    attempt, close = rows[0]
    assert (attempt.source, attempt.region, attempt.vcpus) == (
        UsageSource.BACKFILL,
        "us-east1",
        Decimal(4),
    )
    assert "job_machine_type" in attempt.approximations
    assert (close.outcome, close.ended_at - close.running_at) == (
        AttemptOutcome.COMPLETED,
        timedelta(minutes=25),
    )


@pytest.mark.parametrize("terminal", [False, True])
async def test_a_task_qa_session_closes_at_its_terminal_time_or_legacy_heartbeat(
    sessions, terminal
) -> None:
    """Terminal evidence replaces sparse activity; legacy rows retain their fallback."""
    session_id = uuid4()
    async with sessions() as session, session.begin():
        session.add(
            TaskQaSession(
                session_id=session_id,
                owner_id="dev-contributor",
                plugin_version="1.0.0",
                model="gpt-6-luna",
                generation=3,
                created_at=SEPT,
                heartbeat_at=SEPT + timedelta(minutes=12),
                execution_ended_at=SEPT + timedelta(minutes=17) if terminal else None,
            )
        )

    await backfill(sessions, now=NOW, shape=SHAPE)

    async with sessions() as session:
        attempt, close = (
            await session.execute(
                sa.select(ComputeUsageAttempt, ComputeUsageClose).join(
                    ComputeUsageClose
                )
            )
        ).one()
    assert attempt.attempt_key == f"task_qa:{session_id}:3"
    assert close.ended_at == SEPT + timedelta(minutes=17 if terminal else 12)
    assert {
        "session_terminal_close" if terminal else "heartbeat_close",
        "current_template_shape",
    } <= set(close.approximations)
    assert (attempt.vcpus, attempt.memory_mib) == (Decimal(2), 8192)


async def test_a_rerun_writes_no_new_rows(sessions) -> None:
    """The live keys make the backfill idempotent."""
    await _september_job(sessions)
    await backfill(sessions, now=NOW, shape=SHAPE)
    first = await _counts(sessions)

    await backfill(sessions, now=NOW, shape=SHAPE)

    assert await _counts(sessions) == first == (2, 2)


async def test_a_deleted_jobs_lines_stay_unattributed(sessions) -> None:
    """A labelled line whose job is gone before rollout gets no billed amount."""
    await _september_job(sessions)
    async with sessions() as session, session.begin():
        session.add(
            ComputeBillLine(
                line_key="gone",
                usage_date=date(2026, 9, 14),
                invoice_month="2026-09",
                booked_month="2026-09",
                service="Compute Engine",
                sku="N2 Instance Core running in Americas",
                sku_id="BB77-5FDA-69D9",
                region="us-east1",
                resource_name="vm",
                batch_job_id=f"ge-{uuid4()}-agent",
                ge_job_id=str(uuid4()),
                ge_phase="agent",
                usage_amount=Decimal(1),
                usage_unit="hour",
                cost_micros=420_000,
                credits_micros=0,
                cost_class=CostClass.RUN_COMPUTE,
                cost_class_version="v",
                exported_at=SEPT,
                import_run_id=uuid4(),
            )
        )

    await backfill(sessions, now=NOW, shape=SHAPE)
    await allocate_usage(sessions, now=NOW)

    async with sessions() as session:
        billed = await session.scalar(
            sa.select(sa.func.count(ComputeUsageAmount.amount_id)).where(
                ComputeUsageAmount.bill_line_id.is_not(None)
            )
        )
    assert billed == 0


async def test_a_live_task_qa_generation_is_left_for_its_own_close(sessions) -> None:
    """PR 1049 review: a generation still starting or running is not closed at its
    heartbeat, since the append-only close would keep that truncated end for good."""
    async with sessions() as session, session.begin():
        for status in ("starting", "running"):
            session.add(
                TaskQaSession(
                    session_id=uuid4(),
                    owner_id="dev-contributor",
                    plugin_version="1.0.0",
                    model="gpt-6-luna",
                    generation=1,
                    status=status,
                    created_at=SEPT,
                    heartbeat_at=SEPT + timedelta(minutes=3),
                )
            )

    await backfill(sessions, now=NOW, shape=SHAPE)

    async with sessions() as session:
        closes = await session.scalar(
            sa.select(sa.func.count(ComputeUsageClose.attempt_id))
        )
    assert closes == 0


async def test_a_failed_task_qa_generation_backfills_as_failed(sessions) -> None:
    """PR 1049 review: a session that failed is closed as failed, never completed."""
    async with sessions() as session, session.begin():
        session.add(
            TaskQaSession(
                session_id=uuid4(),
                owner_id="dev-contributor",
                plugin_version="1.0.0",
                model="gpt-6-luna",
                generation=1,
                status="failed",
                created_at=SEPT,
                heartbeat_at=SEPT + timedelta(minutes=5),
            )
        )

    await backfill(sessions, now=NOW, shape=SHAPE)

    async with sessions() as session:
        close = await session.scalar(sa.select(ComputeUsageClose))
    assert close is not None and close.outcome is AttemptOutcome.FAILED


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
