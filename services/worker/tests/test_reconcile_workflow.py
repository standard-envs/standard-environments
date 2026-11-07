"""The one reconcile tick: which rows it starts, and that no row delays another."""

from __future__ import annotations

import asyncio
import shutil
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from temporalio import workflow
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import UnsandboxedWorkflowRunner, Worker

from ge_core.config import TemporalSettings
from ge_worker.activities import _ACTIVITY_SWEEPS, JobActivities, start_dispatcher
from ge_worker.schedules import housekeeping, reconcile_input, tick
from ge_worker.service import JobService
from ge_worker.settings import WorkerSettings
from ge_worker.workflows.housekeeping import HousekeepingInput
from ge_worker.workflows.payloads import DispatcherInput, ReconcileInput, ReconcileRow
from ge_worker.workflows.reconcile import ReconcileWorkflow, due_rows, wake_due

#: Every optional row on, so no setting-gated row escapes a check.
ALL_ROWS = housekeeping(WorkerSettings(usage_close_enabled=True))

#: Methods the fake child started, in order; the fake is unsandboxed to record them.
STARTED: list[str] = []


@workflow.defn(name="HousekeepingWorkflow", sandboxed=False)
class _FakeHousekeeping:
    """The child a tick starts: records its method, and `slow` never ends."""

    @workflow.run
    async def run(self, request: HousekeepingInput) -> None:
        """Record the method; a `slow` sweep stays running until the test ends."""
        STARTED.append(request.method)
        if request.method == "slow":
            await workflow.wait_condition(lambda: False)


#: What the fake dispatcher saw: one "start" per run, one "wake" per signal.
DISPATCHER_EVENTS: list[str] = []


@workflow.defn(name="JobDispatcherWorkflow", sandboxed=False)
class _FakeDispatcher:
    """A dispatcher that records its start and every `wake` signal."""

    @workflow.signal
    def wake(self) -> None:
        """Record the signal."""
        DISPATCHER_EVENTS.append("wake")

    @workflow.run
    async def run(self, request: DispatcherInput) -> None:
        """Record the start and stay running."""
        DISPATCHER_EVENTS.append("start")
        await workflow.wait_condition(lambda: False)


@pytest.fixture
async def temporal() -> AsyncIterator[WorkflowEnvironment]:
    """A local Temporal server, or a skip when the CLI is not installed."""
    binary = shutil.which("temporal")
    if binary is None:
        pytest.skip("the temporal CLI (mise.toml) is not installed")
    STARTED.clear()
    DISPATCHER_EVENTS.clear()
    env = await WorkflowEnvironment.start_local(
        dev_server_existing_path=binary, ui=False
    )
    try:
        yield env
    finally:
        await env.shutdown()


def _input(*rows: tuple[str, int], dispatcher_id: str = "") -> ReconcileInput:
    """A tick input over `(method, every_ticks)` rows."""
    return ReconcileInput(
        tick_seconds=10.0,
        deployment="prod",
        rows=[ReconcileRow(method, ticks, method) for method, ticks in rows],
        dispatcher_id=dispatcher_id,
        wake_every_ticks=1,
    )


async def _tick(env: WorkflowEnvironment, queue: str, request: ReconcileInput) -> int:
    """Run one tick to its end; how many children it started."""
    return await env.client.execute_workflow(
        ReconcileWorkflow.run,
        request,
        id=f"reconcile-{uuid4()}",
        task_queue=queue,
    )


def test_a_row_is_due_exactly_once_per_period_and_the_every_tick_row_always() -> None:
    """Over two periods of consecutive slots a row of N ticks is due twice."""
    request = _input(("every", 1), ("third", 3), ("sixth", 6))
    start = datetime(2026, 11, 7, tzinfo=UTC)
    counts = {"every": 0, "third": 0, "sixth": 0}
    for slot in range(12):
        at = start + timedelta(seconds=10 * slot)
        for row in due_rows(request.rows, request.tick_seconds, at):
            counts[row.method] += 1
    assert counts == {"every": 12, "third": 4, "sixth": 2}


