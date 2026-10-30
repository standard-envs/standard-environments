"""A row's `look_at` is its outbox: other writers set it, owners do not, and one
dispatcher pass wakes due rows and clears only the look it delivered."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker
from temporalio.service import RPCError, RPCStatusCode

from ge_api.db.tables import JobSubmission
from ge_api.services.jobs import request_job_cancellation
from ge_core.ports.runner import RunStatus
from ge_worker.activities import JobActivities

DEPLOYMENT = "look-test"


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
    return JobActivities(service, client, None, host_queue=None)  # type: ignore[arg-type]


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

    await _row(sessions, look_at=datetime.now(UTC) + timedelta(seconds=7))
    wait = await activities.wake_due()
    assert wait is not None and 5.0 < wait <= 7.0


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
    job_id = await _row(sessions, due_at=datetime.now(UTC) + timedelta(seconds=7))
    client = _Client()
    wait = await _activities(sessions, client).wake_due()
    assert client.signals == []
    assert wait is not None and 5.0 < wait <= 7.0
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
