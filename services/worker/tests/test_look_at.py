"""A row's `look_at` is its outbox: other writers set it, owners do not, and one
dispatcher pass wakes due rows and clears only the look it delivered."""

from __future__ import annotations

import asyncio
import shutil
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from temporalio.service import RPCError, RPCStatusCode
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker
from test_plugin_run_workflow import FakeRun

from ge_api.db.background import drain_beside
from ge_api.db.session import set_dispatcher_waker
from ge_api.db.tables import Analysis, JobSubmission, RunGroupJob, User
from ge_api.db.tables.task_qa import TaskQaSession
from ge_api.services.jobs import request_job_cancellation
from ge_core.adapters.cloud_run_jobs import ExecutionState
from ge_core.config import TemporalSettings
from ge_core.ports.identity import Role
from ge_core.ports.runner import RunStatus
from ge_worker import activities as activities_module
from ge_worker import plugin_runs as plugin_run_activities_module
from ge_worker.activities import JobActivities
from ge_worker.plugin_runs import PluginRunActivities, plugin_run_workflow_id
from ge_worker.workflows.plugin_run import PluginRunWorkflow

DEPLOYMENT = "look-test"
CONTROL_QUEUE = "ge-control-test"


async def _row(
    sessions: async_sessionmaker,
    *,
    status: RunStatus = RunStatus.PENDING,
    wait_reason: str | None = "capacity",
    run_id: str | None = "run-1",
    look_at: datetime | None = None,
    due_at: datetime | None = None,
) -> UUID:
    """A docker job row as the API submits it, owned by workflow *run_id*."""
    job_id = uuid4()
    async with sessions() as session:
        session.add(
            JobSubmission(
                job_id=job_id,
                kind="harbor_run",
                status=status,
                environment="docker",
                harbor_job_config={"n_attempts": 1, "agents": [{"name": "nop"}]},
                max_attempts=3,
                deployment=DEPLOYMENT,
                workflow_run_id=run_id,
                wait_reason=wait_reason,
                look_at=look_at,
                due_at=due_at,
            )
        )
        await session.commit()
    return job_id


async def _look(sessions: async_sessionmaker, job_id: UUID) -> datetime | None:
    """The row's committed `look_at`."""
    async with sessions() as session:
        return await session.scalar(
            sa.select(JobSubmission.look_at).where(JobSubmission.job_id == job_id)
        )


async def _db_now(sessions: async_sessionmaker) -> datetime:
    """Read the database clock, the one the due pass compares against."""
    async with sessions() as session:
        now = await session.scalar(sa.select(sa.func.clock_timestamp()))
    assert now is not None
    return now


async def _due(sessions: async_sessionmaker, job_id: UUID) -> datetime | None:
    """The row's committed `due_at`."""
    async with sessions() as session:
        return await session.scalar(
            sa.select(JobSubmission.due_at).where(JobSubmission.job_id == job_id)
        )


def _owner(sessions: async_sessionmaker):
    """A `JobService` whose owned steps write through *sessions*."""
    from ge_worker.service import JobService

    service = JobService.__new__(JobService)
    service._sessionmaker = sessions
    return service


class _Handle:
    """The workflow handle `_Client` returns, which records signals."""

    def __init__(self, client: _Client, workflow_id: str) -> None:
        """Bind the handle to its client and workflow."""
        self._client = client
        self._workflow_id = workflow_id

    async def signal(self, name: str) -> None:
        """Record the wake, or fail as the client's script says."""
        await self._client.on_signal(self._workflow_id)
        self._client.signals.append(self._workflow_id)


class _Client:
    """Temporal's client as `JobActivities` uses it: one handle per workflow id."""

    def __init__(self) -> None:
        """Start with no signals and nothing scripted."""
        self.signals: list[str] = []
        self.failures: dict[str, int] = {}
        self.during: dict[str, Any] = {}
        self.listed: list[str] = []
        self.queries: list[str] = []

    async def list_workflows(self, query: str) -> AsyncIterator[SimpleNamespace]:
        """The scripted open workflows, as visibility returns them."""
        self.queries.append(query)
        for workflow_id in self.listed:
            yield SimpleNamespace(id=workflow_id)

    def get_workflow_handle(self, workflow_id: str) -> _Handle:
        """A handle that reports back to this client."""
        return _Handle(self, workflow_id)

    async def on_signal(self, workflow_id: str) -> None:
        """Fail the first `failures[id]` signals, then run any `during` callback."""
        if self.failures.get(workflow_id, 0):
            self.failures[workflow_id] -= 1
            raise RPCError("unavailable", RPCStatusCode.UNAVAILABLE, b"")
        if (callback := self.during.pop(workflow_id, None)) is not None:
            await callback()


