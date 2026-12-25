"""Mocked <1s unit tests for STA-204 retired rows, idle bounds, and finish commit."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, NamedTuple
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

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


def _settings(**values: Any) -> WorkerSettings:
    """Build isolated worker settings without reading the environment file."""
    values["_env_file"] = None
    return WorkerSettings(**values)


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
    job = Mock(
        job_id=uuid4(),
        workflow_run_id="run-1",
        kind=IMAGE_BUILD_KIND,
        status=RunStatus.SUCCEEDED,
        output_dir="/tmp/build-1",
        image_build_progress_terminalized_at=None,
        submitted_by="owner-1",
    )
    committed_markers: list[datetime | None] = []

    async def _record_commit() -> None:
        """Record the terminalized marker value present at each session commit."""
        committed_markers.append(job.image_build_progress_terminalized_at)

    session = AsyncMock()
    session.scalar = AsyncMock(return_value=job)
    session.commit = AsyncMock(side_effect=_record_commit)
    service = JobService.__new__(JobService)
    service._settings = _settings(retry_backoff_seconds=10)
    service._services = Mock(settings=SimpleNamespace(runner_work_dir=Path("/tmp")))
    service._sessionmaker = AsyncMock()
    service._trial_watcher = Mock()
    monkeypatch.setattr(
        service, "_stopped_before_launch", AsyncMock(return_value=False)
    )
    monkeypatch.setattr(service, "_owner_suspended", AsyncMock(return_value=False))
    monkeypatch.setattr(service, "_prepare_pledge_quote", AsyncMock(return_value=None))
    monkeypatch.setattr(worker_service.worker_wakes, "require_available", lambda: None)
    monkeypatch.setattr(
        worker_service,
        "store",
        SimpleNamespace(StaleRun=RuntimeError, require_run=lambda job, run_id: None),
    )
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
    assert len(committed_markers) == 2
    assert committed_markers[-1] == result.image_build_progress_terminalized_at


async def test_legacy_empty_image_build_is_failed_without_acknowledging(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A formerly buildable empty selection must fail after retirement."""
    job = SimpleNamespace(
        job_id=uuid4(),
        workflow_run_id="run-1",
        kind=IMAGE_BUILD_KIND,
        status=RunStatus.RUNNING,
        output_dir=None,
        image_build_progress_terminalized_at=None,
        submitted_by="owner-1",
        is_exhausted=True,
        attempts=1,
        started_at=None,
    )
    session = AsyncMock()
    session.scalar = AsyncMock(return_value=job)
    service = JobService.__new__(JobService)
    service._settings = _settings(retry_backoff_seconds=10)
    service._services = SimpleNamespace(
        settings=SimpleNamespace(runner_work_dir=Path("/tmp"))
    )
    service._sessionmaker = AsyncMock()
    service._trial_watcher = SimpleNamespace()
    service._stopped_before_launch = AsyncMock(return_value=False)
    service._owner_suspended = AsyncMock(return_value=False)
    service._prepare_pledge_quote = AsyncMock(return_value=None)
    monkeypatch.setattr(worker_service.worker_wakes, "require_available", lambda: None)
    monkeypatch.setattr(
        worker_image_build,
        "_load_spec_row",
        AsyncMock(
            return_value=SimpleNamespace(
                status=worker_image_build.ImageBuildStatus.BUILT
            )
        ),
    )
    monkeypatch.setattr(
        worker_image_build,
        "_resolve_spec",
        AsyncMock(return_value=SimpleNamespace(mcps=())),
        raising=False,
    )
    ack = AsyncMock()

    monkeypatch.setattr(worker_service.store, "ack", ack)
    monkeypatch.setattr(
        worker_service, "finish_image_build_progress", lambda *a, **k: False
    )

    result = await service.claim_and_launch(session, claimed_job=job, run_id="run-1")

    assert result.status is RunStatus.FAILED
    assert "ImageBuildJobError" in result.last_error
    ack.assert_not_awaited()


