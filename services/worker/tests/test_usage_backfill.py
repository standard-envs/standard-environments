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


async def test_task_qa_terminal_execution_without_heartbeat_is_not_invented(
    sessions,
) -> None:
    """An execution name without activity cannot prove billable runtime."""
    session_id = uuid4()
    ended = SEPT + timedelta(minutes=17)
    execution = (
        "projects/review/locations/us-east1/jobs/ge-plugin-run/executions/current"
    )
    async with sessions() as session, session.begin():
        session.add(
            TaskQaSession(
                session_id=session_id,
                owner_id="dev-contributor",
                plugin_version="1.0.0",
                model="gpt-6-luna",
                generation=3,
                status="idle",
                created_at=SEPT,
                execution=execution,
                execution_ended_at=ended,
                heartbeat_at=None,
            )
        )

    count = await backfill(sessions, now=NOW, shape=SHAPE)

    assert count.task_qa == 0
    assert await _counts(sessions) == (0, 0)


@pytest.mark.parametrize("provider_started", [False, True])
async def test_stop_before_heartbeat_leaves_provider_close_authoritative(
    sessions, monkeypatch, provider_started
) -> None:
    """Stop cannot make a pre-run record outrank the provider's actual times."""
    from ge_api.routers import task_qa_sessions
    from ge_core.adapters.cloud_run_jobs import ExecutionState, _view
    from ge_core.metering.payer import Payer
    from ge_worker.metering import close_cloud_run, cloud_run_recorder

    now, session_id = datetime.now(UTC), uuid4()
    execution = (
        "projects/review/locations/us-east1/jobs/ge-plugin-run/executions/current"
    )
    key = f"task_qa:{session_id}:3"
    async with sessions() as session, session.begin():
        session.add(
            TaskQaSession(
                session_id=session_id,
                owner_id="dev-contributor",
                plugin_version="1.0.0",
                model="gpt-6-luna",
                generation=3,
                status="starting",
                created_at=now - timedelta(seconds=30),
                execution=execution,
                heartbeat_at=None,
            )
        )
    record = cloud_run_recorder(
        sessions,
        attempt_key=key,
        user_id="dev-contributor",
        feature="task_qa",
        subject_kind="task_qa_session",
        subject_id=str(session_id),
        clock=lambda: now - timedelta(seconds=20),
    )
    await record(SHAPE)
    pending = _view(execution, {})
    assert pending.state == ExecutionState.RUNNING and pending.start_time is None
    async with sessions() as session, session.begin():
        row = await session.get_one(TaskQaSession, session_id)

        async def lookup(*args, **kwargs):
            """Supply the authorized row to the real Stop handler."""
            return row

        monkeypatch.setattr(task_qa_sessions, "session_for", lookup)
        await task_qa_sessions.interrupt(session_id, None, session)
    async with sessions() as session:
        row = await session.get_one(TaskQaSession, session_id)
        assert row.status == "idle" and row.execution_ended_at is not None
        assert row.execution == execution and row.heartbeat_at is None
    count = await backfill(sessions, now=datetime.now(UTC), shape=SHAPE)
    assert count.task_qa == 0 and await _counts(sessions) == (1, 0)

    start = now - timedelta(seconds=10) if provider_started else None
    body = {
        "completionTime": (now + timedelta(seconds=1)).isoformat(),
        "cancelledCount": 1,
    }
    if start is not None:
        body["startTime"] = start.isoformat()

    class Jobs:
        """Return a production-parsed terminal Cloud Run execution."""

        async def get(self, name):
            """Provide the provider's start and completion evidence."""
            return _view(name, body)

    await close_cloud_run(sessions, Jobs(), key, execution)
    async with sessions() as session:
        close = await session.scalar(sa.select(ComputeUsageClose))
    assert close is not None and close.running_at == start
    assert close.execution_name == execution
    if provider_started:
        assert close.outcome == AttemptOutcome.CANCELLED
    else:
        assert (close.outcome, close.payer) == (
            AttemptOutcome.NEVER_STARTED,
            Payer.PLATFORM,
        )
    await backfill(sessions, now=datetime.now(UTC), shape=SHAPE)
    assert await _counts(sessions) == (1, 1)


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


