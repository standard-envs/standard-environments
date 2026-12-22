"""The one reconcile loop: which rows it starts, and that no row delays another."""

from __future__ import annotations

import asyncio
import contextlib
import gc
import logging
import shutil
from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from temporalio import workflow
from temporalio.api.enums.v1 import EventType
from temporalio.client import (
    WorkflowContinuedAsNewError,
    WorkflowExecutionStatus,
    WorkflowFailureError,
    WorkflowHistory,
)
from temporalio.exceptions import ApplicationError
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Replayer, UnsandboxedWorkflowRunner, Worker

from ge_core.config import TemporalSettings
from ge_worker.activities import _ACTIVITY_SWEEPS, JobActivities, start_dispatcher
from ge_worker.schedules import Kind, Sweep, housekeeping, reconcile_input, tick
from ge_worker.service import JobService
from ge_worker.settings import WorkerSettings
from ge_worker.workflows.housekeeping import HousekeepingInput
from ge_worker.workflows.payloads import DispatcherInput, ReconcileInput, ReconcileRow
from ge_worker.workflows.reconcile import (
    ADOPT_ITERATION_BOUND,
    RECONCILE_BOUND_FROM_CONFIGURE,
    ReconcileWorkflow,
    due_rows,
    wake_due,
)

#: Every optional row on, so no setting-gated row escapes a check.
ALL_ROWS = housekeeping(WorkerSettings())

#: Methods the fake child started, in order; the fake is unsandboxed to record them.
STARTED: list[str] = []
#: Workflow threads deliver row starts through each queue's owning test loop.
#: Each notice carries the parent run id recorded when that child started.
START_NOTICES: dict[str, tuple[asyncio.AbstractEventLoop, asyncio.Queue[str]]] = {}


@workflow.defn(name="HousekeepingWorkflow", sandboxed=False)
class _FakeHousekeeping:
    """The child the loop starts: records its method; `slow` never ends and
    `deadline` fails."""

    def __init__(self) -> None:
        """Keep a delayed failure pending until the test signals it."""
        self._fail = False

    @workflow.signal
    def fail(self) -> None:
        """Release a delayed failure."""
        self._fail = True

    @workflow.run
    async def run(self, request: HousekeepingInput) -> None:
        """Record the method; a `slow` sweep stays running, a `deadline` sweep fails."""
        STARTED.append(request.method)
        parent = workflow.info().parent
        if notice := START_NOTICES.get(request.method):
            owner_loop, queue = notice
            owner_loop.call_soon_threadsafe(
                queue.put_nowait, parent.run_id if parent is not None else ""
            )
        if request.method == "slow":
            await workflow.wait_condition(lambda: False)
        if request.method == "delayed-deadline":
            await workflow.wait_condition(lambda: self._fail)
        if request.method in {"deadline", "delayed-deadline"}:
            raise ApplicationError(
                "504 Deadline Exceeded", type="DeadlineExceeded", non_retryable=True
            )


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
    START_NOTICES.clear()
    DISPATCHER_EVENTS.clear()
    env = await WorkflowEnvironment.start_local(
        dev_server_existing_path=binary, ui=False
    )
    try:
        yield env
    finally:
        await env.shutdown()


QUEUE = "reconcile-test"
WORKFLOWS = [ReconcileWorkflow, _FakeHousekeeping, _FakeDispatcher]
#: Skipped ticks before a lowering `configure`. A loaded host's lost seconds advance
#: the server clock as skipped ticks do, so no bound test may read that clock.
LATE_TICKS = 12
#: The bound the lowering `configure` sets, and the ticks a run may start after it.
LOWERED_BOUND = 2


def _input(
    *rows: tuple[str, int], dispatcher_id: str = "", iterations: int = 180
) -> ReconcileInput:
    """A one-second-tick loop input over `(method, every_ticks)` rows."""
    return ReconcileInput(
        tick_seconds=1.0,
        deployment="prod",
        rows=[ReconcileRow(method, ticks, method) for method, ticks in rows],
        dispatcher_id=dispatcher_id,
        wake_every_ticks=1,
        iterations_per_run=iterations,
    )


