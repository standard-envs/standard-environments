"""Housekeeping Schedules and the orphan reconciler, against a real local server."""

from __future__ import annotations

import shutil
from collections.abc import AsyncIterator
from datetime import timedelta
from uuid import uuid4

import pytest
from temporalio import workflow
from temporalio.client import Client
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import UnsandboxedWorkflowRunner, Worker

from ge_api.db.tables import JobSubmission
from ge_core.config import TemporalSettings
from ge_core.ports.runner import RunStatus
from ge_worker.activities import JobActivities, job_workflow_id
from ge_worker.schedules import ensure_schedules, housekeeping
from ge_worker.settings import WorkerSettings

#: The host queue a test worker resolved at startup.
HOST_QUEUE = "ge-runs-local-test"


@pytest.fixture
async def temporal() -> AsyncIterator[WorkflowEnvironment]:
    binary = shutil.which("temporal")
    if binary is None:
        pytest.skip("the temporal CLI (mise.toml) is not installed")
    env = await WorkflowEnvironment.start_local(
        dev_server_existing_path=binary, ui=False
    )
    try:
        yield env
    finally:
        await env.shutdown()


async def _schedule_ids(client: Client) -> set[str]:
    return {entry.id async for entry in await client.list_schedules()}


async def test_starting_twice_leaves_one_schedule_per_row(temporal) -> None:
    settings = WorkerSettings(reconcile_interval_seconds=300)
    await ensure_schedules(temporal.client, "ge-runs-control", settings)
    await ensure_schedules(temporal.client, "ge-runs-control", settings)

    rows = housekeeping(settings)
    assert await _schedule_ids(temporal.client) == {row.schedule_id for row in rows}
    described = await temporal.client.get_schedule_handle(
        "credential-refresh"
    ).describe()
    assert described.schedule.spec.intervals[0].every == timedelta(seconds=300)


async def test_a_disabled_estate_sweep_is_never_scheduled(temporal) -> None:
    await ensure_schedules(
        temporal.client,
        "ge-runs-control",
        WorkerSettings(reconcile_interval_seconds=0),
    )

    assert "remote-lane-reconcile" not in await _schedule_ids(temporal.client)


async def test_a_sweep_the_settings_disable_is_removed(temporal) -> None:
    """Schedules outlive the process that made them; a row gone from
    `housekeeping(settings)` must not keep firing on its old cadence."""
    await ensure_schedules(
        temporal.client,
        "ge-runs-control",
        WorkerSettings(reconcile_interval_seconds=300),
    )
    assert "remote-lane-reconcile" in await _schedule_ids(temporal.client)

    disabled = WorkerSettings(reconcile_interval_seconds=0)
    await ensure_schedules(temporal.client, "ge-runs-control", disabled)

    assert await _schedule_ids(temporal.client) == {
        row.schedule_id for row in housekeeping(disabled)
    }


@workflow.defn(name="JobWorkflow")
class _Parked:
    @workflow.run
    async def run(self, _request: dict) -> None:
        await workflow.wait_condition(lambda: False)


async def test_orphan_reconcile_releases_only_rows_whose_workflow_is_gone(
    temporal, session, users
) -> None:
    from test_durability import FakeRunner, make_service

    from ge_worker.testing import run_id_for

    service = make_service(session, FakeRunner(), WorkerSettings())
    orphan = JobSubmission(
        job_id=uuid4(),
        kind="harbor_run",
        status=RunStatus.RUNNING,
        external_ref="4242",
        harbor_job_config={},
    )
    live = JobSubmission(
        job_id=uuid4(),
        kind="harbor_run",
        status=RunStatus.RUNNING,
        external_ref="4243",
        harbor_job_config={},
    )
    orphan.workflow_run_id = run_id_for(orphan.job_id)
    live.workflow_run_id = run_id_for(live.job_id)
    session.add_all([orphan, live])
    await session.commit()
    # Unsandboxed: this module imports the API, which a sandbox refuses to load.
    async with Worker(
        temporal.client,
        task_queue="orphan-test",
        workflows=[_Parked],
        workflow_runner=UnsandboxedWorkflowRunner(),
    ):
        await temporal.client.start_workflow(
            "JobWorkflow",
            {},
            id=job_workflow_id(live.job_id),
            task_queue="orphan-test",
        )
        activities = JobActivities(
            service, temporal.client, TemporalSettings(), host_queue=HOST_QUEUE
        )

        released = await activities.reconcile_orphans()

    await session.refresh(orphan)
    await session.refresh(live)
    assert released == 1
    assert orphan.workflow_run_id is None
    assert live.workflow_run_id == run_id_for(live.job_id)


def test_a_retry_skipped_under_its_groups_lock_waits_at_most_a_minute() -> None:
    """Siblings of one run group finish together; `finish` skips a group another
    finish holds (`skip_locked`), and the sweep is what evaluates those sources."""
    rows = {row.schedule_id: row for row in housekeeping(WorkerSettings())}

    assert rows["automatic-retry-sweep"].every <= timedelta(minutes=1)