def _activities(sessions: async_sessionmaker, client: _Client) -> JobActivities:
    """`JobActivities` over *sessions* and the fake *client*."""
    service = SimpleNamespace(sessionmaker=sessions, deployment=DEPLOYMENT)
    temporal = SimpleNamespace(control_task_queue=CONTROL_QUEUE)
    return JobActivities(service, client, temporal, host_queue=None)  # type: ignore[arg-type]


@pytest.fixture
def sessions(isolated_engine: AsyncEngine) -> async_sessionmaker:
    """Sessions on the isolated test database."""
    return async_sessionmaker(isolated_engine, expire_on_commit=False)


async def test_a_bulk_wait_reason_update_sets_a_look_on_every_row(sessions) -> None:
    """Written the way `_invalidate_runner_preparations` writes it: one UPDATE."""
    rows = [await _row(sessions) for _ in range(3)]
    async with sessions() as session:
        await session.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id.in_(rows))
            .values(wait_reason="runner_image", runner_image_workflow_id=None)
        )
        await session.commit()
    assert all([await _look(sessions, job_id) for job_id in rows])


async def test_an_unrelated_column_change_sets_no_look(sessions) -> None:
    """A column the next step does not read sets no look."""
    job_id = await _row(sessions)
    async with sessions() as session:
        await session.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id == job_id)
            .values(runner_image_error="registry slow")
        )
        await session.commit()
    assert await _look(sessions, job_id) is None


@pytest.mark.parametrize("before", [None, datetime(2030, 1, 1, tzinfo=UTC)])
async def test_the_owning_step_sets_no_look_and_another_writer_does(
    sessions, before
) -> None:
    """`mark_waiting` moves `wait_reason` in its owned session and leaves the look as
    it was; the same move by another writer sets it."""
    owned = await _row(sessions, wait_reason=None, look_at=before)
    await _owner(sessions).mark_waiting(owned, "run-1")
    async with sessions() as session:
        row = await session.get(JobSubmission, owned)
        assert row is not None
        assert row.wait_reason == "capacity"
        assert row.look_at == before

    other = await _row(sessions, wait_reason=None, look_at=before)
    async with sessions() as session:
        await session.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id == other)
            .values(wait_reason="capacity")
        )
        await session.commit()
    looked = await _look(sessions, other)
    assert looked is not None and looked != before


@asynccontextmanager
async def _passes() -> AsyncIterator[list[str]]:
    """The dispatcher passes asked for inside the block, drained before it ends."""
    asked: list[str] = []

    async def waker() -> None:
        """Record one dispatcher pass."""
        asked.append("pass")

    set_dispatcher_waker(waker)
    try:
        yield asked
        await drain_beside()
    finally:
        set_dispatcher_waker(None)


async def test_mark_waiting_asks_for_a_dispatcher_pass(sessions) -> None:
    """The commit that makes a bound row admissible asks for a dispatcher pass, as the
    bind before it does, so a pass that ran in between cannot strand the row."""
    service = _owner(sessions)
    service._services = SimpleNamespace(settings=SimpleNamespace(deployment=DEPLOYMENT))
    job_id = await _row(sessions, wait_reason=None, run_id=None)
    async with _passes() as asked:
        assert await service.bind(job_id, "run-1")
        await drain_beside()
        # The control: bind's own wake shows the recorder sees real commits, so a bind
        # that stops waking fails here and not as a mark_waiting miss.
        assert asked == ["pass"]
        asked.clear()
        await service.mark_waiting(job_id, "run-1")
        await drain_beside()
    async with sessions() as session:
        row = await session.get(JobSubmission, job_id)
        assert row is not None and row.wait_reason == "capacity"
    assert asked == ["pass"]