async def test_retired_image_build_fails_without_retrying(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A retired build does not consume its remaining retry attempts."""
    job = SimpleNamespace(
        job_id=uuid4(),
        workflow_run_id="run-1",
        kind=IMAGE_BUILD_KIND,
        status=RunStatus.RUNNING,
        output_dir=None,
        image_build_progress_terminalized_at=None,
        submitted_by="owner-1",
        is_exhausted=False,
        attempts=1,
        harbor_job_config={},
        started_at=None,
    )
    row = SimpleNamespace(status=worker_image_build.ImageBuildStatus.PENDING)
    session = AsyncMock()
    session.scalar = AsyncMock(return_value=job)
    service = JobService.__new__(JobService)
    service._settings = _settings(retry_backoff_seconds=10)
    service._services = SimpleNamespace(
        settings=SimpleNamespace(runner_work_dir=Path("/tmp"))
    )
    service._sessionmaker = AsyncMock()
    service._trial_watcher = SimpleNamespace()
    service._stopped_before_launch = AsyncMock(return_value=False)
    service._owner_suspended = AsyncMock(return_value=False)
    service._prepare_pledge_quote = AsyncMock(return_value=None)
    monkeypatch.setattr(worker_service.worker_wakes, "require_available", lambda: None)
    monkeypatch.setattr(
        worker_image_build, "_load_spec_row", AsyncMock(return_value=row)
    )
    monkeypatch.setattr(
        worker_service, "finish_image_build_progress", lambda *a, **k: False
    )

    result = await service.claim_and_launch(session, claimed_job=job, run_id="run-1")

    assert result.status is RunStatus.FAILED
    assert row.status is worker_image_build.ImageBuildStatus.FAILED
    assert result.failure_retryable is False


async def test_retired_image_build_honors_late_cancellation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cancellation arriving during pledge preparation wins over retirement."""
    job = SimpleNamespace(
        job_id=uuid4(),
        workflow_run_id="run-1",
        kind=IMAGE_BUILD_KIND,
        status=RunStatus.RUNNING,
        output_dir=None,
        image_build_progress_terminalized_at=None,
        submitted_by="owner-1",
        is_exhausted=False,
        harbor_job_config={},
    )
    session = AsyncMock()
    session.scalar = AsyncMock(return_value=job)
    service = JobService.__new__(JobService)
    service._settings = _settings(retry_backoff_seconds=10)
    service._services = SimpleNamespace(
        settings=SimpleNamespace(runner_work_dir=Path("/tmp"))
    )
    service._sessionmaker = AsyncMock()
    service._trial_watcher = SimpleNamespace()

    async def stop_on_second_read(_session, current):
        """Simulate cancellation committed during pledge preparation."""
        if service._stopped_before_launch.await_count == 2:
            current.status = RunStatus.CANCELLED
            return True
        return False

    service._stopped_before_launch = AsyncMock(side_effect=stop_on_second_read)
    service._owner_suspended = AsyncMock(return_value=False)
    service._prepare_pledge_quote = AsyncMock(return_value=None)
    monkeypatch.setattr(worker_service.worker_wakes, "require_available", lambda: None)
    monkeypatch.setattr(
        worker_service, "finish_image_build_progress", lambda *a, **k: False
    )

    result = await service.claim_and_launch(session, claimed_job=job, run_id="run-1")

    assert result.status is RunStatus.CANCELLED


@pytest.mark.usefixtures("busy_reconcile")
async def test_busy_prepare_reviews_executes_single_bounded_query() -> None:
    """A busy review repair's full selector is one bounded query, no clock reads or
    commits; the idle pass is pinned in test_human_review_idle_probe.py."""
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
        Mock(),
        AsyncMock(),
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
    service._settings = _settings(kinds=["agent"])
    service._sessionmaker = AsyncMock()
    service._trial_watcher = Mock()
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


async def test_reconcile_steps_isolate_individual_recovery_failures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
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

    def step(name: str, count: int) -> int:
        """Record the step before returning its recovered count."""
        ran.append(name)
        return count

    service.prepare_human_reviews.side_effect = fail_reviews
    service.recover_image_build_progress.side_effect = lambda: step(
        "image_build_progress", 2
    )
    service.wake_gateway_sync_asks.side_effect = lambda: step("gateway_sync_asks", 1)
    service.reconcile_remote_lanes.side_effect = lambda: step("remote_lanes", 3)
    service.reconcile_campaigns_residual.return_value = 0
    service.close_usage_attempts.return_value = 0
    service.close_refinement_jobs.return_value = None
    service.maintain_activity_counts.return_value = 0
    service.wake_run_end_events.return_value = 0
    service.date_closed_accounts.return_value = 0
    service.wake_data_removals.return_value = 0
    service.remove_kept_workflows.return_value = 0
    service.relaunch_review_runners.return_value = 0
    client = AsyncMock()
    client.list_workflows = lambda _query: _empty_iter()
    activities = JobActivities(service, client, TemporalSettings(), host_queue=None)
    monkeypatch.setattr(activities, "reconcile_orphans", AsyncMock(return_value=0))

    result = await activities.reconcile_remote_lanes()

    assert ran == [
        "gateway_sync_asks",
        "image_build_progress",
        "remote_lanes",
        "human_reviews",
    ]
    assert result == 6


@pytest.mark.usefixtures("busy_reconcile")
async def test_nonempty_prepare_reviews_marks_attempted_commits_and_prepares_scopes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Nonempty repair batches stamp attempt times, commit once, and prepare scopes."""
    rg1, t1, rg2, t2 = uuid4(), uuid4(), uuid4(), uuid4()
    stamped_at = datetime(2026, 12, 2, 5, 0, tzinfo=UTC)
    executed: list[str] = []
    session = AsyncMock()
    row1 = _CandidateRow(rg1, t1, "owner-1", "scope-a", "org-a", "task-a", stamped_at)
    row2 = _CandidateRow(rg2, t2, "owner-2", "scope-b", "org-b", "task-b", stamped_at)
    rows = [row1, row2]

    fresh_rows = [
        (rg1, t1, "owner-1", "scope-a", "org-a", "task-a"),
        (rg2, t2, "owner-2", "scope-b", "org-b", "task-b"),
    ]

    async def execute(statement):
        """Return candidate rows, matching re-read rows, and record UPDATE."""
        sql = _compile(statement)
        executed.append(sql)
        if len(executed) == 1:
            return SimpleNamespace(all=lambda: rows)
        if len(executed) == 2:
            return SimpleNamespace(all=lambda: fresh_rows)
        return SimpleNamespace()

    session.execute = execute

    @asynccontextmanager
    async def sessions():
        """Yield the mocked async session."""
        yield session

    prepared_scopes: list[
        tuple[str, tuple[str, str], list[tuple], object, str | None]
    ] = []

    async def fake_prepare_scope(
        _sessions,
        _prepare,
        key,
        family,
        candidates,
        passed_stamped_at,
        *,
        deployment=None,
        token,
    ) -> int:
        """Record each scope invocation, stamped timestamp, and deployment."""
        assert isinstance(token, UUID) and str(token) in executed[2]
        prepared_scopes.append(
            (
                key,
                family,
                [(c.group_id, c.task_id, c.submitter) for c in candidates],
                passed_stamped_at,
                deployment,
            )
        )
        return 1

    monkeypatch.setattr(human_reviews, "_prepare_scope", fake_prepare_scope)

    prepared = await human_reviews.prepare_reviews(
        sessions,  # type: ignore[arg-type]
        Mock(),
        AsyncMock(),
        deployment="local",
    )

    assert prepared == 2
    assert len(executed) == 3
    assert "UPDATE run_group_tasks" in executed[2]
    assert "review_last_attempted_at" in executed[2]
    session.commit.assert_awaited_once_with()
    assert prepared_scopes == [
        ("scope-a", ("org-a", "task-a"), [(rg1, t1, "owner-1")], stamped_at, "local"),
        ("scope-b", ("org-b", "task-b"), [(rg2, t2, "owner-2")], stamped_at, "local"),
    ]


class _CandidateRow(NamedTuple):
    """Row tuple matching SQLAlchemy candidate selection and attribute reads."""

    group_id: UUID
    task_id: UUID
    submitter: str
    scope_key: str
    org: str
    name: str
    stamped_at: datetime


async def test_slow_human_reviews_runs_after_gateway_image_and_remote_steps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review prep runs last; gateway wake runs first ahead of local/image/remote."""
    started: list[str] = []
    finished: list[str] = []
    release_reviews = asyncio.Event()
    reviews_started = asyncio.Event()

    service = AsyncMock()

    def local_recovery():
        """Record local recovery before returning empty job lists."""
        started.append("local_recovery")
        return [], []

    service.mark_revoked_runs.side_effect = local_recovery
    service.mark_exited_supervisors.return_value = []
    service.held_heads.return_value = []

    async def slow_reviews() -> int:
        """Record review step start and wait until released by the test."""
        started.append("human_reviews")
        reviews_started.set()
        await release_reviews.wait()
        finished.append("human_reviews")
        return 0

    def _make_fast(name: str, count: int):
        """Return an async step mock that records entry and completion."""

        async def _step() -> int:
            """Execute the fast mock step."""
            started.append(name)
            await asyncio.sleep(0)
            finished.append(name)
            return count

        return _step

    service.wake_gateway_sync_asks.side_effect = _make_fast("gateway_sync_asks", 1)
    service.recover_image_build_progress.side_effect = _make_fast(
        "image_build_progress", 2
    )
    service.prepare_human_reviews.side_effect = slow_reviews
    service.reconcile_remote_lanes.side_effect = _make_fast("remote_lanes", 3)
    service.reconcile_campaigns_residual.return_value = 0
    service.close_usage_attempts.return_value = 0
    service.close_refinement_jobs.return_value = None
    service.maintain_activity_counts.return_value = 0
    service.wake_run_end_events.return_value = 0
    service.date_closed_accounts.return_value = 0
    service.wake_data_removals.return_value = 0
    service.remove_kept_workflows.return_value = 0
    service.relaunch_review_runners.return_value = 0

    client = AsyncMock()
    client.list_workflows = lambda _query: _empty_iter()
    activities = JobActivities(service, client, TemporalSettings(), host_queue=None)
    monkeypatch.setattr(activities, "reconcile_orphans", AsyncMock(return_value=0))

    task = asyncio.create_task(activities.reconcile_remote_lanes())
    try:
        await asyncio.wait_for(reviews_started.wait(), timeout=1.0)
        assert finished == [
            "gateway_sync_asks",
            "image_build_progress",
            "remote_lanes",
        ]
    finally:
        release_reviews.set()
    assert await asyncio.wait_for(task, timeout=1.0) == 6
    assert started == [
        "gateway_sync_asks",
        "local_recovery",
        "image_build_progress",
        "remote_lanes",
        "human_reviews",
    ]


async def _empty_iter():
    """Yield zero items for Temporal workflow listing mocks."""
    if False:
        yield None
