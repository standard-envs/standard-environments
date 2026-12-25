"""Mocked <1s unit tests for STA-207 folding orphan, runner, and usage sweeps."""

from __future__ import annotations

import inspect
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any, NamedTuple, cast
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from sqlalchemy.dialects import postgresql
from temporalio.client import (
    Client,
    ScheduleListActionStartWorkflow,
    WorkflowExecutionStatus,
)
from temporalio.service import RPCError, RPCStatusCode

from ge_api.services.gateway_cleanup_gate import has_pending_gateway_cleanup
from ge_core.config import TemporalSettings
from ge_core.ports.runner import RunStatus
from ge_worker import activities as worker_activities
from ge_worker import orphan_reconcile
from ge_worker import service as worker_service
from ge_worker.activities import JobActivities
from ge_worker.schedules import Kind, ensure_reconcile, housekeeping
from ge_worker.service import JobService
from ge_worker.settings import WorkerSettings


def test_folded_schedule_rows_removed_while_entry_points_stay_callable() -> None:
    """`orphan-reconcile`, `review-runner-relaunch`, and `usage-close` are gone."""
    unconditional = housekeeping(
        WorkerSettings(
            reconcile_interval_seconds=0,
        )
    )
    full = housekeeping(
        WorkerSettings(
            reconcile_interval_seconds=300,
            plugin_trigger_project="proj-1",
            usage_close_enabled=True,
        ),
    )

    assert len(unconditional) == 1
    assert unconditional[0].schedule_id == "remote-lane-reconcile"
    retired_ids = {"orphan-reconcile", "review-runner-relaunch", "usage-close"}
    assert retired_ids.isdisjoint({row.schedule_id for row in full})
    retired_methods = {
        "reconcile_orphans",
        "relaunch_review_runners",
        "close_usage_attempts",
    }
    assert retired_methods.isdisjoint({row.method for row in full})
    assert "review_runners" not in inspect.signature(housekeeping).parameters
    remote = next(row for row in full if row.schedule_id == "remote-lane-reconcile")
    assert remote.kind == Kind.OWN_EVENT | Kind.OUTSIDE_SYSTEM
    assert "orphan" in remote.reason.lower()
    assert inspect.iscoroutinefunction(JobActivities.reconcile_orphans)
    for method in ("relaunch_review_runners", "close_usage_attempts"):
        assert inspect.iscoroutinefunction(getattr(JobService, method))


async def test_startup_deletes_legacy_retired_schedules_and_excludes_them() -> None:
    """Startup cleanup deletes retired Schedules and excludes them from reconcile."""
    retired = ("orphan-reconcile", "review-runner-relaunch", "usage-close")

    def _entry(schedule_id: str) -> SimpleNamespace:
        """Build a legacy Schedule list entry targeting `HousekeepingWorkflow`."""
        return SimpleNamespace(
            id=schedule_id,
            schedule=SimpleNamespace(
                action=ScheduleListActionStartWorkflow("HousekeepingWorkflow")
            ),
        )

    legacy_entries = [
        _entry("orphan-reconcile.prod"),
        _entry("review-runner-relaunch.prod"),
        _entry("usage-close.prod"),
        _entry("usage-close"),
        _entry("orphan-reconcile.staging"),
    ]
    deleted: list[str] = []
    started_requests: list[Any] = []

    class _ScheduleHandle:
        """Record Schedule deletions issued by `ensure_reconcile`."""

        def __init__(self, schedule_id: str) -> None:
            self._schedule_id = schedule_id

        async def delete(self) -> None:
            """Record the deleted schedule ID."""
            deleted.append(self._schedule_id)

    async def _empty_workflows(_query: str):
        """Yield zero retired running workflows."""
        if False:
            yield

    async def _list_schedules():
        """Return an async iterator over seeded legacy Schedules."""

        async def _entries():
            """Yield each legacy Schedule entry."""
            for entry in legacy_entries:
                yield entry

        return _entries()

    async def _start_workflow(_workflow: str, request: Any, **_kwargs: Any) -> None:
        """Capture the `ReconcileInput` passed at startup."""
        started_requests.append(request)

    client = SimpleNamespace(
        list_workflows=_empty_workflows,
        list_schedules=_list_schedules,
        get_schedule_handle=_ScheduleHandle,
        start_workflow=_start_workflow,
    )
    await ensure_reconcile(
        cast(Client, client),
        "ge-runs-control",
        WorkerSettings(reconcile_interval_seconds=300, usage_close_enabled=True),
        deployment="prod",
        dispatcher_id="disp-1",
    )

    assert deleted == [
        "orphan-reconcile.prod",
        "review-runner-relaunch.prod",
        "usage-close.prod",
        "usage-close",
    ]
    assert len(started_requests) == 1
    row_ids = {row.row_id for row in started_requests[0].rows}
    assert "remote-lane-reconcile" in row_ids
    assert set(retired).isdisjoint(row_ids)