@pytest.mark.parametrize(
    ("status", "wait_reason"),
    [(RunStatus.PENDING, "capacity"), (RunStatus.RUNNING, None)],
)
async def test_mark_waiting_asks_for_no_pass_when_it_admits_nothing(
    sessions, status, wait_reason
) -> None:
    """A row already admissible, or no longer pending, gains nothing from the step, so
    its commit asks for no pass."""
    job_id = await _row(sessions, status=status, wait_reason=wait_reason)
    async with _passes() as asked:
        await _owner(sessions).mark_waiting(job_id, "run-1")
    assert asked == []


async def test_a_cancel_request_sets_a_look_and_the_pass_wakes_it(sessions) -> None:
    """A cancel sets a look through the trigger, and one pass delivers it."""
    job_id = await _row(sessions)
    async with sessions() as session:
        row = await session.get(JobSubmission, job_id)
        assert row is not None
        await request_job_cancellation(session, row)
        await session.commit()
    client = _Client()
    await _activities(sessions, client).wake_due()
    assert client.signals == [f"job-{job_id}"]
    assert await _look(sessions, job_id) is None


async def test_a_failed_wake_keeps_the_look_and_the_next_pass_clears_it(
    sessions,
) -> None:
    """A failed signal keeps the look, and the next pass delivers and clears it."""
    job_id = await _row(sessions, look_at=datetime.now(UTC) - timedelta(seconds=1))
    client = _Client()
    client.failures[f"job-{job_id}"] = 1
    activities = _activities(sessions, client)

    await activities.wake_due()
    assert await _look(sessions, job_id) is not None
    await activities.wake_due()
    assert client.signals == [f"job-{job_id}"]
    assert await _look(sessions, job_id) is None


@pytest.mark.parametrize("action", ["pause", "resume", "cancel", "cancel-durable"])
async def test_group_control_is_recovered_by_a_dispatcher_wake(
    sessions, monkeypatch, action
) -> None:
    """A failed wake is recoverable and acknowledgement prevents a second wake."""
    from test_run_group_concurrency import _seed_capped_group

    from ge_api.db import session as db_session
    from ge_api.db.tables import RunGroup, RunnerHandle
    from ge_api.services.run_groups import (
        cancel_run_group,
        operator_cancel_run_group,
        pause_run_group,
        resume_run_group,
    )
    from ge_core.gcp_batch.handle import GcpBatchHandle, PhaseRecord
    from ge_core.gcp_batch.manifest import BatchPhase
    from ge_core.ports.identity import Principal

    cancel = action.startswith("cancel")
    owner = "group-control-owner"
    committed_wake = asyncio.Event()

    async def wake_dispatcher() -> None:
        """Record delivery of the transaction's dispatcher wake."""
        committed_wake.set()

    now = datetime.now(UTC)
    deadline = now + timedelta(days=1)
    async with sessions() as session:
        session.add(User(user_id=owner, role=Role.CONTRIBUTOR))
        await session.flush()
        group_id, (job,) = await _seed_capped_group(
            session, submitted_by=owner, max_concurrency=None, count=1
        )
        group = await session.get_one(RunGroup, group_id)
        job.status, job.deployment, job.workflow_run_id = (
            RunStatus.RUNNING,
            DEPLOYMENT,
            "run-1",
        )
        typed = GcpBatchHandle(
            job_id=job.job_id,
            project="p",
            region="r",
            bucket="b",
            agent=PhaseRecord(job_name="batch-agent", state="SCHEDULED"),
        )
        if action == "resume":
            group.paused_at = now
            typed.user_paused_at = now
            typed.agent = PhaseRecord()
        job.external_ref, job.due_at = typed.model_dump_json(), deadline
        if cancel:
            typed.phase = BatchPhase.GRADER
            typed.grader = PhaseRecord(job_name="batch-grader", state="SCHEDULED")
            if action == "cancel-durable":
                session.add(
                    RunnerHandle(
                        job_id=job.job_id,
                        provider="gcpbatch",
                        handle=typed.model_dump_json(),
                    )
                )
            else:
                job.external_ref = typed.model_dump_json()
        await session.commit()
        await session.refresh(job)
        job.look_at = None
        await session.commit()

        monkeypatch.setattr(db_session, "_waker", wake_dispatcher)
        controls = {
            "pause": pause_run_group,
            "resume": resume_run_group,
            "cancel": cancel_run_group,
            "cancel-durable": cancel_run_group,
        }
        read = await controls[action](
            session, group_id, Principal(user_id=owner, role=Role.CONTRIBUTOR)
        )
        await asyncio.wait_for(committed_wake.wait(), timeout=5)
        if cancel:
            await session.refresh(job)
            assert job.cancel_requested_at is None

    async def no_admissions() -> list[UUID]:
        """Give the dispatcher pass no new jobs to admit."""
        return []

    client = _Client()
    signals = _activities(sessions, client)
    signals._service.admit = no_admissions
    await signals.wake_due()
    assert client.signals == []
    target = f"job-{job.job_id}"
    client.failures[target] = 1
    assert await signals.admit() == 0
    assert await signals.admit() == 1

    async with _owner(sessions)._owned_session(job.job_id, "run-1") as session:
        row = await session.get_one(JobSubmission, job.job_id)
        if cancel:
            typed.grader_cancel_job_name = "batch-grader"
            typed.grader_cancel_sent = True
        else:
            typed.observed_group_pause_at = read.paused_at
            typed.user_paused_at = None
        if action == "cancel-durable":
            stored = await session.get_one(RunnerHandle, job.job_id)
            stored.handle = typed.model_dump_json()
        else:
            row.external_ref = typed.model_dump_json()
        await session.commit()
    assert await signals.admit() == 0
    assert client.signals == [target]
    assert await _look(sessions, job.job_id) is None
    assert await _due(sessions, job.job_id) == deadline
    if cancel:
        async with sessions() as session:
            await operator_cancel_run_group(
                session, group_id, Principal(user_id=owner, role=Role.ADMIN)
            )
            row = await session.get_one(JobSubmission, job.job_id)
            assert row.cancel_requested_at is not None