@contextlib.asynccontextmanager
async def _running(temporal: WorkflowEnvironment, request: ReconcileInput):
    """A worker and the reconcile loop on *request*, ended with the block."""
    async with Worker(
        temporal.client,
        task_queue=QUEUE,
        workflows=WORKFLOWS,
        workflow_runner=UnsandboxedWorkflowRunner(),
    ):
        handle = await temporal.client.start_workflow(
            ReconcileWorkflow.run,
            request,
            id=f"reconcile.{uuid4()}",
            task_queue=QUEUE,
        )
        try:
            yield handle
        finally:
            await handle.terminate()


async def _dispatcher(temporal: WorkflowEnvironment, request: ReconcileInput) -> None:
    """Start the fake dispatcher the loop signals, under the id the input names."""
    await temporal.client.start_workflow(
        _FakeDispatcher.run,
        DispatcherInput(heartbeat_seconds=120.0),
        id=request.dispatcher_id,
        task_queue=QUEUE,
    )


# The tests assert `<= LOWERED_BOUND`, since the adopt-false test starts one timer
# after its signal. A run that ended on its own has no signal, so the helper counts
# every timer it started and the test fails.
def _ticks_after_last_signal(history: WorkflowHistory) -> int:
    """Timers a run started after its last signal: one per tick, whatever the clock."""
    ticks = 0
    for event in history.events:
        if event.event_type == EventType.EVENT_TYPE_WORKFLOW_EXECUTION_SIGNALED:
            ticks = 0
        elif event.event_type == EventType.EVENT_TYPE_TIMER_STARTED:
            ticks += 1
    return ticks


def test_a_row_is_due_exactly_once_per_period_and_a_late_tick_loses_none() -> None:
    """Over two periods of consecutive slots a row of N ticks is due twice, and a tick
    that wakes several slots late still runs each row whose period it crossed."""
    request = _input(("every", 1), ("third", 3), ("sixth", 6))
    start = datetime(2026, 11, 7, tzinfo=UTC)
    counts = {"every": 0, "third": 0, "sixth": 0}
    for slot in range(12):
        last = start + timedelta(seconds=slot)
        now = start + timedelta(seconds=slot + 1)
        for row in due_rows(request.rows, 1.0, last, now):
            counts[row.method] += 1
    assert counts == {"every": 12, "third": 4, "sixth": 2}
    late = due_rows(request.rows, 1.0, start, start + timedelta(seconds=7))
    assert sorted(row.method for row in late) == ["every", "sixth", "third"]
    assert due_rows(request.rows, 1.0, start, start + timedelta(seconds=0.5)) == []


def test_every_default_row_runs_at_least_as_often_as_before() -> None:
    """The shared tick, its finest row, still runs every registry row by its cadence."""
    seconds = tick(ALL_ROWS).total_seconds()
    assert seconds == 300.0
    cadence = {row.method: row.every.total_seconds() for row in ALL_ROWS}
    request = reconcile_input(ALL_ROWS, "prod", 120.0)
    for row in request.rows:
        assert row.every_ticks >= 1
        assert row.every_ticks * seconds <= cadence[row.method]
    ticks = {row.method: row.every_ticks for row in request.rows}
    assert "sweep_batch_status" not in ticks
    assert "sweep_live_previews" not in ticks
    assert "prepare_human_reviews" not in ticks
    assert "recover_image_build_progress" not in ticks
    assert "wake_gateway_sync_asks" not in ticks
    assert "reconcile_campaigns" not in ticks
    assert "reconcile_orphans" not in ticks
    assert "relaunch_review_runners" not in ticks
    assert "close_usage_attempts" not in ticks
    assert "refresh_credentials" not in ticks
    assert "sync_harness_releases" not in ticks
    assert "collect_orphaned_secrets" not in ticks
    assert "sync_workos_identities" not in ticks


def test_batch_status_sweep_schedule_is_removed() -> None:
    """The 10 s pass and separate local-recovery row are gone; one 5 min row remains."""
    rows = {row.schedule_id: row for row in ALL_ROWS}

    assert "batch-status-sweep" not in rows
    assert "local-recovery" not in rows
    assert rows["remote-lane-reconcile"].every == timedelta(minutes=5)


