"""Held Batch rows retry one per run group, a placement passes the turn on, and the
reconcile, never the sweep, wakes rows whose Batch job moved without an event (U6)."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from look_at_support import _Client
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.tables import (
    JobSubmission,
)
from ge_core.config import TemporalSettings
from ge_core.ports.runner import RunStatus
from ge_worker.activities import JobActivities
from ge_worker.service import JobService
from ge_worker.settings import WorkerSettings

DEPLOYMENT = "sweep-test"
RUN = "run-1"


BATCH_SUBSCRIPTION = (
    "projects/general-envs-poc-20260824/subscriptions/ge-batch-events-prod"
)


def _service(
    session: AsyncSession,
    runners: dict[str, Any] | None = None,
    subscription: str | None = BATCH_SUBSCRIPTION,
) -> Any:
    """The real service methods over the test's savepoint-bound connection, on a stack
    that reads *subscription* (prod's shape by default)."""
    service: Any = JobService.__new__(JobService)
    service._sessionmaker = async_sessionmaker(
        bind=session.bind,
        expire_on_commit=False,
        join_transaction_mode="create_savepoint",
    )
    service._settings = WorkerSettings(
        _env_file=None,  # type: ignore[call-arg]
        poll_interval_seconds=10.0,
        reconcile_interval_seconds=300,
        batch_events_subscription=subscription,
    )
    service._services = SimpleNamespace(
        settings=SimpleNamespace(
            deployment=DEPLOYMENT,
            runner=SimpleNamespace(environment=SimpleNamespace(value="docker")),
        ),
        runner=None,
        runners=runners or {},
    )
    return service


def _running(job: JobSubmission, held_at: datetime | None = None) -> None:
    """Make a seeded sibling a running row this deployment owns."""
    job.status = RunStatus.RUNNING
    job.deployment = DEPLOYMENT
    job.workflow_run_id = RUN
    job.placement_held_at = held_at


async def _row(session: AsyncSession, job_id: UUID) -> JobSubmission:
    """The row as committed, not as this session last saw it."""
    row = await session.get(JobSubmission, job_id, populate_existing=True)
    assert row is not None
    return row


async def _end(session: AsyncSession, case: SimpleNamespace, how: str) -> None:
    """End the older row by the workflow's own steps, up to its `finish`."""
    job_id = case.older.job_id
    if how == "cancelled":
        case.older.cancel_requested_at = datetime.now(UTC)
        await session.commit()
        await case.service.cancel(job_id, RUN)
    else:
        case.runner.status_value = RunStatus.FAILED
        await case.service.poll_once(job_id, RUN, arm=True, woken=[])
    await case.service.terminalize(job_id, RUN)


async def test_reconcile_isolates_local_recovery_and_remote_lane_failures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failure in one folded recovery step never skips the other."""
    remote = AsyncMock(return_value=None)
    service = SimpleNamespace(
        prepare_human_reviews=AsyncMock(return_value=0),
        recover_image_build_progress=AsyncMock(return_value=0),
        wake_gateway_sync_asks=AsyncMock(return_value=0),
        reconcile_campaigns_residual=AsyncMock(return_value=0),
        close_usage_attempts=AsyncMock(return_value=0),
        close_refinement_jobs=AsyncMock(return_value=None),
        relaunch_review_runners=AsyncMock(return_value=0),
        maintain_activity_counts=AsyncMock(return_value=0),
        wake_run_end_events=AsyncMock(return_value=0),
        date_closed_accounts=AsyncMock(return_value=0),
        wake_data_removals=AsyncMock(return_value=0),
        remove_kept_workflows=AsyncMock(return_value=0),
        reconcile_remote_lanes=remote,
    )
    activities = JobActivities(
        service,  # type: ignore[arg-type]
        _Client(),
        TemporalSettings(),
        host_queue=None,
    )
    monkeypatch.setattr(activities, "reconcile_orphans", AsyncMock(return_value=0))
    monkeypatch.setattr(
        activities, "recover_local", AsyncMock(side_effect=RuntimeError("local down"))
    )

    assert await activities.reconcile_remote_lanes() == 0
    remote.assert_awaited_once_with()

    local = AsyncMock(return_value=3)
    monkeypatch.setattr(activities, "recover_local", local)
    service.reconcile_remote_lanes = AsyncMock(
        side_effect=RuntimeError("provider down")
    )
    assert await activities.reconcile_remote_lanes() == 3
    local.assert_awaited_once_with()


async def test_reconcile_at_zero_interval_runs_local_recovery_and_skips_remote_scans(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`reconcile_interval_seconds=0` keeps local recovery on and skips providers."""
    from ge_worker import runner_build_events

    publish = AsyncMock()
    monkeypatch.setattr(runner_build_events, "publish_build_reconcile", publish)
    service = JobService.__new__(JobService)
    service._settings = WorkerSettings(
        deployment_name=DEPLOYMENT, reconcile_interval_seconds=0
    )
    service._maybe_reconcile_remote_lanes = AsyncMock()  # type: ignore[method-assign]
    service.mark_batch_looks = AsyncMock()  # type: ignore[method-assign]
    service.mark_revoked_runs = AsyncMock(return_value=([], []))  # type: ignore[method-assign]
    service.mark_exited_supervisors = AsyncMock(return_value=[])  # type: ignore[method-assign]
    held_id = uuid4()
    service.held_heads = AsyncMock(return_value=[held_id])  # type: ignore[method-assign]
    service.reconcile_campaigns_residual = AsyncMock(return_value=0)  # type: ignore[method-assign]
    service.close_usage_attempts = AsyncMock(return_value=0)  # type: ignore[method-assign]
    service.relaunch_review_runners = AsyncMock(return_value=0)  # type: ignore[method-assign]
    service.maintain_activity_counts = AsyncMock(return_value=0)  # type: ignore[method-assign]
    service.wake_run_end_events = AsyncMock(return_value=0)  # type: ignore[method-assign]
    service.date_closed_accounts = AsyncMock(return_value=0)  # type: ignore[method-assign]
    service.wake_data_removals = AsyncMock(return_value=0)  # type: ignore[method-assign]
    service.remove_kept_workflows = AsyncMock(return_value=0)  # type: ignore[method-assign]
    activities = JobActivities(service, _Client(), TemporalSettings(), host_queue=None)
    reconcile_orphans = AsyncMock(return_value=0)
    monkeypatch.setattr(activities, "reconcile_orphans", reconcile_orphans)
    monkeypatch.setattr(activities, "wake_deleted_rows", AsyncMock(return_value=0))
    woken_ids: list[list[UUID]] = []

    async def fake_wake(ids: list[Any], *_args: Any, **_kwargs: Any) -> int:
        """Record non-empty wake batches without touching Postgres."""
        if ids:
            woken_ids.append(list(ids))
        return len(ids)

    monkeypatch.setattr(activities, "wake", fake_wake)

    woken = await activities.reconcile_remote_lanes()

    assert woken == 1
    assert woken_ids == [[held_id]]
    publish.assert_not_awaited()
    service._maybe_reconcile_remote_lanes.assert_not_awaited()
    service.mark_batch_looks.assert_not_awaited()
    reconcile_orphans.assert_awaited_once_with()
    service.close_usage_attempts.assert_awaited_once_with()
    service.relaunch_review_runners.assert_awaited_once_with()
