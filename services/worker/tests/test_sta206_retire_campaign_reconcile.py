"""Unit and PostgreSQL tests for STA-206 retiring the campaign-reconcile timer row."""

from __future__ import annotations

import inspect
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.dialects import postgresql

from ge_api.services import campaign_reconcile
from ge_core.config import TemporalSettings
from ge_worker import main as worker_main
from ge_worker import service as worker_service
from ge_worker.activities import JobActivities
from ge_worker.schedules import Kind, housekeeping
from ge_worker.service import JobService
from ge_worker.settings import WorkerSettings


def _compile(statement) -> str:
    """Compile a SQLAlchemy statement with PostgreSQL literal bindings."""
    return str(
        statement.compile(
            dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
        )
    )


def test_campaign_reconcile_row_retired_across_deployments() -> None:
    """`campaign-reconcile` is removed while service entry points stay callable."""
    unconditional = housekeeping(
        WorkerSettings(
            usage_close_enabled=False,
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
    assert "campaign-reconcile" not in {row.schedule_id for row in full}
    assert "reconcile_campaigns" not in {row.method for row in full}
    remote = next(row for row in full if row.schedule_id == "remote-lane-reconcile")
    assert remote.kind == Kind.OWN_EVENT | Kind.OUTSIDE_SYSTEM
    assert "campaign" in remote.reason.lower()
    for method in ("reconcile_campaigns", "reconcile_campaigns_residual"):
        assert inspect.iscoroutinefunction(getattr(JobService, method))


async def test_residual_campaign_reconcile_short_circuits_idle_with_single_query(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Idle residual campaign checks use one EXISTS query and commit nothing."""
    queries: list[str] = []
    session = AsyncMock()

    async def scalar(statement):
        """Record the idle EXISTS check and return False."""
        queries.append(_compile(statement))
        return False

    session.scalar = scalar

    @asynccontextmanager
    async def sessions():
        """Yield the mocked async session."""
        yield session

    reconcile_mock = AsyncMock()
    comparisons_mock = AsyncMock()
    monkeypatch.setattr(worker_service, "reconcile_campaigns", reconcile_mock)
    monkeypatch.setattr(worker_service, "reconcile_comparisons", comparisons_mock)

    service = JobService.__new__(JobService)
    service._sessionmaker = sessions  # type: ignore[assignment]

    assert await service.reconcile_campaigns_residual() == 0
    assert len(queries) == 1
    sql = queries[0]
    assert sql.count("EXISTS (SELECT") >= 7
    assert "campaigns.status = 'starting'" in sql
    assert "campaign_tasks.group_id IS NULL" in sql
    assert " OR " in sql
    reconcile_mock.assert_not_awaited()
    comparisons_mock.assert_not_awaited()
    session.commit.assert_not_awaited()


async def test_has_pending_campaign_work_builds_seven_independent_or_predicates() -> (
    None
):
    """`has_pending_campaign_work` builds all 7 OR EXISTS arms covering all statuses."""
    seen: list[object] = []
    session = AsyncMock()

    async def scalar(statement):
        """Capture the SQLAlchemy statement and simulate pending work."""
        seen.append(statement)
        return True

    session.scalar = scalar
    assert await campaign_reconcile.has_pending_campaign_work(session) is True
    assert len(seen) == 1
    stmt = seen[0]
    or_expr = stmt.selected_columns[0]  # type: ignore[attr-defined]
    arms = [_compile(sa_arm) for sa_arm in or_expr.clauses]
    assert len(arms) == 7
    # 1. Live filling/open or complete-unpublished campaigns
    assert "campaigns.status IN ('filling', 'open')" in arms[0]
    assert "campaigns.status = 'complete' AND campaigns.published_at IS NULL" in arms[0]
    # 2. Stale cells across ANY campaign status (including ended/published)
    assert "campaign_tasks.state IN ('claimed', 'running')" in arms[1]
    assert "campaign_tasks.state = 'finished'" in arms[1]
    assert "score_refresh_queue.job_id = campaign_tasks.job_id" in arms[1]
    assert "campaigns.status" not in arms[1]
    # 3. Deleted-trial carried tiles (`group_id IS NULL` & `trial_id IS NULL`)
    assert "campaign_tasks.group_id IS NULL" in arms[2]
    assert "campaign_tasks.trial_id IS NULL" in arms[2]
    # 4. Lost carries (`lost_carries()` without status filter)
    assert "trial_outcomes" in arms[3]
    assert "campaigns.status" not in arms[3]
    # 5. Settled comparisons missing ComparisonVerdict
    assert "run_groups.comparison_id IS NOT NULL" in arms[4]
    assert "comparison_verdicts.comparison_id = run_groups.comparison_id" in arms[4]
    # 6-7. Overdue starting reservations and unbound claims past ABANDONED_AFTER
    assert "campaigns.status = 'starting'" in arms[5]
    assert "campaigns.created_at <=" in arms[5]
    assert "campaign_tasks.group_id IS NULL" in arms[6]
    assert "campaign_tasks.claimed_at <=" in arms[6]


async def test_residual_campaign_reconcile_runs_expiries_and_comparisons_when_due(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Non-idle residual passes run full repair, expiry fallback, and comparisons."""
    calls: list[str] = []
    session = AsyncMock()

    @asynccontextmanager
    async def sessions():
        """Yield the mocked async session."""
        yield session

    async def fake_reconcile(_session) -> int:
        """Record campaign reconcile invocation."""
        calls.append("reconcile_campaigns")
        return 2

    async def fake_comparisons(_session) -> int:
        """Record residual comparison measurement execution."""
        calls.append("reconcile_comparisons")
        return 1

    monkeypatch.setattr(
        worker_service, "has_pending_campaign_work", AsyncMock(return_value=True)
    )
    monkeypatch.setattr(worker_service, "reconcile_campaigns", fake_reconcile)
    monkeypatch.setattr(worker_service, "reconcile_comparisons", fake_comparisons)

    service = JobService.__new__(JobService)
    service._sessionmaker = sessions  # type: ignore[assignment]

    assert await service.reconcile_campaigns_residual() == 2
    assert calls == ["reconcile_campaigns", "reconcile_comparisons"]


async def test_reconcile_steps_run_campaigns_before_remote_lanes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Campaign recovery runs before remote provider scans and isolates failures."""
    ran: list[str] = []
    service = AsyncMock()
    service.mark_revoked_runs.side_effect = lambda: (
        ran.append("local_recovery") or ([], [])
    )
    service.mark_exited_supervisors.return_value = []
    service.held_heads.return_value = []
    service.wake_gateway_sync_asks.side_effect = lambda: (
        ran.append("gateway_sync_asks") or 1
    )
    service.recover_image_build_progress.side_effect = lambda: (
        ran.append("image_build_progress") or 2
    )
    service.reconcile_remote_lanes.side_effect = lambda: ran.append("remote_lanes") or 3
    service.close_usage_attempts.return_value = 0
    service.close_refinement_jobs.return_value = None
    service.maintain_activity_counts.return_value = 0
    service.wake_run_end_events.return_value = 0
    service.date_closed_accounts.return_value = 0
    service.wake_data_removals.return_value = 0
    service.remove_kept_workflows.return_value = 0
    service.relaunch_review_runners.return_value = 0

    async def fail_campaigns() -> int:
        """Simulate a residual campaign reconcile failure."""
        ran.append("campaigns")
        raise RuntimeError("campaigns down")

    service.reconcile_campaigns_residual.side_effect = fail_campaigns
    service.prepare_human_reviews.side_effect = lambda: ran.append("human_reviews") or 4

    client = AsyncMock()
    client.list_workflows = lambda _query: _empty_iter()
    activities = JobActivities(service, client, TemporalSettings(), host_queue=None)
    monkeypatch.setattr(activities, "reconcile_orphans", AsyncMock(return_value=0))

    total = await activities.reconcile_remote_lanes()

    assert ran == [
        "gateway_sync_asks",
        "local_recovery",
        "image_build_progress",
        "campaigns",
        "remote_lanes",
        "human_reviews",
    ]
    assert total == 10


async def test_reconcile_campaigns_at_start_uses_failure_only_backoff() -> None:
    """Startup pass does not sleep on success and backs off only on failure."""
    service = AsyncMock()
    service.reconcile_campaigns.return_value = 1
    no_sleep = AsyncMock()

    await worker_main._reconcile_campaigns_at_start(service, sleep=no_sleep)
    service.reconcile_campaigns.assert_awaited_once_with()
    no_sleep.assert_not_awaited()

    delays: list[float] = []
    service.reconcile_campaigns.reset_mock()
    service.reconcile_campaigns.side_effect = [
        RuntimeError("transient 1"),
        RuntimeError("transient 2"),
        3,
    ]

    async def record_sleep(delay: float) -> None:
        """Record each failure-backoff delay without sleeping."""
        delays.append(delay)

    await worker_main._reconcile_campaigns_at_start(service, sleep=record_sleep)
    assert delays == [worker_main._backoff_delay(0), worker_main._backoff_delay(1)]
    assert delays == [5, 10]
    assert service.reconcile_campaigns.await_count == 3


async def _empty_iter():
    """Yield zero items for Temporal workflow listing mocks."""
    if False:
        yield None
