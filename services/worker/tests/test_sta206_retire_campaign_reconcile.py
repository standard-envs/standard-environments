"""Mocked <1s unit tests for STA-206 retiring the campaign-reconcile timer row."""

from __future__ import annotations

import inspect
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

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
            secret_gc_interval_seconds=0,
            usage_close_enabled=False,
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
        review_runners=True,
    )

    assert len(unconditional) == 3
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
    assert sql.count("EXISTS (SELECT") >= 5
    # Verify every residual work class is represented in the OR gate:
    assert "campaigns.status IN ('filling', 'open')" in sql
    assert "campaigns.status = 'complete' AND campaigns.published_at IS NULL" in sql
    assert "campaign_tasks.state IN ('claimed', 'running')" in sql
    assert "score_refresh_queue.job_id = campaign_tasks.job_id" in sql
    assert "campaign_tasks.trial_id IS NULL" in sql
    assert "trial_outcomes" in sql
    assert "comparison_verdicts.comparison_id = run_groups.comparison_id" in sql
    assert " OR " in sql
    reconcile_mock.assert_not_awaited()
    comparisons_mock.assert_not_awaited()
    session.commit.assert_not_awaited()


async def test_has_pending_campaign_work_builds_five_independent_or_predicates() -> (
    None
):
    """`has_pending_campaign_work` builds all 5 OR EXISTS arms covering all statuses."""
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
    # Top-level expression is SELECT (<arm1> OR <arm2> OR <arm3> OR <arm4> OR <arm5>).
    or_expr = stmt.selected_columns[0]  # type: ignore[attr-defined]
    arms = [_compile(sa_arm) for sa_arm in or_expr.clauses]
    assert len(arms) == 5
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


async def test_residual_campaign_reconcile_skips_expiries_and_runs_when_due(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Non-idle residual passes skip due-claim expiry while startup keeps it."""
    calls: list[tuple[str, bool | None]] = []
    session = AsyncMock()

    @asynccontextmanager
    async def sessions():
        """Yield the mocked async session."""
        yield session

    async def fake_reconcile(_session, *, include_expiries: bool = True) -> int:
        """Record whether expiries were enabled on reconcile_campaigns."""
        calls.append(("reconcile_campaigns", include_expiries))
        return 2

    async def fake_comparisons(_session) -> int:
        """Record residual comparison measurement execution."""
        calls.append(("reconcile_comparisons", None))
        return 1

    monkeypatch.setattr(
        worker_service, "has_pending_campaign_work", AsyncMock(return_value=True)
    )
    monkeypatch.setattr(worker_service, "reconcile_campaigns", fake_reconcile)
    monkeypatch.setattr(worker_service, "reconcile_comparisons", fake_comparisons)

    service = JobService.__new__(JobService)
    service._sessionmaker = sessions  # type: ignore[assignment]

    assert await service.reconcile_campaigns_residual() == 2
    assert calls == [
        ("reconcile_campaigns", False),
        ("reconcile_comparisons", None),
    ]

    expire_mock = AsyncMock()
    monkeypatch.setattr(campaign_reconcile, "database_now", AsyncMock())
    monkeypatch.setattr(
        campaign_reconcile,
        "hold_campaigns",
        AsyncMock(),
    )
    monkeypatch.setattr(
        campaign_reconcile, "readopt_open_returned", AsyncMock(return_value=set())
    )
    monkeypatch.setattr(campaign_reconcile, "expire_due_campaigns", expire_mock)
    monkeypatch.setattr(
        campaign_reconcile, "_repair_cells", AsyncMock(return_value=set())
    )
    monkeypatch.setattr(
        campaign_reconcile, "_free_abandoned", AsyncMock(return_value=set())
    )
    monkeypatch.setattr(
        campaign_reconcile, "_refollow_carried", AsyncMock(return_value=set())
    )
    monkeypatch.setattr(
        campaign_reconcile, "adopt_scored", AsyncMock(return_value=set())
    )
    monkeypatch.setattr(campaign_reconcile, "_publish", AsyncMock(return_value=0))
    import sys

    fake_projection = SimpleNamespace(project_before_locks=AsyncMock())
    monkeypatch.setitem(
        sys.modules, "ge_api.services.score_projection", fake_projection
    )
    db_session = AsyncMock()
    db_session.scalars = AsyncMock(return_value=[uuid4()])
    monkeypatch.setattr(campaign_reconcile, "recount_campaigns", AsyncMock())

    await campaign_reconcile.reconcile_campaigns(db_session, include_expiries=False)
    expire_mock.assert_not_awaited()
    await campaign_reconcile.reconcile_campaigns(db_session, include_expiries=True)
    expire_mock.assert_awaited_once()


async def test_reconcile_steps_include_campaigns_after_remote_lanes() -> None:
    """Folded campaign step runs after remote_lanes and isolates failures."""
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

    async def fail_campaigns() -> int:
        """Simulate a residual campaign reconcile failure."""
        ran.append("campaigns")
        raise RuntimeError("campaigns down")

    service.reconcile_campaigns_residual.side_effect = fail_campaigns
    service.prepare_human_reviews.side_effect = lambda: ran.append("human_reviews") or 4

    client = AsyncMock()
    client.list_workflows = lambda _query: _empty_iter()
    activities = JobActivities(service, client, TemporalSettings(), host_queue=None)

    total = await activities.reconcile_remote_lanes()

    assert ran == [
        "gateway_sync_asks",
        "local_recovery",
        "image_build_progress",
        "remote_lanes",
        "campaigns",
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