@pytest.mark.parametrize("finest", [300, 60])
def test_the_dispatcher_wake_is_a_signal_each_reconcile_not_a_registry_row(
    finest: int,
) -> None:
    """The loop signals the dispatcher once per reconcile period with no child row, also
    when a finer row makes it tick more often."""
    finer = Sweep(
        "finer",
        timedelta(seconds=finest),
        "finer",
        Kind.OUTSIDE_SYSTEM,
        "A second row, as fast as the case asks.",
    )
    rows = (*ALL_ROWS, finer)
    assert "wake_dispatcher" not in {row.method for row in ALL_ROWS}
    request = reconcile_input(rows, "prod", 120.0, "job-dispatcher.prod")
    assert request.dispatcher_id == "job-dispatcher.prod"
    assert request.tick_seconds == finest
    start = datetime(2026, 11, 7, tzinfo=UTC)
    woken = [
        minute
        for minute in range(30)
        if wake_due(
            request,
            start + timedelta(minutes=minute),
            start + timedelta(minutes=minute + 1),
        )
    ]
    assert woken == [4, 9, 14, 19, 24, 29]
    quiet = reconcile_input(ALL_ROWS, "prod", 120.0)
    assert not wake_due(quiet, start, start + timedelta(hours=1))


def test_every_registry_row_names_a_method_the_housekeeping_activity_can_run() -> None:
    """The activity resolves a row's method on the service, or on the activities when
    `_ACTIVITY_SWEEPS` names it; a typo would fail inside a workflow."""
    for row in ALL_ROWS:
        owner = JobActivities if row.method in _ACTIVITY_SWEEPS else JobService
        assert callable(getattr(owner, row.method, None)), row.method
    assert all(callable(getattr(JobActivities, name)) for name in _ACTIVITY_SWEEPS)


async def test_the_loop_starts_each_row_on_its_own_period(temporal) -> None:
    """A one-tick row starts every second and a three-tick row every third, the
    first tick starts nothing, and a row that is never due never starts."""
    request = _input(("every", 1), ("three", 3), ("never", 10**12))
    async with _running(temporal, request):
        await asyncio.sleep(8.5)
    assert 6 <= STARTED.count("every") <= 9
    assert 2 <= STARTED.count("three") <= 3
    assert "never" not in STARTED


async def test_a_row_still_running_is_skipped_not_stacked(temporal) -> None:
    """Later ticks find the `slow` child still open and start nothing."""
    async with _running(temporal, _input(("slow", 1))):
        await asyncio.sleep(4.5)
    assert STARTED.count("slow") == 1


async def test_a_slow_row_never_delays_another_row(temporal) -> None:
    """With a `slow` child never ending, `fast` still starts on every later tick."""
    async with _running(temporal, _input(("slow", 1), ("fast", 1))):
        await asyncio.sleep(4.5)
    assert STARTED.count("slow") == 1
    assert STARTED.count("fast") >= 3


