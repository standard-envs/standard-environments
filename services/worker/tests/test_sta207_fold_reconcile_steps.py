"""Mocked <1s unit tests for STA-207 folding orphan, runner, and usage sweeps."""

from __future__ import annotations

import inspect
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from ge_core.config import TemporalSettings
from ge_worker import orphan_reconcile
from ge_worker import service as worker_service
from ge_worker.activities import JobActivities
from ge_worker.schedules import Kind, housekeeping
from ge_worker.service import JobService
from ge_worker.settings import WorkerSettings


def test_folded_schedule_rows_removed_while_entry_points_stay_callable() -> None:
    """`orphan-reconcile`, `review-runner-relaunch`, and `usage-close` are gone."""
    unconditional = housekeeping(
        WorkerSettings(
            secret_gc_interval_seconds=0,
            harness_release_sync_interval_seconds=0,
            reconcile_interval_seconds=0,
        )
    )
    full = housekeeping(
        WorkerSettings(
            reconcile_interval_seconds=300,
            plugin_trigger_project="proj-1",
            usage_close_enabled=True,
        ),
        identity_sync=None,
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


async def test_close_usage_attempts_noop_when_disabled_or_idle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Disabled skips DB entirely; enabled idle does one read and commits nothing."""
    sessions_called = 0
    close_mock = AsyncMock(return_value=0)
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

    close_mock.return_value = 2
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
    service._services = SimpleNamespace(
        settings=SimpleNamespace(gcpbatch=SimpleNamespace())
    )

    assert await service.relaunch_review_runners() == 0
    connected_mock.assert_not_called()


async def test_reconcile_orphans_idle_uses_single_read_and_no_temporal_describe(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Idle orphan reconcile queries DB once, calls no workflow describe, logs quiet."""
    queries = 0
    session = AsyncMock()

    async def execute(_statement):
        """Return zero owned active/due Temporal rows."""
        nonlocal queries
        queries += 1
        return SimpleNamespace(all=lambda: [])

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
    service = SimpleNamespace(deployment="prod", sessionmaker=sessions)
    client = AsyncMock()
    activities = JobActivities(
        service,  # type: ignore[arg-type]
        client,
        TemporalSettings(),
        host_queue=None,
    )

    with caplog.at_level("INFO", logger="ge_worker.orphan_reconcile"):
        assert await activities.reconcile_orphans() == 0

    assert queries == 1
    assert cleanup_calls == 1
    client.get_workflow_handle.assert_not_called()
    assert caplog.records == []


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

    service.mark_revoked_runs.side_effect = lambda: (
        ran.append("local_recovery")
        or (
            [],
            [],
        )
    )
    service.mark_exited_supervisors.return_value = []
    service.held_heads.return_value = []
    service.wake_gateway_sync_asks.side_effect = _step("gateway_sync_asks", 1)
    service.recover_image_build_progress.side_effect = _step("image_build_progress", 2)
    service.reconcile_campaigns_residual.side_effect = _step("campaigns", 3)
    service.close_usage_attempts.side_effect = _step("usage_close", 5)
    service.reconcile_remote_lanes.side_effect = _step("remote_lanes", 7)
    service.relaunch_review_runners.side_effect = _step("review_runners", 11)
    service.prepare_human_reviews.side_effect = _step("human_reviews", 13)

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