async def test_close_usage_attempts_noop_when_disabled_or_idle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Disabled skips DB entirely; enabled idle does one read and commits nothing."""
    sessions_called = 0
    close_mock = AsyncMock(return_value=(0, 0))
    monkeypatch.setattr(worker_service, "close_terminal_attempts", close_mock)

    @asynccontextmanager
    async def sessions():
        """Track session openings for disabled vs idle runs."""
        nonlocal sessions_called
        sessions_called += 1
        yield session

    session = AsyncMock()
    service = JobService.__new__(JobService)
    service._settings = WorkerSettings(usage_close_enabled=False)
    service._sessionmaker = sessions  # type: ignore[assignment]
    service._phase_report = AsyncMock()  # type: ignore[method-assign]

    assert await service.close_usage_attempts() == 0
    assert sessions_called == 0
    close_mock.assert_not_awaited()

    service._settings = WorkerSettings(usage_close_enabled=True)
    assert await service.close_usage_attempts() == 0
    assert sessions_called == 1
    close_mock.assert_awaited_once()
    session.commit.assert_not_awaited()

    close_mock.return_value = (2, 3)
    assert await service.close_usage_attempts() == 2
    assert sessions_called == 2
    session.commit.assert_awaited_once_with()


async def test_relaunch_review_runners_noop_when_unconfigured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unconfigured worker opens no GitHub or Batch client."""
    connected_mock = AsyncMock()
    monkeypatch.setattr(worker_service, "runner_settings", lambda *_: None)
    monkeypatch.setattr(worker_service, "connected", connected_mock)
    monkeypatch.setattr(
        worker_service,
        "get_api_settings",
        lambda: SimpleNamespace(),
    )

    service = JobService.__new__(JobService)
    service._services = SimpleNamespace(  # type: ignore[assignment]
        settings=SimpleNamespace(gcpbatch=SimpleNamespace())
    )

    assert await service.relaunch_review_runners() == 0
    connected_mock.assert_not_called()