async def test_a_grader_cancel_checkpoint_records_its_original_group_request(sessions):
    """Keep a grader eligible for cancelled-group Retry after a late stop."""
    from ge_core.ports.runner import RunHandle

    job_id = await _row(sessions, status=RunStatus.RUNNING)
    request_at = datetime.now(UTC) - timedelta(minutes=1)
    output = f"cas:agent-output:{job_id}"
    service = _owner(sessions)
    async with service._owned_session(job_id, "run-1") as session:
        job = await session.get_one(JobSubmission, job_id)
        await service._commit_terminal_proof(
            session,
            job,
            RunHandle(
                job_id=job_id,
                status=RunStatus.CANCELLED,
                group_cancelled_at=request_at,
                retained_output_ref=output,
            ),
        )
    async with sessions() as session:
        job = await session.get_one(JobSubmission, job_id)
        assert job.cancel_requested_at == request_at
        assert job.retained_output_ref == output
        assert job.terminal_status is RunStatus.CANCELLED


@pytest.mark.parametrize("action", ["pause", "resume", "cancel-durable"])
async def test_group_control_dispatch_pages_past_failed_wake(
    sessions, monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    """Close each page's read before signaling and continue past a failed wake."""
    from test_run_group_concurrency import _seed_capped_group

    from ge_api.db.tables import RunGroup, RunnerHandle
    from ge_core.gcp_batch.handle import GcpBatchHandle, PhaseRecord
    from ge_core.gcp_batch.manifest import BatchPhase

    monkeypatch.setattr(activities_module, "_PASS_LIMIT", 2)
    owner = "group-control-page-owner"
    now = datetime.now(UTC)
    async with sessions() as session:
        session.add(User(user_id=owner, role=Role.CONTRIBUTOR))
        await session.flush()
        group_id, jobs = await _seed_capped_group(
            session, submitted_by=owner, max_concurrency=None, count=5
        )
        group = await session.get_one(RunGroup, group_id)
        group.paused_at = now if action == "pause" else None
        job_ids = sorted(job.job_id for job in jobs)
        for job in jobs:
            job.status = RunStatus.RUNNING
            job.deployment = DEPLOYMENT
            job.workflow_run_id = "run-1"
            typed = GcpBatchHandle(
                job_id=job.job_id,
                project="p",
                region="r",
                bucket="b",
                user_paused_at=now if action == "resume" else None,
                agent=(
                    PhaseRecord()
                    if action == "resume"
                    else PhaseRecord(job_name="batch-agent", state="SCHEDULED")
                ),
            )
            job.external_ref = typed.model_dump_json()
            if action == "cancel-durable":
                job.batch_grader_cancel_requested_at = now
                typed.phase = BatchPhase.GRADER
                typed.grader = PhaseRecord(job_name="batch-grader", state="SCHEDULED")
                session.add(
                    RunnerHandle(
                        job_id=job.job_id,
                        provider="gcpbatch",
                        handle=typed.model_dump_json(),
                    )
                )
        await session.commit()

    client = _Client()
    client.failures[f"job-{job_ids[0]}"] = 1
    activities = _activities(sessions, client)
    signal = activities._signal
    pages: list[list[UUID]] = []
    closed_reads = 0

    @asynccontextmanager
    async def read_page() -> AsyncIterator[AsyncSession]:
        """Count the read only after its real database session exits."""
        nonlocal closed_reads
        async with sessions() as session:
            yield session
        closed_reads += 1

    async def record_page(rows):
        """Record the delivered batch and send its real workflow wakes."""
        assert closed_reads == len(pages) + 1
        pages.append([job_id for job_id, _ in rows])
        return await signal(rows)

    monkeypatch.setattr(activities._service, "sessionmaker", read_page)
    monkeypatch.setattr(activities, "_signal", record_page)
    assert await activities._wake_group_controls() == 4
    assert pages == [job_ids[:2], job_ids[2:4], job_ids[4:]]
    assert sorted(client.signals) == [f"job-{job_id}" for job_id in job_ids[1:]]


async def test_a_look_moved_later_during_the_wake_keeps_its_new_value(
    sessions,
) -> None:
    """A look another writer moves during the wake survives the clear."""
    job_id = await _row(sessions, look_at=datetime.now(UTC) - timedelta(seconds=1))
    later = datetime.now(UTC) + timedelta(minutes=5)

    async def defer() -> None:
        """Move the look later, as another writer would during the signal."""
        async with sessions() as session:
            await session.execute(
                sa.update(JobSubmission)
                .where(JobSubmission.job_id == job_id)
                .values(look_at=later)
            )
            await session.commit()

    client = _Client()
    client.during[f"job-{job_id}"] = defer
    await _activities(sessions, client).wake_due()
    assert await _look(sessions, job_id) == later


async def test_the_pass_returns_seconds_to_the_next_future_look(sessions) -> None:
    """A due row that keeps failing never shortens the sleep; a future look does."""
    failing = await _row(sessions, look_at=datetime.now(UTC) - timedelta(seconds=1))
    client = _Client()
    client.failures[f"job-{failing}"] = 10
    activities = _activities(sessions, client)
    assert await activities.wake_due() is None

    stamped = await _db_now(sessions) + timedelta(seconds=7)
    await _row(sessions, look_at=stamped)
    before = await _db_now(sessions)
    wait = await activities.wake_due()
    after = await _db_now(sessions)
    assert wait is not None and wait > 0
    assert (
        (stamped - after).total_seconds() <= wait <= (stamped - before).total_seconds()
    )


async def test_a_look_that_falls_due_during_the_pass_is_still_reported(
    sessions, monkeypatch
) -> None:
    """A look due between the due scan and the future read is reported at zero, so
    the dispatcher looks again instead of sleeping with nothing to wake it."""
    job_id = await _row(sessions)
    activities = _activities(sessions, _Client())
    wake_rows = activities._wake_rows
    slowed = False

    async def slow(rows, *args, **kwargs):
        """After the empty due scan, stamp a look 0.2 s ahead and let it pass."""
        nonlocal slowed
        if not rows and not slowed:
            slowed = True
            # Stamp the look after the due scan so setup time cannot consume the
            # interval before it falls due.
            async with sessions() as session:
                await session.execute(
                    sa.update(JobSubmission)
                    .where(JobSubmission.job_id == job_id)
                    .values(look_at=sa.func.clock_timestamp() + timedelta(seconds=0.2))
                )
                await session.commit()
            await asyncio.sleep(0.5)
        return await wake_rows(rows, *args, **kwargs)

    monkeypatch.setattr(activities, "_wake_rows", slow)
    assert await activities.wake_due() == 0.0


async def test_unowned_and_finished_rows_are_not_woken(sessions) -> None:
    """A row with no workflow or a finished status is never signalled."""
    due = datetime.now(UTC) - timedelta(seconds=1)
    await _row(sessions, run_id=None, look_at=due)
    await _row(sessions, status=RunStatus.SUCCEEDED, look_at=due)
    client = _Client()
    await _activities(sessions, client).wake_due()
    assert client.signals == []


async def test_an_owner_due_time_wakes_its_row_when_due_and_is_cleared(
    sessions,
) -> None:
    """A due time that has passed wakes its row and is cleared."""
    job_id = await _row(sessions, due_at=datetime.now(UTC) - timedelta(seconds=1))
    client = _Client()
    await _activities(sessions, client).wake_due()
    assert client.signals == [f"job-{job_id}"]
    assert await _due(sessions, job_id) is None


async def test_an_owner_due_time_written_during_a_wake_survives_the_clear(
    sessions,
) -> None:
    """The woken workflow arms its next due time before the waker clears what it
    delivered; the waker must clear only the look it saw, never the new due time."""
    from ge_worker.workflows.payloads import JobLook

    job_id = await _row(sessions, look_at=datetime.now(UTC) - timedelta(seconds=1))

    async def arm() -> None:
        """Arm a new due time, as the owner would during the signal."""
        await _owner(sessions).look_later(
            JobLook(job_id=str(job_id), run_id="run-1", after_seconds=90)
        )

    client = _Client()
    client.during[f"job-{job_id}"] = arm
    await _activities(sessions, client).wake_due()
    assert await _look(sessions, job_id) is None
    due = await _due(sessions, job_id)
    assert due is not None and due > datetime.now(UTC) + timedelta(seconds=80)


async def test_a_future_due_time_is_not_woken_and_is_reported(sessions) -> None:
    """A future due time wakes nothing and comes back as the next wait."""
    stamped = await _db_now(sessions) + timedelta(seconds=7)
    job_id = await _row(sessions, due_at=stamped)
    client = _Client()
    before = await _db_now(sessions)
    wait = await _activities(sessions, client).wake_due()
    after = await _db_now(sessions)
    assert client.signals == []
    assert wait is not None and wait > 0
    assert (
        (stamped - after).total_seconds() <= wait <= (stamped - before).total_seconds()
    )
    assert await _due(sessions, job_id) is not None


async def test_the_owner_arms_its_backoff_at_available_at(sessions) -> None:
    """The owner's look lands on the row's `available_at`."""
    from ge_worker.workflows.payloads import JobLook

    later = datetime.now(UTC) + timedelta(seconds=90)
    job_id = await _row(sessions)
    async with sessions() as session:
        await session.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id == job_id)
            .values(available_at=later)
        )
        await session.commit()
    await _owner(sessions).look_later(
        JobLook(job_id=str(job_id), run_id="run-1", until_available=True)
    )
    assert await _due(sessions, job_id) == later