async def test_folded_local_recovery_runs_even_when_remote_lane_scan_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Folded recovery steps respect pre/post-remote order and isolate errors."""
    order: list[str] = []
    service = AsyncMock()
    service.mark_revoked_runs.side_effect = lambda: order.append("local") or ([], [])
    service.mark_exited_supervisors.return_value = []
    service.held_heads.return_value = []
    service.prepare_human_reviews.side_effect = lambda: (
        order.append("human_reviews") or 0
    )
    service.recover_image_build_progress.side_effect = lambda: (
        order.append("image_build_progress") or 0
    )
    service.wake_gateway_sync_asks.side_effect = lambda: (
        order.append("gateway_sync_asks") or 0
    )
    service.reconcile_campaigns_residual.side_effect = lambda: (
        order.append("campaigns") or 0
    )
    service.close_usage_attempts.side_effect = lambda: order.append("usage_close") or 0
    service.maintain_activity_counts.side_effect = lambda: (
        order.append("activity_counts") or 0
    )
    service.relaunch_review_runners.side_effect = lambda: (
        order.append("review_runners") or 0
    )

    def fail_remote() -> None:
        """Record remote step order before failing."""
        order.append("remote")
        raise RuntimeError("provider failed")

    service.reconcile_remote_lanes.side_effect = fail_remote
    client = AsyncMock()
    client.list_workflows = lambda _query: _empty_async_iter()
    activities = JobActivities(service, client, TemporalSettings(), host_queue=None)
    monkeypatch.setattr(
        activities, "reconcile_orphans", lambda: _record_async(order, "orphans")
    )

    await activities.housekeeping("reconcile_remote_lanes")

    assert order == [
        "gateway_sync_asks",
        "local",
        "image_build_progress",
        "campaigns",
        "orphans",
        "usage_close",
        "activity_counts",
        "remote",
        "review_runners",
        "human_reviews",
    ]
    service.prepare_human_reviews.assert_awaited_once_with()
    service.recover_image_build_progress.assert_awaited_once_with()
    service.wake_gateway_sync_asks.assert_awaited_once_with()
    service.reconcile_campaigns_residual.assert_awaited_once_with()
    service.close_usage_attempts.assert_awaited_once_with()
    service.maintain_activity_counts.assert_awaited_once_with()
    service.relaunch_review_runners.assert_awaited_once_with()
    service.reconcile_remote_lanes.assert_awaited_once_with()


async def _record_async(order: list[str], name: str) -> int:
    """Append *name* inside an awaitable mock step."""
    order.append(name)
    return 0


async def _empty_async_iter():
    """Yield zero workflow executions for deleted-row listing in unit tests."""
    if False:
        yield None


async def test_a_failed_child_is_read_so_no_error_is_logged(temporal, caplog) -> None:
    """A failed child starts again on a later tick, a fast row keeps ticking, and no
    record at ERROR or above is logged for the failure."""
    caplog.set_level(logging.WARNING)
    async with _running(temporal, _input(("deadline", 1), ("fast", 1))):
        await asyncio.sleep(4.5)
    gc.collect()
    await asyncio.sleep(0.2)
    assert STARTED.count("deadline") > 1
    assert STARTED.count("fast") >= 3
    assert [r for r in caplog.records if r.levelno >= logging.ERROR] == []
    assert [
        r
        for r in caplog.records
        if r.levelno == logging.WARNING
        and "housekeeping child housekeeping-deadline.prod failed" in r.getMessage()
    ]


async def test_a_child_fails_after_its_parent_continues(temporal, caplog) -> None:
    """An abandoned child's late failure never reaches the closed run; the new run
    keeps starting fast rows without an unretrieved error or a parent warning."""
    caplog.set_level(logging.WARNING)
    owner_loop = asyncio.get_running_loop()
    notices: dict[str, asyncio.Queue[str]] = {
        method: asyncio.Queue() for method in ("delayed-deadline", "fast")
    }
    START_NOTICES.update(
        {method: (owner_loop, queue) for method, queue in notices.items()}
    )
    request = _input(("delayed-deadline", 1), ("fast", 1), iterations=2)
    async with asyncio.timeout(15), _running(temporal, request) as handle:
        await notices["delayed-deadline"].get()
        await notices["fast"].get()
        child = temporal.client.get_workflow_handle(
            "housekeeping-delayed-deadline.prod"
        )
        pending = await child.describe()
        assert pending.status == WorkflowExecutionStatus.RUNNING
        child = temporal.client.get_workflow_handle(child.id, run_id=pending.run_id)
        old = temporal.client.get_workflow_handle(
            handle.id, run_id=handle.first_execution_run_id
        )
        with pytest.raises(WorkflowContinuedAsNewError):
            await old.result(follow_runs=False)
        before = await old.fetch_history()
        starts = [
            event.start_child_workflow_execution_initiated_event_attributes
            for event in before.events
            if event.event_type
            == EventType.EVENT_TYPE_START_CHILD_WORKFLOW_EXECUTION_INITIATED
        ]
        assert starts and all(
            start.parent_close_policy == workflow.ParentClosePolicy.ABANDON
            for start in starts
        )
        await child.signal(_FakeHousekeeping.fail)
        with pytest.raises(WorkflowFailureError, match="Workflow execution failed"):
            await child.result()
        assert (await child.describe()).status == WorkflowExecutionStatus.FAILED
        fast_count = STARTED.count("fast")
        notices["fast"] = asyncio.Queue()
        START_NOTICES["fast"] = (owner_loop, notices["fast"])
        await notices["fast"].get()
        assert STARTED.count("fast") > fast_count
        latest = await temporal.client.get_workflow_handle(handle.id).describe()
        assert latest.status == WorkflowExecutionStatus.RUNNING
        assert latest.run_id != handle.first_execution_run_id
        after = await old.fetch_history()
        assert before.events == after.events
        assert not any(
            event.event_type == EventType.EVENT_TYPE_CHILD_WORKFLOW_EXECUTION_FAILED
            for event in after.events
        )
    gc.collect()
    assert [r for r in caplog.records if r.levelno >= logging.ERROR] == []
    assert not any(
        "housekeeping child housekeeping-delayed-deadline.prod failed" in r.getMessage()
        for r in caplog.records
    )


async def test_a_cancelled_child_is_not_logged_as_a_failure(temporal, caplog) -> None:
    """A child cancelled while its parent is open leaves no failure warning or
    unretrieved error, and fast rows keep starting."""
    caplog.set_level(logging.WARNING)
    owner_loop = asyncio.get_running_loop()
    slow_started: asyncio.Queue[str] = asyncio.Queue()
    fast_started: asyncio.Queue[str] = asyncio.Queue()
    START_NOTICES.update(
        {"slow": (owner_loop, slow_started), "fast": (owner_loop, fast_started)}
    )
    async with (
        asyncio.timeout(15),
        _running(temporal, _input(("slow", 1), ("fast", 1))) as handle,
    ):
        await slow_started.get()
        await fast_started.get()
        child = temporal.client.get_workflow_handle("housekeeping-slow.prod")
        pending = await child.describe()
        assert pending.status == WorkflowExecutionStatus.RUNNING
        child = temporal.client.get_workflow_handle(child.id, run_id=pending.run_id)
        await child.cancel()
        with pytest.raises(WorkflowFailureError, match="Workflow execution failed"):
            await child.result()
        assert (await child.describe()).status == WorkflowExecutionStatus.CANCELED
        fast_count = STARTED.count("fast")
        fast_started = asyncio.Queue()
        START_NOTICES["fast"] = (owner_loop, fast_started)
        await fast_started.get()
        assert STARTED.count("fast") > fast_count
        parent = await temporal.client.get_workflow_handle(handle.id).describe()
        assert parent.status == WorkflowExecutionStatus.RUNNING
        assert parent.run_id == handle.first_execution_run_id
        assert any(
            event.event_type == EventType.EVENT_TYPE_CHILD_WORKFLOW_EXECUTION_CANCELED
            for event in (await handle.fetch_history()).events
        )
    gc.collect()
    assert [r for r in caplog.records if r.levelno >= logging.ERROR] == []
    assert not any(
        "housekeeping child housekeeping-slow.prod failed" in r.getMessage()
        for r in caplog.records
    )


async def _events(count: int) -> list[str]:
    """The dispatcher's events once *count* of them have arrived."""
    for _ in range(100):
        if len(DISPATCHER_EVENTS) >= count:
            break
        await asyncio.sleep(0.05)
    return sorted(DISPATCHER_EVENTS)