async def test_reconcile_orphans_idle_uses_single_read_and_no_temporal_describe(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Idle orphan reconcile reads the gate and one empty page, and asks nothing."""
    queries = 0
    session = AsyncMock()

    async def scalar(_statement):
        """Report no pending gateway cleanup."""
        nonlocal queries
        queries += 1
        return False

    async def execute(_statement):
        """Return zero owned active/due Temporal rows."""
        nonlocal queries
        queries += 1
        return SimpleNamespace(all=lambda: [])

    session.scalar = scalar
    session.execute = execute

    @asynccontextmanager
    async def sessions():
        """Yield mocked DB session."""
        yield session

    cleanup_calls = 0

    def record_cleanup() -> None:
        """Count start_gateway_cleanup asks per orphan pass."""
        nonlocal cleanup_calls
        cleanup_calls += 1

    monkeypatch.setattr(orphan_reconcile, "start_gateway_cleanup", record_cleanup)
    service = SimpleNamespace(
        deployment="prod",
        sessionmaker=sessions,
        _services=SimpleNamespace(gateway_route_lifecycle=None),
    )
    client = AsyncMock()
    activities = JobActivities(
        service,  # type: ignore[arg-type]
        client,
        TemporalSettings(),
        host_queue=None,
    )

    with caplog.at_level("INFO", logger="ge_worker.orphan_reconcile"):
        assert await activities.reconcile_orphans() == 0

    assert queries == 2
    assert cleanup_calls == 0
    client.get_workflow_handle.assert_not_called()
    assert caplog.records == []


def _compile(statement: object) -> str:
    """Compile a SQLAlchemy statement with PostgreSQL literal bindings."""
    return str(
        statement.compile(  # type: ignore[attr-defined]
            dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
        )
    )


async def test_reconcile_orphans_asks_when_cleanup_is_pending(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A pending cleanup row asks for the pass; releasing an orphan does not."""
    pending = True
    session = AsyncMock()

    async def scalar(_statement):
        """Answer the gate from the case under test."""
        return pending

    async def execute(_statement):
        """Return the one owned row the release case frees."""
        return SimpleNamespace(
            all=lambda: [_OrphanRow(uuid4(), "run-1", RunStatus.FAILED)]
        )

    session.scalar = scalar
    session.execute = execute

    @asynccontextmanager
    async def sessions():
        """Yield the mocked session."""
        yield session

    cleanup_calls = 0

    def record_cleanup() -> None:
        """Count the cleanup asks this pass makes."""
        nonlocal cleanup_calls
        cleanup_calls += 1

    monkeypatch.setattr(orphan_reconcile, "start_gateway_cleanup", record_cleanup)
    service = SimpleNamespace(
        deployment="prod",
        sessionmaker=sessions,
        _services=SimpleNamespace(
            gateway_route_lifecycle=SimpleNamespace(gateway_id="gw-1")
        ),
    )

    assert (
        await orphan_reconcile.reconcile_orphans(
            service,  # type: ignore[arg-type]
            AsyncMock(return_value=False),
            fan_out=AsyncMock(return_value=0),
            page_limit=2,
        )
        == 0
    )
    assert cleanup_calls == 1

    pending = False
    cleanup_calls = 0

    async def release_row(_row: tuple[object, str | None]) -> bool:
        """Release the one owned row."""
        return True

    assert (
        await orphan_reconcile.reconcile_orphans(
            service,  # type: ignore[arg-type]
            release_row,
            fan_out=lambda items, act: _release_all(items, act),
            page_limit=2,
        )
        == 1
    )
    assert cleanup_calls == 0


async def _release_all(items, act) -> int:
    """Run the release callback over one page and count the releases."""
    return sum([int(await act(item)) for item in items])


async def test_has_pending_gateway_cleanup_covers_every_pass_condition() -> None:
    """The gate's one query names each condition the cleanup pass reads."""
    seen: list[object] = []
    session = AsyncMock()

    async def scalar(statement):
        """Capture the statement and report pending work."""
        seen.append(statement)
        return True

    session.scalar = scalar
    assert await has_pending_gateway_cleanup(session, "prod", "gw-1") is True
    assert await has_pending_gateway_cleanup(session, "prod", None) is True
    assert len(seen) == 2

    full = _arms(_compile, seen[0])
    assert len(full) == 6
    # 1. A finished job's judge route this deployment never ended.
    assert "plugin_run_gateway_routes.role = 'judge'" in full[0]
    assert "plugin_run_gateway_routes.ended_at IS NULL" in full[0]
    assert "plugin_run_gateway_routes.released_at IS NULL" in full[0]
    assert "job_submissions.deployment = 'prod'" in full[0]
    assert "job_submissions.status IN ('succeeded', 'failed', 'cancelled')" in full[0]
    # 2. An unreleased job key of a finished job on this deployment.
    assert "job_gateway_routes.released_at IS NULL" in full[1]
    assert "job_submissions.deployment = 'prod'" in full[1]
    assert "job_submissions.status IN ('succeeded', 'failed', 'cancelled')" in full[1]
    # 3. An ended plugin key not yet revoked, on any deployment.
    assert "plugin_run_gateway_routes.released_at IS NULL" in full[2]
    assert "plugin_run_gateway_routes.ended_at IS NOT NULL" in full[2]
    assert "job_submissions" not in full[2]
    # 4. A stale login entry on this worker's gateway that no live key holds.
    assert "user_credentials.revoked_at IS NOT NULL" in full[3]
    assert "user_credentials.secret_ref !=" in full[3]
    assert "gateway_login_models.removed_at IS NULL" in full[3]
    assert "gateway_login_models.gateway_id = 'gw-1'" in full[3]
    assert "minted_at > now() - make_interval(secs=>1382400.0)" in full[3]
    assert "job_submissions" not in full[3]
    # 5. A refinement key whose job nobody finished before its access was over.
    assert "'refinement/'" in full[4]
    assert "plugin_run_gateway_routes.ended_at IS NULL" in full[4]
    assert "admitted_at <= now() - make_interval(secs=>1382400.0)" in full[4]
    # 6. A revoked log context not yet purged, on any deployment.
    assert "job_log_redaction_contexts.purged_at IS NULL" in full[5]
    assert "job_log_redaction_contexts.invalidated_at IS NOT NULL" in full[5]
    assert "job_log_redaction_credentials" in full[5]
    assert "job_submissions" not in full[5]

    # No lifecycle: the pass never sweeps plugin keys or login entries.
    without = _arms(_compile, seen[1])
    assert len(without) == 3
    assert all(
        "plugin_run_gateway_routes.ended_at IS NOT NULL" not in a for a in without
    )
    assert all("gateway_login_models" not in a for a in without)


def _arms(compile_one, statement) -> list[str]:
    """Compile each arm of the gate's OR."""
    or_expr = statement.selected_columns[0]
    return [compile_one(sa_arm) for sa_arm in or_expr.clauses]


async def test_release_orphan_checks_workflow_liveness_and_concurrent_release() -> None:
    """Live workflows stay untouched; missing ones call `release_orphaned_job`."""
    live_id, gone_id, raced_id = uuid4(), uuid4(), uuid4()
    statuses = {
        worker_activities.job_workflow_id(live_id): WorkflowExecutionStatus.RUNNING,
    }

    def get_handle(workflow_id: str):
        """Return RUNNING for *live_id* and raise NOT_FOUND otherwise."""

        async def describe():
            """Simulate Temporal describe RPC for running vs missing workflow."""
            if workflow_id in statuses:
                return SimpleNamespace(status=statuses[workflow_id])
            raise RPCError("missing", RPCStatusCode.NOT_FOUND, b"")

        return SimpleNamespace(describe=describe)

    release_results = iter([True, False])
    released_calls: list[tuple[object, str | None]] = []

    async def release_orphaned_job(job_id, run_id: str | None) -> bool:
        """Record conditional release attempts without DB I/O."""
        released_calls.append((job_id, run_id))
        return next(release_results)

    service = SimpleNamespace(
        deployment="prod",
        release_orphaned_job=AsyncMock(side_effect=release_orphaned_job),
    )
    client = SimpleNamespace(get_workflow_handle=get_handle)
    activities = JobActivities(
        service,  # type: ignore[arg-type]
        client,  # type: ignore[arg-type]
        TemporalSettings(),
        host_queue=None,
    )

    assert await activities._release_orphan((live_id, "run-live")) is False
    assert released_calls == []
    assert await activities._release_orphan((gone_id, "run-gone")) is True
    assert await activities._release_orphan((raced_id, "run-raced")) is False
    assert released_calls == [(gone_id, "run-gone"), (raced_id, "run-raced")]


class _OrphanRow(NamedTuple):
    """Row tuple matching SQLAlchemy Row indexing, unpacking, and attribute access."""

    job_id: UUID
    workflow_run_id: str | None
    status: RunStatus


async def test_reconcile_orphans_pages_keyset_and_releases_missing_workflows(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Keyset paging across `page_limit` releases missing active and retry rows."""
    row1 = _OrphanRow(uuid4(), "run-1", RunStatus.PENDING)
    row2 = _OrphanRow(uuid4(), "run-2", RunStatus.RUNNING)
    row3 = _OrphanRow(uuid4(), "run-3", RunStatus.FAILED)
    pages = [[row1, row2], [row3]]
    seen_sql: list[str] = []
    session = AsyncMock()

    async def execute(statement):
        """Yield next mock keyset page cleanly."""
        seen_sql.append(str(statement))
        page = pages.pop(0)
        return SimpleNamespace(all=lambda: page)

    session.scalar = AsyncMock(return_value=False)
    session.execute = execute

    @asynccontextmanager
    async def sessions():
        """Yield mocked DB session."""
        yield session

    monkeypatch.setattr(orphan_reconcile, "start_gateway_cleanup", lambda: None)

    async def fake_fan_out(items, act) -> int:
        """Execute release callback serially over page rows."""
        return sum([int(await act(item)) for item in items])

    live = {row2.job_id}

    async def release_row(row: tuple[object, str | None]) -> bool:
        """Skip live row2 while releasing gone row1 and terminal retry row3."""
        return row[0] not in live

    service = SimpleNamespace(
        deployment="prod",
        sessionmaker=sessions,
        _services=SimpleNamespace(gateway_route_lifecycle=None),
    )
    with caplog.at_level("INFO", logger="ge_worker.orphan_reconcile"):
        released = await orphan_reconcile.reconcile_orphans(
            service,  # type: ignore[arg-type]
            release_row,
            fan_out=fake_fan_out,
            page_limit=2,
        )

    assert released == 2
    assert len(seen_sql) == 2
    assert "job_submissions.job_id >" in seen_sql[1]
    assert any(
        "released=2 terminal_retry_seen=1 terminal_retry_released=1" in r.getMessage()
        for r in caplog.records
    )


@pytest.mark.parametrize(
    "failing_step",
    ["orphans", "usage_close", "remote_lanes", "review_runners"],
)
async def test_reconcile_steps_order_and_failure_isolation(
    monkeypatch: pytest.MonkeyPatch, failing_step: str
) -> None:
    """New steps respect pre/post-remote ordering and isolate failures."""
    ran: list[str] = []
    service = AsyncMock()

    def _step(name: str, count: int):
        """Build a step coroutine recording order and optionally failing."""

        async def _run() -> int:
            """Record step execution and fail if targeted."""
            ran.append(name)
            if name == failing_step:
                raise RuntimeError(f"{name} down")
            return count

        return _run

    def mark_revoked() -> tuple[list[object], list[object]]:
        """Record the local recovery step and report nothing revoked."""
        ran.append("local_recovery")
        return [], []

    service.mark_revoked_runs.side_effect = mark_revoked
    service.mark_exited_supervisors.return_value = []
    service.held_heads.return_value = []
    service.wake_gateway_sync_asks.side_effect = _step("gateway_sync_asks", 1)
    service.recover_image_build_progress.side_effect = _step("image_build_progress", 2)
    service.reconcile_campaigns_residual.side_effect = _step("campaigns", 3)
    service.close_usage_attempts.side_effect = _step("usage_close", 5)
    service.close_refinement_jobs.side_effect = _step("refinement_close", 0)
    service.wake_run_end_events.side_effect = _step("run_end_events", 0)
    service.date_closed_accounts.side_effect = _step("closed_accounts", 0)
    service.wake_data_removals.side_effect = _step("data_removals", 0)
    service.remove_kept_workflows.side_effect = _step("kept_workflows", 0)
    service.reconcile_remote_lanes.side_effect = _step("remote_lanes", 7)
    service.relaunch_review_runners.side_effect = _step("review_runners", 11)
    service.prepare_human_reviews.side_effect = _step("human_reviews", 13)
    service.maintain_activity_counts.side_effect = _step("activity_counts", 0)

    client = AsyncMock()
    client.list_workflows = lambda _query: _empty_iter()
    activities = JobActivities(service, client, TemporalSettings(), host_queue=None)
    monkeypatch.setattr(activities, "reconcile_orphans", _step("orphans", 4))

    total = await activities.reconcile_remote_lanes()

    assert ran == [
        "gateway_sync_asks",
        "local_recovery",
        "image_build_progress",
        "campaigns",
        "orphans",
        "usage_close",
        "refinement_close",
        "run_end_events",
        "closed_accounts",
        "data_removals",
        "kept_workflows",
        "activity_counts",
        "remote_lanes",
        "review_runners",
        "human_reviews",
    ]
    counts = {
        "orphans": 4,
        "usage_close": 5,
        "remote_lanes": 7,
        "review_runners": 11,
    }
    assert total == 1 + 2 + 3 + 13 + sum(
        v for k, v in counts.items() if k != failing_step
    )


async def _empty_iter():
    """Yield zero items for Temporal workflow listing mocks."""
    if False:
        yield uuid4()