async def test_one_pass_drains_every_due_row_past_a_full_page(
    sessions, monkeypatch
) -> None:
    """A burst bigger than a page waits for no later pass."""
    monkeypatch.setattr(activities_module, "_PASS_LIMIT", 2)
    due = datetime.now(UTC) - timedelta(seconds=1)
    ids = [await _row(sessions, look_at=due) for _ in range(5)]
    client = _Client()
    await _activities(sessions, client).wake_due()
    assert sorted(client.signals) == sorted(f"job-{job_id}" for job_id in ids)


async def test_a_wake_that_keeps_failing_ends_the_pass_and_keeps_its_look(
    sessions, monkeypatch
) -> None:
    """Paging by key tries each row once, so a failing row cannot spin the pass."""
    monkeypatch.setattr(activities_module, "_PASS_LIMIT", 1)
    due = datetime.now(UTC) - timedelta(seconds=1)
    first, second = sorted([await _row(sessions, look_at=due) for _ in range(2)])
    client = _Client()
    client.failures[f"job-{first}"] = 3
    await _activities(sessions, client).wake_due()
    assert client.signals == [f"job-{second}"]
    assert await _look(sessions, first) is not None


async def test_a_row_another_transaction_holds_stalls_no_pass(sessions) -> None:
    """A row locked by a job's open transaction keeps its look for the next pass, and
    the pass clears every other row without waiting on that transaction."""
    due = datetime.now(UTC) - timedelta(seconds=1)
    held, free = [await _row(sessions, look_at=due) for _ in range(2)]
    activities = _activities(sessions, _Client())
    async with sessions() as holder:
        await holder.execute(
            sa.select(JobSubmission)
            .where(JobSubmission.job_id == held)
            .with_for_update()
        )
        await asyncio.wait_for(activities.wake_due(), 10)
        assert await _look(sessions, free) is None
        assert await _look(sessions, held) is not None
        await holder.rollback()
    await activities.wake_due()
    assert await _look(sessions, held) is None