async def test_the_loop_signals_a_running_dispatcher_and_starts_no_child(
    temporal,
) -> None:
    """The wake is one signal on each due tick: no `HousekeepingWorkflow` child is
    started for it."""
    request = _input(dispatcher_id=f"job-dispatcher-{uuid4()}")
    await _dispatcher(temporal, request)
    async with _running(temporal, request):
        await _events(4)
    assert DISPATCHER_EVENTS[0] == "start" and DISPATCHER_EVENTS.count("wake") >= 3
    assert STARTED == []


async def test_the_loop_revives_a_dispatcher_that_is_gone_through_the_wake_row(
    temporal,
) -> None:
    """A signal to a missing dispatcher fails `not found`; the isolated wake row then
    starts it."""
    request = _input(dispatcher_id=f"job-dispatcher-{uuid4()}")
    async with _running(temporal, request):
        await asyncio.sleep(3.5)
    assert STARTED and set(STARTED) == {"wake_dispatcher"}


async def test_a_stalled_sweep_does_not_hold_back_the_dispatcher_signal(
    temporal,
) -> None:
    """With a `slow` child never ending, every due tick still signals the dispatcher."""
    request = _input(("slow", 1), dispatcher_id=f"job-dispatcher-{uuid4()}")
    await _dispatcher(temporal, request)
    async with _running(temporal, request):
        await _events(4)
    assert STARTED.count("slow") == 1
    assert DISPATCHER_EVENTS.count("wake") >= 3


def test_the_production_input_runs_forty_ticks_per_run() -> None:
    """The input the deployment starts runs 40 ticks before continuing as new, so a
    run's history stays short (2026-11-20: a reconcile run at 217 KB)."""
    request = reconcile_input(ALL_ROWS, "prod", 120.0)
    assert request.iterations_per_run == 40


