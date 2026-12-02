"""Mocked <1s unit tests for STA-204 retired rows, idle bounds, and finish commit."""

from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy.dialects import postgresql

from ge_api.services import se_key_access
from ge_core.config import TemporalSettings
from ge_core.live_trajectory import LiveStreamState
from ge_core.ports.runner import RunStatus
from ge_worker import human_reviews
from ge_worker import image_build as worker_image_build
from ge_worker import service as worker_service
from ge_worker.activities import JobActivities
from ge_worker.image_build import IMAGE_BUILD_KIND
from ge_worker.service import JobService
from ge_worker.settings import WorkerSettings


def _compile(statement) -> str:
    """Compile a SQLAlchemy statement with PostgreSQL SQL formatting."""
    return str(
        statement.compile(
            dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
        )
    )


async def test_claim_and_launch_commits_image_build_terminalized_at_on_finish(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Sealing a build at finish commits `image_build_progress_terminalized_at`."""
    job = SimpleNamespace(
        job_id=uuid4(),
        workflow_run_id="run-1",
        kind=IMAGE_BUILD_KIND,
        status=RunStatus.SUCCEEDED,
        output_dir="/tmp/build-1",
        image_build_progress_terminalized_at=None,
        submitted_by="owner-1",
    )
    session = AsyncMock()
    session.scalar = AsyncMock(return_value=job)
    service = JobService.__new__(JobService)
    service._settings = WorkerSettings(_env_file=None, retry_backoff_seconds=10)
    service._services = SimpleNamespace(
        settings=SimpleNamespace(runner_work_dir=Path("/tmp"))
    )
    service._sessionmaker = AsyncMock()
    service._trial_watcher = SimpleNamespace()
    service._stopped_before_launch = AsyncMock(return_value=False)
    service._owner_suspended = AsyncMock(return_value=False)
    service._prepare_pledge_quote = AsyncMock(return_value=None)
    monkeypatch.setattr(worker_service.worker_wakes, "require_available", lambda: None)
    monkeypatch.setattr(worker_service, "store", SimpleNamespace(StaleRun=RuntimeError))
    monkeypatch.setattr(
        worker_service,
        "process_image_build",
        AsyncMock(return_value=LiveStreamState.COMPLETE),
    )
    monkeypatch.setattr(
        worker_service, "finish_image_build_progress", lambda *a, **k: True
    )

    result = await service.claim_and_launch(session, claimed_job=job, run_id="run-1")

    assert result.image_build_progress_terminalized_at is not None
    assert session.commit.await_count == 2


async def test_idle_prepare_reviews_executes_single_bounded_query() -> None:
    """Idle review repair uses one bounded query with zero extra clock reads/commits."""
    executed: list[str] = []
    session = AsyncMock()

    async def execute(statement):
        """Record each SQL statement and yield no pending review rows."""
        executed.append(_compile(statement))
        return SimpleNamespace(all=lambda: [])

    session.execute = execute

    @asynccontextmanager
    async def sessions():
        """Yield the mocked async session."""
        yield session

    prepared = await human_reviews.prepare_reviews(
        sessions,  # type: ignore[arg-type]
        SimpleNamespace(),  # type: ignore[arg-type]
        SimpleNamespace(),  # type: ignore[arg-type]
        deployment="local",
    )

    assert prepared == 0
    assert len(executed) == 1
    assert "LIMIT 25" in executed[0]
    session.commit.assert_not_awaited()


async def test_idle_recover_image_build_progress_is_short_circuited_or_indexed() -> (
    None
):
    """Image build recovery skips queries off-kind and uses the partial index idle."""
    service = JobService.__new__(JobService)
    service._settings = WorkerSettings(_env_file=None, kinds=("agent",))
    service._sessionmaker = AsyncMock()
    service._trial_watcher = SimpleNamespace()
    assert await service.recover_image_build_progress() == 0
    service._sessionmaker.assert_not_called()

    queries: list[str] = []
    session = AsyncMock()

    async def scalars(statement):
        """Record the partial-indexed recovery query and yield no rows."""
        queries.append(_compile(statement))
        return []

    session.scalars = scalars
    recovered = await worker_image_build.recover_terminal_image_build_progress(
        session,
        watcher=SimpleNamespace(),  # type: ignore[arg-type]
        retry_in_seconds=10,
        deployment="local",
    )

    assert recovered == 0
    assert len(queries) == 1
    assert "image_build_progress_terminalized_at IS NULL" in queries[0]
    assert "LIMIT 100" in queries[0]


async def test_idle_wake_gateway_sync_asks_checks_exists_without_notify() -> None:
    """Idle gateway sync wake checks existence with one query and emits no notify."""
    statements: list[str] = []
    session = AsyncMock()

    @asynccontextmanager
    async def begin():
        """Mock transaction context."""
        yield

    session.begin = begin

    async def scalar(statement):
        """Record scalar query and return False for empty gateway ask table."""
        statements.append(_compile(statement))
        return False

    session.scalar = scalar

    @asynccontextmanager
    async def sessions():
        """Yield the mocked async session."""
        yield session

    assert await se_key_access.wake_for_waiting_syncs(sessions) is False  # type: ignore[arg-type]
    assert len(statements) == 1
    assert "EXISTS (SELECT" in statements[0]
    session.execute.assert_not_awaited()


async def test_reconcile_steps_isolate_individual_recovery_failures() -> None:
    """A failing folded recovery step logs and never skips later reconcile steps."""
    ran: list[str] = []
    service = AsyncMock()
    service.mark_revoked_runs.return_value = ([], [])
    service.mark_exited_supervisors.return_value = []
    service.held_heads.return_value = []

    async def fail_reviews() -> int:
        """Simulate review-repair failure inside the reconcile loop."""
        ran.append("human_reviews")
        raise RuntimeError("reviews down")

    service.prepare_human_reviews.side_effect = fail_reviews
    service.recover_image_build_progress.side_effect = lambda: (
        ran.append("image_build_progress") or 2
    )
    service.wake_gateway_sync_asks.side_effect = lambda: (
        ran.append("gateway_sync_asks") or 1
    )
    service.reconcile_remote_lanes.side_effect = lambda: ran.append("remote_lanes") or 3
    client = AsyncMock()
    client.list_workflows = lambda _query: _empty_iter()
    activities = JobActivities(service, client, TemporalSettings(), host_queue=None)

    result = await activities.reconcile_remote_lanes()

    assert ran == [
        "human_reviews",
        "image_build_progress",
        "gateway_sync_asks",
        "remote_lanes",
    ]
    assert result == 6


async def _empty_iter():
    """Yield zero items for Temporal workflow listing mocks."""
    if False:
        yield None