async def test_a_row_only_referenced_by_a_child_insert_is_cleared(sessions) -> None:
    """A child insert holds FOR KEY SHARE on its job, which a `look_at` UPDATE never
    waited on, so the pass neither skips that row nor blocks that insert."""
    due = datetime.now(UTC) - timedelta(seconds=1)
    job_id = await _row(sessions, look_at=due)
    activities = _activities(sessions, _Client())
    async with sessions() as holder:
        await holder.execute(
            sa.select(JobSubmission)
            .where(JobSubmission.job_id == job_id)
            .with_for_update(read=True, key_share=True)
        )
        await asyncio.wait_for(activities.wake_due(), 10)
        assert await _look(sessions, job_id) is None
        await holder.rollback()


async def test_an_open_workflow_whose_row_was_deleted_is_woken(sessions) -> None:
    """A delete sends no event, and a cascade leaves no tombstone: the sweep finds the
    open workflow with no row, and leaves a workflow whose row stands."""
    async with sessions() as session, session.begin():
        session.add(User(user_id="qa-owner", role=Role.CONTRIBUTOR, is_active=True))
        await session.flush()
        kept = TaskQaSession(owner_id="qa-owner", plugin_version="1", model="m")
        session.add(kept)
    run, conversation = uuid4(), uuid4()
    client = _Client()
    client.listed = [
        f"task-qa/{kept.session_id}/1",
        f"plugin-run/{run}",
        f"task-qa/{conversation}/2",
    ]

    assert await _activities(sessions, client).wake_deleted_rows() == 2
    assert client.signals == [f"plugin-run/{run}", f"task-qa/{conversation}/2"]
    assert f"TaskQueue = '{CONTROL_QUEUE}'" in client.queries[0]