async def test_a_run_continues_as_new_without_losing_a_tick(temporal) -> None:
    """After `iterations_per_run` ticks the loop continues as new and carries the last
    tick over, so a one-tick row keeps starting once per second across the join."""
    request = _input(("every", 1), iterations=2)
    async with _running(temporal, request) as handle:
        await asyncio.sleep(7.5)
        latest = await temporal.client.get_workflow_handle(handle.id).describe()
        assert latest.status == WorkflowExecutionStatus.RUNNING
        assert latest.run_id != handle.first_execution_run_id
    assert 5 <= STARTED.count("every") <= 8


async def _one(notice: asyncio.Queue[str]) -> str:
    """The parent run carried on the next child's notice."""
    # Review (PR 2693), shown invalid: an empty queue raises on this first wait.
    # The 12 counts notices that arrived, so it is not twelve 30s timeouts.
    return await asyncio.wait_for(notice.get(), timeout=30)


async def _until_next_run(notice: asyncio.Queue[str], current: str) -> tuple[str, int]:
    """The next run, and how many further notices still belonged to *current*.
    The notice that names the next run is not part of that count."""
    # 2026-11-23: a hand-off that never came left this wait running.
    seen: list[str] = []
    for _ in range(12):
        run = await _one(notice)
        seen.append(run)
        if run != current:
            return run, len(seen) - 1
    raise AssertionError(seen)


async def test_a_hand_off_notice_is_not_another_start_of_this_run() -> None:
    """The notice that names the next run is the hand-off, not a further start.
    A list of every start taken when that run appears counts the hand-off too."""
    notice: asyncio.Queue[str] = asyncio.Queue()
    for run in ("current", "current", "next", "next", "later"):
        notice.put_nowait(run)
    await _one(notice)
    second, first_more = await _until_next_run(notice, "current")
    _, second_more = await _until_next_run(notice, second)
    assert second == "next"
    assert 1 + first_more == 2
    assert 1 + second_more == 2


# Review (PR 2469), shown invalid: one process runs one version of this loop.
# The recorded replay locks the pre-patch commands, and this test locks a run
# that adopts a lower count. Resuming a history recorded by the old code needs
# a second worker version, which this suite does not start.
async def test_a_configure_signal_cuts_the_run_already_in_its_loop() -> None:
    """A loop that opened on 6 ticks adopts 2 from configure, and the run it
    continues as new keeps that 2 instead of the range it started with."""
    STARTED.clear()
    START_NOTICES.clear()
    notice: asyncio.Queue[str] = asyncio.Queue()
    START_NOTICES["kept"] = (asyncio.get_running_loop(), notice)
    async with (
        await WorkflowEnvironment.start_time_skipping() as env,
        Worker(
            env.client,
            task_queue=QUEUE,
            workflows=WORKFLOWS,
            workflow_runner=UnsandboxedWorkflowRunner(),
        ),
    ):
        handle = await env.client.start_workflow(
            ReconcileWorkflow.run,
            _input(("kept", 1), iterations=6),
            id=f"reconcile.{uuid4()}",
            task_queue=QUEUE,
        )
        await _one(notice)
        await handle.signal(
            ReconcileWorkflow.configure, _input(("kept", 1), iterations=2)
        )
        second, first_more = await _until_next_run(
            notice, handle.first_execution_run_id
        )
        _, second_more = await _until_next_run(notice, second)
        # The opening iteration shares the start slot, so it starts no child.
        # i is already 2 when configure is adopted, and >= ends the run there.
        # Review (PR 2715), shown invalid: time skips only inside handle.result,
        # which this test does not await before the signal, so the run is still
        # in workflow.sleep and the loop has not moved on.
        assert 1 + first_more == 1, first_more
        assert 1 + second_more == 2, second_more
        first = await env.client.get_workflow_handle(
            handle.id, run_id=handle.first_execution_run_id
        ).fetch_history()
        markers = [
            event
            for event in first.events
            if event.event_type == EventType.EVENT_TYPE_MARKER_RECORDED
        ]
        # This tick records the configure patch and the adopt patch.
        recorded = "\n".join(str(event) for event in markers)
        assert len(markers) == 2, len(markers)
        assert "reconcile-bound-from-configure/" in recorded
        assert "reconcile-adopt-iteration-bound" in recorded
    START_NOTICES.clear()