@pytest.mark.parametrize("resumed", [False, True])
async def test_prelaunch_stop_does_not_backfill_a_compute_attempt(sessions, resumed):
    """A new or resumed generation stopped before launch has no compute to meter."""
    session_id = uuid4()
    now = datetime.now(UTC)
    async with sessions() as session:
        row = TaskQaSession(
            session_id=session_id,
            owner_id="dev-contributor",
            plugin_version="1.0.0",
            model="gpt-6-luna",
            generation=1 if resumed else 0,
            status="idle",
            created_at=now - timedelta(seconds=10),
            heartbeat_at=now - timedelta(seconds=2) if resumed else None,
            execution="projects/review/locations/us-east1/jobs/ge-plugin-run/executions/prior"
            if resumed
            else None,
        )
        session.add(row)
        await session.commit()
        row.generation += 1
        row.status, row.execution = "starting", None
        await session.commit()
        row.status = "idle"
        await session.commit()
        await session.refresh(row)
        assert row.execution_ended_at is not None
        assert row.execution is None and row.heartbeat_at is None
    await backfill(sessions, now=datetime.now(UTC), shape=SHAPE)
    assert await _counts(sessions) == (0, 0)


async def test_task_qa_backfill_uses_the_current_generation_launch_record(sessions):
    """A resumed runtime closes from its own launch, not the conversation's creation."""
    from ge_core.metering.pricing import CLOUD_RUN_LANE
    from ge_worker.metering import Launch, record_launch, task_qa_attempt_key

    session_id = uuid4()
    ended = datetime.now(UTC) - timedelta(seconds=2)
    started = ended - timedelta(seconds=30)
    key = task_qa_attempt_key(str(session_id), 3)
    async with sessions() as session, session.begin():
        session.add(
            TaskQaSession(
                session_id=session_id,
                owner_id="dev-contributor",
                plugin_version="1.0.0",
                model="gpt-6-luna",
                generation=3,
                status="idle",
                created_at=started - timedelta(days=1),
                heartbeat_at=started + timedelta(seconds=1),
                execution_ended_at=ended,
                execution="projects/review/locations/us-east1/jobs/ge-plugin-run/executions/current",
            )
        )
        await record_launch(
            session,
            Launch(
                attempt_key=key,
                user_id="dev-contributor",
                feature="task_qa",
                lane=CLOUD_RUN_LANE,
                subject_kind="task_qa_session",
                subject_id=str(session_id),
                machine_type=None,
                region="us-east1",
                provisioning_model="STANDARD",
                started_at=started,
                vcpus=Decimal(4),
                memory_mib=16384,
            ),
        )
        await record_launch(
            session,
            Launch(
                attempt_key=task_qa_attempt_key(str(session_id), 2),
                user_id="dev-contributor",
                feature="task_qa",
                lane=CLOUD_RUN_LANE,
                subject_kind="task_qa_session",
                subject_id=str(session_id),
                machine_type=None,
                region="us-east1",
                provisioning_model="STANDARD",
                started_at=started - timedelta(hours=1),
            ),
        )
    await backfill(sessions, now=datetime.now(UTC), shape=SHAPE)
    async with sessions() as session:
        attempt, close = (
            await session.execute(
                sa.select(ComputeUsageAttempt, ComputeUsageClose).join(
                    ComputeUsageClose
                )
            )
        ).one()
    assert attempt.started_at == started and attempt.source == UsageSource.LIVE
    assert (attempt.vcpus, attempt.memory_mib) == (Decimal(4), 16384)
    assert close.running_at == started and close.ended_at == ended
    assert "session_start" not in close.approximations