async def test_deleted_row_notice_ends_exact_workflow(sessions, monkeypatch) -> None:
    """One reconcile pass finishes a deleted workflow after its direct wake fails."""
    from test_run_group_concurrency import _seed_capped_group

    analysis_id = uuid4()
    owner = "deleted-row-notice-owner"
    async with sessions() as session:
        session.add(User(user_id=owner, role=Role.CONTRIBUTOR))
        await session.flush()
        _group_id, (job,) = await _seed_capped_group(
            session, submitted_by=owner, max_concurrency=None, count=1
        )
        group_id = await session.scalar(
            sa.select(RunGroupJob.group_id).where(RunGroupJob.job_id == job.job_id)
        )
        assert group_id is not None
        session.add(
            Analysis(
                analysis_id=analysis_id,
                target_kind="run_group",
                group_id=group_id,
                producer="run-analysis@0.4.0",
                agent="codex",
                status="queued",
                deployment=DEPLOYMENT,
            )
        )
        await session.commit()
    monkeypatch.setattr(
        plugin_run_activities_module,
        "parties_active",
        AsyncMock(return_value=True),
    )

    class Jobs:
        """Keep the execution live until the deleted row tells the workflow to stop."""

        def __init__(self) -> None:
            """Track activity reads and stops."""
            self.reads = 0
            self.first_read = asyncio.Event()
            self.cancelled: list[str] = []

        async def get(self, execution: str) -> SimpleNamespace:
            """Report a running execution to the owning activity."""
            self.reads += 1
            self.first_read.set()
            return SimpleNamespace(state=ExecutionState.RUNNING, message=None)

        async def cancel(self, execution: str) -> None:
            """Record the stop caused by the missing Analysis row."""
            self.cancelled.append(execution)

    jobs = Jobs()
    poller = PluginRunActivities(
        SimpleNamespace(sessions=sessions, jobs=jobs),  # type: ignore[arg-type]
        deployment=DEPLOYMENT,
    )
    fake = FakeRun(states=(ExecutionState.RUNNING, ExecutionState.CANCELLED))
    workflow_id = plugin_run_workflow_id(analysis_id)
    temporal_bin = shutil.which("temporal")
    if temporal_bin is None:
        pytest.skip("the temporal CLI (mise.toml) is not installed")
    env = await WorkflowEnvironment.start_local(
        dev_server_existing_path=temporal_bin, ui=False
    )
    async with (
        env,
        Worker(
            env.client,
            task_queue=CONTROL_QUEUE,
            workflows=[PluginRunWorkflow],
            activities=[
                fake.stage,
                fake.launch,
                poller.poll,
                fake.finish,
                fake.release_gateway,
            ],
        ),
    ):
        handle = await env.client.start_workflow(
            PluginRunWorkflow.run,
            str(analysis_id),
            id=workflow_id,
            task_queue=CONTROL_QUEUE,
        )
        await asyncio.wait_for(jobs.first_read.wait(), 30)
        async with sessions() as session:
            row = await session.get(Analysis, analysis_id)
            assert row is not None
            await session.delete(row)
            await session.commit()

        failed_wake = _Client()
        failed_wake.failures[workflow_id] = 1
        with pytest.raises(RPCError):
            await failed_wake.get_workflow_handle(workflow_id).signal("wake")

        service = SimpleNamespace(
            sessionmaker=sessions,
            deployment=DEPLOYMENT,
            reconcile_remote_lanes=AsyncMock(),
            mark_revoked_runs=AsyncMock(return_value=([], [])),
            mark_exited_supervisors=AsyncMock(return_value=[]),
            held_heads=AsyncMock(return_value=[]),
        )
        list_calls = 0

        async def visibility_delayed_list(query: str) -> AsyncIterator[Any]:
            """Model Temporal visibility lag before the workflow enters the listing."""
            nonlocal list_calls
            list_calls += 1
            if list_calls == 1:
                return
            async for run in env.client.list_workflows(query):
                yield run

        activities = JobActivities(
            service,
            SimpleNamespace(
                list_workflows=visibility_delayed_list,
                get_workflow_handle=env.client.get_workflow_handle,
            ),  # type: ignore[arg-type]
            TemporalSettings(control_task_queue=CONTROL_QUEUE),
            host_queue=None,
        )
        deadline = asyncio.get_running_loop().time() + 30
        woken = 0
        while not woken and asyncio.get_running_loop().time() < deadline:
            woken = await activities.reconcile_remote_lanes()
            if not woken:
                await asyncio.sleep(0.1)
        assert woken == 1 and list_calls >= 2  # the real listing may lag again
        await asyncio.wait_for(handle.result(), 30)

    assert jobs.reads == 2
    assert jobs.cancelled == [fake.launched.execution]
    assert [name for name, _ in fake.calls][-1] == "finish"