async def test_a_late_configure_ends_a_run_past_the_new_count() -> None:
    """A lower count signaled after the loop has passed it ends the run on the
    next tick, and the run continued as new keeps that count."""
    STARTED.clear()
    START_NOTICES.clear()
    notice: asyncio.Queue[str] = asyncio.Queue()
    START_NOTICES["kept"] = (asyncio.get_running_loop(), notice)
    async with (
        await WorkflowEnvironment.start_time_skipping() as env,
        Worker(
            env.client,
            task_queue=QUEUE,
            workflows=WORKFLOWS,
            workflow_runner=UnsandboxedWorkflowRunner(),
        ),
    ):
        handle = await env.client.start_workflow(
            ReconcileWorkflow.run,
            _input(("kept", 1), iterations=6),
            id=f"reconcile.{uuid4()}",
            task_queue=QUEUE,
        )
        for _ in range(4):
            await _one(notice)
        await handle.signal(
            ReconcileWorkflow.configure, _input(("kept", 1), iterations=2)
        )
        second, first_more = await _until_next_run(
            notice, handle.first_execution_run_id
        )
        _, second_more = await _until_next_run(notice, second)
        assert 4 + first_more < 6, first_more
        assert 1 + second_more == 2, second_more
    START_NOTICES.clear()


async def test_a_configure_signal_swaps_the_registry_in_the_running_loop(
    temporal,
) -> None:
    """Startup hands the running loop its new rows: the old row stops, the new one
    starts, and the run is the same one."""
    async with _running(temporal, _input(("old", 1))) as handle:
        await asyncio.sleep(2.5)
        await handle.signal(ReconcileWorkflow.configure, _input(("new", 1)))
        await asyncio.sleep(3.5)
        latest = await temporal.client.get_workflow_handle(handle.id).describe()
        assert latest.run_id == handle.first_execution_run_id
    assert "old" in STARTED and "new" in STARTED
    assert "old" not in STARTED[STARTED.index("new") :]