def test_every_default_row_runs_at_least_as_often_as_before() -> None:
    """Each row keeps its cadence: ticks times the tick never exceeds its old period."""
    seconds = tick(ALL_ROWS).total_seconds()
    assert seconds == 10.0
    cadence = {row.method: row.every.total_seconds() for row in ALL_ROWS}
    request = reconcile_input(ALL_ROWS, "prod", 120.0)
    for row in request.rows:
        assert row.every_ticks >= 1
        assert row.every_ticks * seconds <= cadence[row.method]
    ticks = {row.method: row.every_ticks for row in request.rows}
    assert ticks["sweep_batch_status"] == 1
    assert ticks["sweep_live_previews"] == 3
    assert ticks["prepare_human_reviews"] == 6
    assert ticks["refresh_credentials"] == 30
    assert ticks["sync_harness_releases"] == 360
    assert ticks["close_usage_attempts"] == 2160
    assert ticks["collect_orphaned_secrets"] == 60480


def test_the_dispatcher_nudge_is_a_signal_every_third_tick_not_a_registry_row() -> None:
    """The 30 s nudge no longer starts a child: it is the tick's own signal."""
    assert "wake_dispatcher" not in {row.method for row in ALL_ROWS}
    request = reconcile_input(ALL_ROWS, "prod", 120.0, "job-dispatcher.prod")
    assert (request.dispatcher_id, request.wake_every_ticks) == (
        "job-dispatcher.prod",
        3,
    )
    start = datetime(2026, 11, 7, tzinfo=UTC)
    woken = [
        slot
        for slot in range(12)
        if wake_due(request, start + timedelta(seconds=10 * slot))
    ]
    assert len(woken) == 4 and woken[1] - woken[0] == 3
    assert not wake_due(reconcile_input(ALL_ROWS, "prod", 120.0), start)


def test_every_registry_row_names_a_method_the_housekeeping_activity_can_run() -> None:
    """The activity resolves a row's method on the service, or on the activities when
    `_ACTIVITY_SWEEPS` names it; a typo would fail inside a workflow."""
    for row in ALL_ROWS:
        owner = JobActivities if row.method in _ACTIVITY_SWEEPS else JobService
        assert callable(getattr(owner, row.method, None)), row.method
    assert all(callable(getattr(JobActivities, name)) for name in _ACTIVITY_SWEEPS)


async def test_a_tick_starts_the_rows_due_on_its_slot(temporal) -> None:
    """The tick starts exactly the rows `due_rows` names for its own start time."""
    request = _input(("every", 1), ("two", 2), ("three", 3), ("never", 10**12))
    async with Worker(
        temporal.client,
        task_queue="reconcile-test",
        workflows=[ReconcileWorkflow, _FakeHousekeeping],
        workflow_runner=UnsandboxedWorkflowRunner(),
    ):
        handle = await temporal.client.start_workflow(
            ReconcileWorkflow.run,
            request,
            id=f"reconcile-{uuid4()}",
            task_queue="reconcile-test",
        )
        started = await handle.result()
        at = (await handle.describe()).start_time
    expected = [row.method for row in due_rows(request.rows, 10.0, at)]
    assert "every" in expected and "never" not in expected
    assert started == len(expected)
    for _ in range(100):
        if len(STARTED) >= len(expected):
            break
        await asyncio.sleep(0.05)
    assert sorted(STARTED) == sorted(expected)


async def test_a_row_still_running_is_skipped_not_stacked(temporal) -> None:
    """A second tick finds the first tick's `slow` child open and starts nothing."""
    request = _input(("slow", 1))
    async with Worker(
        temporal.client,
        task_queue="reconcile-test",
        workflows=[ReconcileWorkflow, _FakeHousekeeping],
        workflow_runner=UnsandboxedWorkflowRunner(),
    ):
        first = await _tick(temporal, "reconcile-test", request)
        await asyncio.sleep(0.5)
        second = await _tick(temporal, "reconcile-test", request)
    assert (first, second) == (1, 0)
    assert STARTED.count("slow") == 1


async def test_a_slow_row_never_delays_another_row(temporal) -> None:
    """With a `slow` child still open, the next tick ends at once and starts `fast`."""
    request = _input(("slow", 1), ("fast", 1))
    async with Worker(
        temporal.client,
        task_queue="reconcile-test",
        workflows=[ReconcileWorkflow, _FakeHousekeeping],
        workflow_runner=UnsandboxedWorkflowRunner(),
    ):
        await _tick(temporal, "reconcile-test", request)
        await asyncio.sleep(0.5)
        second = await asyncio.wait_for(_tick(temporal, "reconcile-test", request), 10)
        await asyncio.sleep(0.5)
    assert second == 1
    assert STARTED.count("fast") == 2 and STARTED.count("slow") == 1


