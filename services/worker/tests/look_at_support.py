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














