async def test_task_qa_start_lookup_is_bounded(sessions, isolated_engine):
    """Backfill reads recorded starts in bounded roundtrips and keeps their data."""
    import hashlib
    import time
    from uuid import UUID

    from ge_core.metering.pricing import CLOUD_RUN_LANE
    from ge_worker.metering import Launch, record_launch, task_qa_attempt_key
    from ge_worker.usage_backfill import backfill_task_qa

    async with sessions() as session, session.begin():
        for index in range(32):
            session_id = UUID(int=index + 1)
            started = SEPT + timedelta(minutes=index + 1)
            session.add(
                TaskQaSession(
                    session_id=session_id,
                    owner_id="dev-contributor",
                    plugin_version="1.0.0",
                    model="gpt-6-luna",
                    generation=3,
                    status="idle",
                    created_at=SEPT,
                    heartbeat_at=started + timedelta(minutes=1),
                    execution_ended_at=started + timedelta(minutes=2),
                    execution=f"executions/{index}",
                )
            )
            if index % 2 == 0:
                await record_launch(
                    session,
                    Launch(
                        attempt_key=task_qa_attempt_key(str(session_id), 3),
                        user_id="dev-contributor",
                        feature="task_qa",
                        lane=CLOUD_RUN_LANE,
                        subject_kind="task_qa_session",
                        subject_id=str(session_id),
                        machine_type=None,
                        region="us-east1",
                        provisioning_model="STANDARD",
                        started_at=started,
                    ),
                )

    statements = []

    def track(_conn, _cursor, statement, _parameters, _context, _executemany):
        """Record statements sent by the actual backfill transaction."""
        statements.append(statement)

    sa.event.listen(isolated_engine.sync_engine, "before_cursor_execute", track)
    runs = []
    try:
        for _ in range(3):
            async with sessions() as session:
                statements.clear()
                start = time.perf_counter()
                count = await backfill_task_qa(session, SEPT, SHAPE)
                elapsed = time.perf_counter() - start
                queries = list(statements)
                rows = (
                    await session.execute(
                        sa.select(
                            ComputeUsageAttempt.attempt_key,
                            ComputeUsageAttempt.user_id,
                            ComputeUsageAttempt.started_at,
                            ComputeUsageAttempt.source,
                            ComputeUsageAttempt.vcpus,
                            ComputeUsageAttempt.memory_mib,
                            ComputeUsageAttempt.approximations,
                            ComputeUsageClose.running_at,
                            ComputeUsageClose.ended_at,
                            ComputeUsageClose.outcome,
                            ComputeUsageClose.payer,
                            ComputeUsageClose.payer_rule_version,
                            ComputeUsageClose.approximations,
                        )
                        .join(ComputeUsageClose)
                        .order_by(ComputeUsageAttempt.attempt_key)
                    )
                ).all()
                assert len(rows) == 32
                for index, result in enumerate(rows):
                    expected_start = (
                        SEPT + timedelta(minutes=index + 1) if index % 2 == 0 else SEPT
                    )
                    assert result.started_at == result.running_at == expected_start
                    assert result.ended_at == SEPT + timedelta(minutes=index + 3)
                    assert result.user_id == "dev-contributor"
                digest = hashlib.sha256(repr(rows).encode()).hexdigest()
                lookups = sum(
                    statement.lstrip()
                    .lower()
                    .startswith("select compute_usage_attempts.started_at \nfrom ")
                    for statement in queries
                )
                runs.append((count, len(queries), lookups, digest))
                print(
                    f"backfill run: {elapsed:.6f}s sql={len(queries)} "
                    f"starts={lookups} digest={digest}"
                )
                await session.rollback()
    finally:
        sa.event.remove(isolated_engine.sync_engine, "before_cursor_execute", track)
    assert len(set(runs)) == 1
    assert runs[0][0] == 32
    assert runs[0][2] <= 1