async def _events(count: int) -> list[str]:
    """The dispatcher's events once *count* of them have arrived."""
    for _ in range(100):
        if len(DISPATCHER_EVENTS) >= count:
            break
        await asyncio.sleep(0.05)
    return sorted(DISPATCHER_EVENTS)


async def test_wake_dispatcher_signals_a_running_dispatcher_and_starts_a_missing_one(
    temporal,
) -> None:
    """The nudge starts a dispatcher that is gone and signals one that runs; startup
    starts one without a signal."""
    settings = TemporalSettings(
        control_task_queue="reconcile-test",
        dispatcher_workflow_id=f"job-dispatcher-{uuid4()}",
    )
    activities = JobActivities(
        SimpleNamespace(heartbeat_seconds=120.0),  # type: ignore[arg-type]
        temporal.client,
        settings,
        host_queue=None,
    )
    async with Worker(
        temporal.client,
        task_queue="reconcile-test",
        workflows=[_FakeDispatcher],
        workflow_runner=UnsandboxedWorkflowRunner(),
    ):
        await activities.wake_dispatcher()
        await activities.wake_dispatcher()
        woken = await _events(3)
        DISPATCHER_EVENTS.clear()
        await start_dispatcher(temporal.client, settings, 120.0)
        quiet = await _events(1)
    assert woken == ["start", "wake", "wake"]
    assert quiet == []


async def _tick_with_dispatcher(
    temporal: WorkflowEnvironment, request: ReconcileInput, *, running: bool
) -> int:
    """One tick against a fake dispatcher that is running or never started."""
    async with Worker(
        temporal.client,
        task_queue="reconcile-test",
        workflows=[ReconcileWorkflow, _FakeHousekeeping, _FakeDispatcher],
        workflow_runner=UnsandboxedWorkflowRunner(),
    ):
        if running:
            await temporal.client.start_workflow(
                _FakeDispatcher.run,
                DispatcherInput(heartbeat_seconds=120.0),
                id=request.dispatcher_id,
                task_queue="reconcile-test",
            )
        started = await _tick(temporal, "reconcile-test", request)
        await asyncio.sleep(1)
    return started


async def test_a_tick_signals_a_running_dispatcher_and_starts_no_child(
    temporal,
) -> None:
    """The nudge is one signal: no `HousekeepingWorkflow` child is started for it."""
    request = _input(dispatcher_id=f"job-dispatcher-{uuid4()}")
    started = await _tick_with_dispatcher(temporal, request, running=True)
    assert started == 0
    assert STARTED == []
    assert DISPATCHER_EVENTS == ["start", "wake"]


async def test_a_tick_revives_a_dispatcher_that_is_gone_through_the_wake_row(
    temporal,
) -> None:
    """A signal to a missing dispatcher fails `not found`; the isolated wake row then
    starts it, as the 30 s row did before."""
    request = _input(dispatcher_id=f"job-dispatcher-{uuid4()}")
    started = await _tick_with_dispatcher(temporal, request, running=False)
    assert started == 1
    assert STARTED == ["wake_dispatcher"]


async def test_a_stalled_sweep_does_not_hold_back_the_dispatcher_signal(
    temporal,
) -> None:
    """With a `slow` child never ending, the next tick still signals the dispatcher."""
    request = _input(("slow", 1), dispatcher_id=f"job-dispatcher-{uuid4()}")
    async with Worker(
        temporal.client,
        task_queue="reconcile-test",
        workflows=[ReconcileWorkflow, _FakeHousekeeping, _FakeDispatcher],
        workflow_runner=UnsandboxedWorkflowRunner(),
    ):
        await temporal.client.start_workflow(
            _FakeDispatcher.run,
            DispatcherInput(heartbeat_seconds=120.0),
            id=request.dispatcher_id,
            task_queue="reconcile-test",
        )
        await _tick(temporal, "reconcile-test", request)
        await asyncio.sleep(0.5)
        await asyncio.wait_for(_tick(temporal, "reconcile-test", request), 10)
        woken = await _events(3)
    assert STARTED.count("slow") == 1
    assert woken == ["start", "wake", "wake"]
