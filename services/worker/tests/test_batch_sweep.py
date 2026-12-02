"""Held Batch rows retry one per run group, a placement passes the turn on, and the
reconcile, never the sweep, wakes rows whose Batch job moved without an event (U6)."""

from __future__ import annotations

import itertools
import logging
import re
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from harbor_fixtures import job_result
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from temporalio.exceptions import ApplicationError
from test_job_submission import CollectCountingRunner, make_service
from look_at_support import _Client
from run_group_concurrency_support import _seed_capped_group

from ge_api.db.tables import (
    Analysis,
    JobSubmission,
    RunGroupAttemptCurrentExecution,
    RunGroupAttemptExecution,
    RunGroupJob,
)
from ge_api.services import pass_timing
from ge_core.adapters.gcp_batch_runner import ReconcileReport
from ge_core.config import TemporalSettings
from ge_core.gcp_batch.handle import BatchPhase, GcpBatchHandle
from ge_core.gcp_batch.testing import Harness, batch_settings
from ge_core.ports.runner import RunHandle, RunStatus
from ge_worker import service as service_module
from ge_worker.activities import JobActivities, job_workflow_id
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


def _ungrouped(**values: Any) -> JobSubmission:
    """A running gcpbatch row that belongs to no run group."""
    values.setdefault("job_id", uuid4())
    values.setdefault("kind", "harbor_run")
    return JobSubmission(
        status=RunStatus.RUNNING,
        environment="gcpbatch",
        harbor_job_config={"n_attempts": 1, "agents": [{"name": "nop"}]},
        max_attempts=3,
        deployment=DEPLOYMENT,
        workflow_run_id=RUN,
        **values,
    )


@pytest.fixture
async def held(session: AsyncSession, users: dict[str, str]) -> SimpleNamespace:
    """One run group with two held rows and one placed, plus a held row of no group."""
    now = datetime.now(UTC)
    _group, (first, second, placed) = await _seed_capped_group(
        session, submitted_by=users["contributor"], max_concurrency=3, count=3
    )
    _running(first, now - timedelta(minutes=5))
    _running(second, now - timedelta(minutes=2))
    _running(placed)
    alone = _ungrouped(placement_held_at=now - timedelta(minutes=1))
    session.add(alone)
    await session.flush()
    return SimpleNamespace(first=first, second=second, placed=placed, alone=alone)


async def _row(session: AsyncSession, job_id: UUID) -> JobSubmission:
    """The row as committed, not as this session last saw it."""
    row = await session.get(JobSubmission, job_id, populate_existing=True)
    assert row is not None
    return row






@pytest.fixture
async def ending(
    session: AsyncSession, users: dict[str, str], bundle_storage: Any, tmp_path: Path
) -> SimpleNamespace:
    """A group's two held rows over the whole service, for the older one to end."""
    runner = CollectCountingRunner(job_result([]))
    service = make_service(
        session, runner, data_dir=tmp_path / "data", storage=bundle_storage
    )
    service._services = replace(service._services, runners={"gcpbatch": runner})
    _group, (older, newer, _) = await _seed_capped_group(
        session, submitted_by=users["contributor"], max_concurrency=3, count=3
    )
    now = datetime.now(UTC)
    harness = Harness(tmp_path)
    for job, minutes in ((older, 5), (newer, 2)):
        _running(job, now - timedelta(minutes=minutes))
        job.deployment = service.deployment
        handle = await harness.launch(harness.spec(job.job_id))
        job.external_ref = handle.external_ref
    await session.commit()
    # The look_at trigger marked the seed writes; every row starts unmarked.
    await session.execute(sa.update(JobSubmission).values(look_at=None))
    await session.commit()
    return SimpleNamespace(service=service, runner=runner, older=older, newer=newer)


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










@pytest.fixture
async def batch(session: AsyncSession, tmp_path: Path) -> SimpleNamespace:
    """Two running rows whose Batch jobs succeeded: one before the previous
    reconcile pass, one after it; handles as the runner writes them."""
    h = Harness(tmp_path)
    jobs = []
    for _ in range(2):
        spec = h.spec()
        handle = await h.launch(spec)
        session.add(_ungrouped(job_id=spec.job_id, external_ref=handle.external_ref))
        jobs.append(spec.job_id)
    await session.flush()
    now = datetime.now(UTC)
    old, fresh = jobs
    h.batch.set_state(
        h.job_name(old, BatchPhase.AGENT), "SUCCEEDED", at=now - timedelta(minutes=10)
    )
    h.batch.set_state(
        h.job_name(fresh, BatchPhase.AGENT),
        "SUCCEEDED",
        at=now - timedelta(seconds=30),
    )
    return SimpleNamespace(h=h, runner=h.runner, old=old, fresh=fresh)


























def _ticking(monkeypatch: pytest.MonkeyPatch) -> None:
    """Move `pass_timing`'s clock 1 ms per read, so a step that ran reads above 0."""
    ticks = itertools.count()
    monkeypatch.setattr(
        pass_timing, "time", SimpleNamespace(monotonic=lambda: next(ticks) / 1000)
    )


def _timed(row: str, result: str, counts: str, steps: tuple[str, ...]) -> str:
    """A pattern for the whole line of a run of *row*: the unchanged `row= ms= result=`
    prefix, then *counts* as written and each of *steps* above 0 ms."""
    ran = "".join(rf" {step}_ms=[1-9]\d*" for step in steps)
    return rf"housekeeping row={row} ms=\d+ result={result} {counts}{ran}"


async def _housekeeping_line(
    activities: JobActivities, row: str, caplog: pytest.LogCaptureFixture
) -> str:
    """Run *row* as its Schedule does and return the one line the run logged."""
    with caplog.at_level(logging.INFO, logger="ge_worker.activities"):
        await activities.housekeeping(row)
    (line,) = [
        record.getMessage()
        for record in caplog.records
        if record.getMessage().startswith("housekeeping row=")
    ]
    return line
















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
        reconcile_remote_lanes=remote,
    )
    activities = JobActivities(
        service,  # type: ignore[arg-type]
        _Client(),
        TemporalSettings(),
        host_queue=None,
    )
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
    activities = JobActivities(service, _Client(), TemporalSettings(), host_queue=None)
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