@pytest.mark.parametrize("closed", [False, True])
async def test_terminal_time_does_not_create_or_lengthen_an_unlaunched_attempt(
    sessions, closed
):
    """A pre-:run usage record alone cannot turn a failed launch into runtime usage."""
    from ge_core.metering.pricing import CLOUD_RUN_LANE
    from ge_worker.metering import (
        Launch,
        record_close,
        record_launch,
        task_qa_attempt_key,
    )

    now, session_id = datetime.now(UTC), uuid4()
    key = task_qa_attempt_key(str(session_id), 1)
    async with sessions() as session, session.begin():
        session.add(
            TaskQaSession(
                session_id=session_id,
                owner_id="dev-contributor",
                plugin_version="1.0.0",
                model="gpt-6-luna",
                generation=1,
                status="starting",
                created_at=now,
            )
        )
        await record_launch(
            session,
            Launch(
                attempt_key=key,
                user_id="dev-contributor",
                feature="task_qa",
                lane=CLOUD_RUN_LANE,
                subject_kind="task_qa_session",
                subject_id=str(session_id),
                machine_type=None,
                region="us-east1",
                provisioning_model="STANDARD",
                started_at=now,
            ),
        )
    async with sessions() as session, session.begin():
        await session.execute(
            sa.update(TaskQaSession)
            .where(TaskQaSession.session_id == session_id)
            .values(status="failed")
        )
        if closed:
            await record_close(
                session,
                key,
                running_at=None,
                ended_at=now,
                outcome=AttemptOutcome.NEVER_STARTED,
            )
    await backfill(sessions, now=datetime.now(UTC), shape=SHAPE)
    assert await _counts(sessions) == (1, 1 if closed else 0)
    if closed:
        async with sessions() as session:
            close = await session.scalar(sa.select(ComputeUsageClose))
        assert close.running_at is None and close.ended_at == now
        assert close.outcome == AttemptOutcome.NEVER_STARTED


async def test_a_batch_plugin_launch_is_recorded_on_its_lane_with_its_machine(
    sessions,
) -> None:
    """A Batch plugin run is recorded on its lane with its machine and disk, so pricing
    reads it, under its Batch job id, so its bill lines match (PR 1773 review)."""
    from ge_core.adapters.cloud_run_jobs import JobShape
    from ge_worker.metering import cloud_run_recorder

    record = cloud_run_recorder(
        sessions,
        attempt_key="plugin_run:batch-1",
        user_id="dev-contributor",
        feature="plugin_run",
        subject_kind="analysis",
        subject_id="batch-1",
    )
    await record(
        JobShape(
            "ge-plugin-batch-1",
            "us-east1",
            None,
            None,
            lane="gcpbatch",
            machine_type="e2-standard-8",
            boot_disk_gib=100,
        )
    )
    async with sessions() as session:
        row = (
            await session.execute(
                sa.select(ComputeUsageAttempt).where(
                    ComputeUsageAttempt.attempt_key == "ge-plugin-batch-1"
                )
            )
        ).scalar_one()
    assert (row.lane, row.machine_type, row.boot_disk_gib) == (
        "gcpbatch",
        "e2-standard-8",
        100,
    )
    assert row.vcpus == 8 and row.memory_mib == 32768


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


async def test_a_batch_plugin_run_backfills_on_its_lane_under_its_job(sessions) -> None:
    """A Batch run missing its record is backfilled under its Batch job id, on the
    lane's current machine, never priced as Cloud Run (PR 1773 review)."""
    from ge_api.analysis_targets import AnalysisStatus, AnalysisTarget
    from ge_api.db.tables import Analysis

    async with sessions() as session, session.begin():
        session.add(
            Analysis(
                target_kind=AnalysisTarget.EVENT,
                producer="alert-triage@0.1.5",
                submitted_by="dev-contributor",
                status=AnalysisStatus.FAILED,
                started_at=SEPT,
                ended_at=SEPT + timedelta(minutes=30),
                execution="projects/p/locations/us-east1/jobs/ge-plugin-batch-abc",
            )
        )
    batch = JobShape(
        "", "us-east1", None, None, lane="gcpbatch", machine_type="e2-standard-4",
        boot_disk_gib=50,
    )  # fmt: skip

    await backfill(sessions, now=NOW, shape=SHAPE, batch=batch)

    async with sessions() as session:
        row = (await session.execute(sa.select(ComputeUsageAttempt))).scalar_one()
    assert (row.attempt_key, row.lane, row.machine_type, row.vcpus) == (
        "ge-plugin-batch-abc",
        "gcpbatch",
        "e2-standard-4",
        Decimal(4),
    )
    assert "current_lane_shape" in row.approximations