async def test_wake_dispatcher_signals_a_running_dispatcher_and_starts_a_missing_one(
    temporal,
) -> None:
    """The revive row's activity starts a dispatcher that is gone and signals one that
    runs; startup starts one without a signal."""
    settings = TemporalSettings(
        control_task_queue=QUEUE,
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
        task_queue=QUEUE,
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


async def test_the_loop_recorded_on_a_local_server_still_replays() -> None:
    """A run recorded with child starts, dispatcher signals, a `configure` signal and a
    continue-as-new replays on the current code: the loop is long-lived, so a change
    to it that breaks this needs a `workflow.patched` branch."""
    recorded = Path(__file__).parent / "data" / "reconcile_loop_history.json"
    history = WorkflowHistory.from_json("reconcile-recorded", recorded.read_text())

    await Replayer(workflows=[ReconcileWorkflow]).replay_workflow(history)


async def test_a_configure_lowering_the_bound_ends_a_run_already_open() -> None:
    """A run opened at 180 ticks and configured to 2 after LATE_TICKS ticks starts at
    most 2 more ticks, not its 180 (a deploy's configure reaches a live run)."""
    request = _input(iterations=180)
    async with (
        await WorkflowEnvironment.start_time_skipping() as env,
        Worker(
            env.client,
            task_queue=QUEUE,
            workflows=WORKFLOWS,
            workflow_runner=UnsandboxedWorkflowRunner(),
        ),
    ):
        handle = await env.client.start_workflow(
            ReconcileWorkflow.run,
            request,
            id=f"reconcile.{uuid4()}",
            task_queue=QUEUE,
        )
        await env.sleep(timedelta(seconds=LATE_TICKS * request.tick_seconds))
        await handle.signal(
            ReconcileWorkflow.configure,
            replace(request, iterations_per_run=LOWERED_BOUND),
        )
        with pytest.raises(WorkflowContinuedAsNewError):
            await handle.result(follow_runs=False)
        history = await env.client.get_workflow_handle(
            handle.id, run_id=handle.result_run_id
        ).fetch_history()
        assert _ticks_after_last_signal(history) <= LOWERED_BOUND


async def test_a_live_configure_after_a_replayed_one_still_lowers_the_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A pre-patch `configure` replays with no marker. A live one after it must still
    lower the bound: the run hands over early, and its replay stays deterministic."""
    request = _input(iterations=180)
    real_patched = workflow.patched
    recorded: dict[str, bool] = {}
    pre_deploy = True

    def before_the_patch(patch_id: str) -> bool:
        """One id keeps its first result. The pre-deploy configure is the first id."""
        nonlocal pre_deploy
        if patch_id not in recorded:
            recorded[patch_id] = False if pre_deploy else real_patched(patch_id)
            pre_deploy = False
        return recorded[patch_id]

    monkeypatch.setattr(workflow, "patched", before_the_patch)
    async with (
        await WorkflowEnvironment.start_time_skipping() as env,
        Worker(
            env.client,
            task_queue=QUEUE,
            workflows=WORKFLOWS,
            workflow_runner=UnsandboxedWorkflowRunner(),
        ),
    ):
        handle = await env.client.start_workflow(
            ReconcileWorkflow.run,
            request,
            id=f"reconcile.{uuid4()}",
            task_queue=QUEUE,
        )
        await handle.signal(ReconcileWorkflow.configure, request)
        await env.sleep(timedelta(seconds=LATE_TICKS * request.tick_seconds))
        await handle.signal(
            ReconcileWorkflow.configure,
            replace(request, iterations_per_run=LOWERED_BOUND),
        )
        with pytest.raises(WorkflowContinuedAsNewError):
            await handle.result(follow_runs=False)
        configure_ids = [
            patch_id
            for patch_id in recorded
            if patch_id.startswith(f"{RECONCILE_BOUND_FROM_CONFIGURE}/")
        ]
        assert len(configure_ids) >= 2, recorded
        assert recorded[configure_ids[0]] is False
        # The handle follows the latest run, which is the continuation; read the first.
        history = await env.client.get_workflow_handle(
            handle.id, run_id=handle.result_run_id
        ).fetch_history()
        assert _ticks_after_last_signal(history) <= LOWERED_BOUND
    monkeypatch.setattr(workflow, "patched", real_patched)

    await Replayer(workflows=[ReconcileWorkflow]).replay_workflow(history)


async def test_the_live_configure_patch_lowers_the_bound_when_adopt_stays_false(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Adopt stays false, so only the live configure patch can end the run early.
    A false result on that patch keeps the original tick count."""
    request = _input(iterations=180)
    real_patched = workflow.patched
    recorded: dict[str, bool] = {}

    def before_the_patch(patch_id: str) -> bool:
        """The adopt id stays false.
        The first configure id stays false; a later one is live."""
        if patch_id == ADOPT_ITERATION_BOUND:
            return False
        if patch_id not in recorded:
            seen = any(
                item.startswith(f"{RECONCILE_BOUND_FROM_CONFIGURE}/")
                for item in recorded
            )
            recorded[patch_id] = False if not seen else real_patched(patch_id)
        return recorded[patch_id]

    monkeypatch.setattr(workflow, "patched", before_the_patch)
    async with (
        await WorkflowEnvironment.start_time_skipping() as env,
        Worker(
            env.client,
            task_queue=QUEUE,
            workflows=WORKFLOWS,
            workflow_runner=UnsandboxedWorkflowRunner(),
        ),
    ):
        handle = await env.client.start_workflow(
            ReconcileWorkflow.run,
            request,
            id=f"reconcile.{uuid4()}",
            task_queue=QUEUE,
        )
        await handle.signal(ReconcileWorkflow.configure, request)
        await env.sleep(timedelta(seconds=LATE_TICKS * request.tick_seconds))
        await handle.signal(
            ReconcileWorkflow.configure,
            replace(request, iterations_per_run=LOWERED_BOUND),
        )
        with pytest.raises(WorkflowContinuedAsNewError):
            await handle.result(follow_runs=False)
        configure_ids = [
            patch_id
            for patch_id in recorded
            if patch_id.startswith(f"{RECONCILE_BOUND_FROM_CONFIGURE}/")
        ]
        assert len(configure_ids) >= 2, recorded
        assert recorded[configure_ids[0]] is False
        assert recorded[configure_ids[-1]] is True
        history = await env.client.get_workflow_handle(
            handle.id, run_id=handle.result_run_id
        ).fetch_history()
        assert _ticks_after_last_signal(history) <= LOWERED_BOUND
    monkeypatch.setattr(workflow, "patched", real_patched)

    await Replayer(workflows=[ReconcileWorkflow]).replay_workflow(history)