async def test_a_sweep_with_no_open_workflow_reads_no_row(sessions) -> None:
    """Nothing open costs one list call and no database read."""
    assert await _activities(sessions, _Client()).wake_deleted_rows() == 0


async def test_the_deleted_row_sweep_ends_a_wait_on_a_real_server(sessions) -> None:
    """The visibility query runs on a real dev server, and its wake ends the wait."""
    temporal_bin = shutil.which("temporal")
    if temporal_bin is None:
        pytest.skip("the temporal CLI (mise.toml) is not installed")
    analysis_id = str(uuid4())
    fake = FakeRun(states=(ExecutionState.RUNNING, ExecutionState.CANCELLED))
    env = await WorkflowEnvironment.start_local(
        dev_server_existing_path=temporal_bin, ui=False
    )
    async with env:
        activities = JobActivities(
            SimpleNamespace(sessionmaker=sessions, deployment=DEPLOYMENT),  # type: ignore[arg-type]
            env.client,
            SimpleNamespace(control_task_queue=CONTROL_QUEUE),  # type: ignore[arg-type]
            host_queue=None,
        )
        async with Worker(
            env.client,
            task_queue=CONTROL_QUEUE,
            workflows=[PluginRunWorkflow],
            activities=[
                fake.stage,
                fake.launch,
                fake.poll,
                fake.finish,
                fake.release_gateway,
            ],
        ):
            handle = await env.client.start_workflow(
                PluginRunWorkflow.run,
                analysis_id,
                id=plugin_run_workflow_id(analysis_id),
                task_queue=CONTROL_QUEUE,
            )
            deadline = asyncio.get_running_loop().time() + 30
            woken = 0
            while not woken and asyncio.get_running_loop().time() < deadline:
                if any(name == "poll" for name, _ in fake.calls):
                    woken = await activities.wake_deleted_rows()
                await asyncio.sleep(0.1)
            assert woken == 1
            await asyncio.wait_for(handle.result(), 30)
    assert [name for name, _ in fake.calls][-2:] == ["poll", "finish"]
