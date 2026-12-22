"""`JobWorkflow` and the dispatcher follow the row: step order, fencing, and history."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any
from uuid import uuid4

import pytest
from temporalio import activity, workflow
from temporalio.client import (
    WorkflowContinuedAsNewError,
    WorkflowHandle,
    WorkflowHistory,
)
from temporalio.exceptions import ApplicationError
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from ge_cli_core.scrubber import scrub
from ge_worker.activities import boundary
from ge_worker.workflows.dispatcher import (
    _RETRY as _DISPATCH_RETRY,
)
from ge_worker.workflows.dispatcher import (
    PASS_ACTIVITIES,
    JobDispatcherWorkflow,
)
from ge_worker.workflows.job_workflow import JobWorkflow
from ge_worker.workflows.payloads import (
    DispatcherInput,
    JobInput,
    JobLook,
    JobState,
    JobStep,
    Phase,
)

CANARY = "sk-ant-api03-" + "Q7" * 24

#: The host queue a test worker resolved at startup.
HOST_QUEUE = "ge-runs-local-test"


class FakeRow:
    """One `job_submissions` row, moved the way each real step moves it."""

    def __init__(self, phase: Phase, *, owner: str | None = None) -> None:
        """Start the row at *phase* with nothing recorded."""
        self.phase = phase
        self.not_before: datetime | None = None
        self.owner = owner
        self.calls: list[str] = []
        self.launch_error: str | None = None
        #: Steps that leave the row where it was this many times first.
        self.stuck: dict[str, int] = {}
        #: Due times the workflow armed, as workflow-clock instants, in order.
        self.dues: list[datetime] = []
        self.armed = asyncio.Event()
        #: Stand in for the dispatcher's admit pass, which wakes the row it claims.
        self.auto_wake = True
        #: Where `job_state` says the finishing steps run, and where they ran.
        self.finish_queue: str | None = None
        self.finished_on: list[str] = []
        self.finish_timeout: timedelta | None = None

    def _record(self, name: str) -> bool:
        self.calls.append(name)
        remaining = self.stuck.get(name, 0)
        if remaining:
            self.stuck[name] = remaining - 1
            return False
        return True

    @activity.defn(name="job_bind")
    async def bind(self, step: JobStep) -> bool:
        self.calls.append("bind")
        self.owner = self.owner or step.run_id
        return self.owner == step.run_id

    @activity.defn(name="job_state")
    async def state(self, step: JobStep) -> JobState:
        """Return the row's phase, due time and finish queue."""
        return JobState(self.phase, self.not_before, self.finish_queue)

    async def _wake(self) -> None:
        """Signal this activity's workflow, as the dispatcher's waker would."""
        if self.auto_wake:
            info = activity.info()
            await activity.client().get_workflow_handle(info.workflow_id).signal("wake")

    @activity.defn(name="job_mark_waiting")
    async def mark_waiting(self, step: JobStep) -> None:
        # The dispatcher admits the row while the workflow waits for `wake`.
        self.calls.append("mark_waiting")
        self.phase = Phase.LAUNCH
        await self._wake()

    def arm(self, due: datetime) -> None:
        """Record a due time for `_due_waker` to wake the workflow at."""
        self.dues.append(due)
        self.armed.set()

    @activity.defn(name="job_look_later")
    async def look_later(self, look: JobLook) -> None:
        """Arm the due time `_due_waker` wakes the workflow at, like the dispatcher."""
        self.calls.append("look_later")
        now = activity.info().current_attempt_scheduled_time
        if look.until_available:
            assert self.not_before is not None
            self.arm(self.not_before)
        else:
            self.arm(now + timedelta(seconds=look.after_seconds or 0))

    @activity.defn(name="job_prepare_wait")
    async def prepare_wait(self, step: JobStep) -> bool:
        """Expose the preparation step: done in one look."""
        self.calls.append("prepare")
        self.phase = Phase.ADMIT
        return False

    @activity.defn(name="job_poll_once")
    async def poll_once(self, step: JobStep) -> bool:
        """Record one look, which ends the run."""
        self.calls.append("poll_once")
        self.phase = Phase.TERMINALIZE
        return False

    @activity.defn(name="job_launch")
    @boundary
    async def launch(self, step: JobStep) -> None:
        self.calls.append("launch")
        if self.launch_error is not None:
            raise RuntimeError(self.launch_error)
        self.phase = Phase.POLL

    @activity.defn(name="job_recover_launch")
    async def recover_launch(self, step: JobStep) -> None:
        self.calls.append("recover_launch")
        # A dead launch returns the row to the queue.
        self.phase = Phase.ADMIT

    @activity.defn(name="job_terminalize")
    async def terminalize(self, step: JobStep) -> None:
        """Record the queue this ran on, and end the row once it is unstuck."""
        self.finished_on.append(activity.info().task_queue)
        if self._record("terminalize"):
            self.phase = Phase.DONE

    @activity.defn(name="job_cancel")
    async def cancel(self, step: JobStep) -> None:
        """Record the queue this ran on and end the row."""
        self.finished_on.append(activity.info().task_queue)
        self.calls.append("cancel")
        self.phase = Phase.DONE

    @activity.defn(name="job_finish")
    async def finish(self, step: JobStep) -> None:
        self.calls.append("finish")
        self.finish_timeout = activity.info().start_to_close_timeout

    @activity.defn(name="job_release_gateway")
    @boundary
    async def release_gateway(self, step: JobStep) -> None:
        """Record the step, and refuse it while the row is stuck on it."""
        if not self._record("release_gateway"):
            raise RuntimeError("gateway key still not revoked")

    def all(self) -> list[Callable[..., Any]]:
        """The fakes a test worker registers in place of the real `job_*` activities."""
        return [
            self.bind,
            self.state,
            self.mark_waiting,
            self.launch,
            self.recover_launch,
            self.poll_once,
            self.look_later,
            self.prepare_wait,
            self.terminalize,
            self.cancel,
            self.finish,
            self.release_gateway,
        ]


async def _due_waker(env: WorkflowEnvironment, handle: Any, row: FakeRow) -> None:
    """The dispatcher's due step: advance the clock to each armed due time, wake."""
    while True:
        await row.armed.wait()
        row.armed.clear()
        due = row.dues[-1]
        now = await env.get_current_time()
        if due > now:
            await env.sleep(due - now)
        await handle.signal("wake")


async def _await_result(env: WorkflowEnvironment, handle: Any) -> Any:
    """Wait for *handle* with time skipping off, so only the waker moves time."""
    with env.auto_time_skipping_disabled():
        return await asyncio.wait_for(handle.result(), timeout=60)


async def _chain(client: Any, workflow_id: str) -> list[str]:
    """Each run's history as JSON, oldest first, following continue-as-new back."""
    histories: list[str] = []
    run_id: str | None = None
    while True:
        history = await client.get_workflow_handle(
            workflow_id, run_id=run_id
        ).fetch_history()
        histories.insert(0, history.to_json())
        started = history.events[0].workflow_execution_started_event_attributes
        if not started.continued_execution_run_id:
            return histories
        run_id = started.continued_execution_run_id


def _events(histories: list[str]) -> list[dict[str, Any]]:
    """Every event of every run in *histories*, in order."""
    import json

    return [event for text in histories for event in json.loads(text)["events"]]


async def _run(row: FakeRow, request: JobInput | None = None) -> tuple[str, list[str]]:
    """The workflow's result and each of its runs' histories as JSON, oldest first."""
    async with await WorkflowEnvironment.start_time_skipping() as env:
        queue = f"jobs-test-{uuid4()}"
        async with Worker(
            env.client, task_queue=queue, workflows=[JobWorkflow], activities=row.all()
        ):
            handle = await env.client.start_workflow(
                JobWorkflow.run,
                request or JobInput(job_id=str(uuid4())),
                id=f"job-{uuid4()}",
                task_queue=queue,
                execution_timeout=timedelta(days=2),
            )
            waker = asyncio.create_task(_due_waker(env, handle, row))
            try:
                # Skipping on its own would jump a timerless wait to the execution
                # timeout, ahead of the waker; a wake that is really lost fails here.
                result = await _await_result(env, handle)
            finally:
                waker.cancel()
            return result, await _chain(env.client, handle.id)


async def test_a_pending_row_is_admitted_launched_polled_and_terminalized() -> None:
    row = FakeRow(Phase.ADMIT)
    result, _ = await _run(row)
    assert result == "done"
    assert row.calls == [
        "bind",
        "mark_waiting",
        "bind",
        "launch",
        "poll_once",
        "terminalize",
        "finish",
        "release_gateway",
    ]


async def test_finishing_can_outlast_ten_minutes_so_a_large_copy_is_not_restarted() -> (
    None
):
    """Saving a run's copies is the last step; only its heartbeat bounds it."""
    row = FakeRow(Phase.ADMIT)
    await _run(row)
    assert row.finish_timeout is not None
    assert row.finish_timeout > timedelta(minutes=10)


async def test_a_reservation_this_run_did_not_admit_is_recovered_not_relaunched() -> (
    None
):
    row = FakeRow(Phase.LAUNCH)
    await _run(row)
    assert row.calls[:3] == ["bind", "recover_launch", "mark_waiting"]
    assert row.calls.count("launch") == 1
    assert row.calls[3:5] == ["bind", "launch"]


async def test_an_admission_carried_through_continue_as_new_still_launches() -> None:
    row = FakeRow(Phase.LAUNCH)
    await _run(row, JobInput(job_id=str(uuid4()), last_phase=Phase.ADMIT))
    assert row.calls[:2] == ["bind", "launch"]
    assert "recover_launch" not in row.calls


async def test_a_failed_launch_goes_through_recovery_and_is_never_retried_blind() -> (
    None
):
    row = FakeRow(Phase.ADMIT)
    row.launch_error = "boom"
    calls_before_second_admit: list[str] = []

    original = row.recover_launch

    @activity.defn(name="job_recover_launch")
    async def recover_then_succeed(step: JobStep) -> None:
        calls_before_second_admit.extend(row.calls)
        row.launch_error = None
        await original(step)

    row.recover_launch = recover_then_succeed  # type: ignore[method-assign]
    result, _ = await _run(row)
    assert result == "done"
    # The failed launch left the row in LAUNCH: a retry due time, then recovery.
    assert calls_before_second_admit == [
        "bind",
        "mark_waiting",
        "bind",
        "launch",
        "look_later",
        "bind",
    ]
    assert row.calls.count("launch") == 2


async def test_a_chain_that_does_not_own_the_row_does_nothing() -> None:
    row = FakeRow(Phase.ADMIT, owner="another-chain")
    result, _ = await _run(row)
    assert result == "stale"
    assert row.calls == ["bind"]


async def test_a_backoff_row_arms_not_before_then_waits_for_capacity() -> None:
    """A row in backoff arms its not-before time, then waits for capacity."""
    row = FakeRow(Phase.WAIT)

    @activity.defn(name="job_state")
    async def state(step: JobStep) -> JobState:
        """Report WAIT until the not-before time, then ADMIT."""
        info = activity.info()
        if row.phase is Phase.WAIT:
            if row.not_before is None:
                row.not_before = info.current_attempt_scheduled_time + timedelta(
                    hours=1
                )
            elif info.current_attempt_scheduled_time >= row.not_before:
                row.phase = Phase.ADMIT
        return JobState(row.phase, row.not_before)

    row.state = state  # type: ignore[method-assign]
    result, histories = await _run(row)
    assert result == "done"
    assert row.calls[:4] == ["bind", "look_later", "bind", "mark_waiting"]
    assert row.dues[0] == row.not_before
    assert not any("timerStartedEventAttributes" in text for text in histories)


async def test_a_step_that_leaves_the_row_unchanged_is_retried_after_a_pause() -> None:
    row = FakeRow(Phase.TERMINALIZE)
    row.stuck["terminalize"] = 2
    result, _ = await _run(row, JobInput(job_id=str(uuid4()), retry_seconds=5))
    assert result == "done"
    assert row.calls == [
        "bind",
        "terminalize",
        "look_later",
        "bind",
        "terminalize",
        "look_later",
        "bind",
        "terminalize",
        "finish",
        "release_gateway",
    ]


async def test_a_queued_job_held_for_hours_runs_no_timer_and_no_step() -> None:
    """Covers SC1: after `job_mark_waiting`, a held job costs nothing until woken."""
    row = FakeRow(Phase.ADMIT)
    row.auto_wake = False

    @activity.defn(name="job_mark_waiting")
    async def hold(step: JobStep) -> None:
        """Record that the row was marked waiting."""
        row.calls.append("mark_waiting")

    row.mark_waiting = hold  # type: ignore[method-assign]
    async with await WorkflowEnvironment.start_time_skipping() as env:
        queue = f"jobs-held-{uuid4()}"
        async with Worker(
            env.client, task_queue=queue, workflows=[JobWorkflow], activities=row.all()
        ):
            handle = await env.client.start_workflow(
                JobWorkflow.run,
                JobInput(job_id=str(uuid4())),
                id=f"job-{uuid4()}",
                task_queue=queue,
            )
            await env.sleep(timedelta(hours=2))
            held = list(row.calls)
            history = (await handle.fetch_history()).to_json()
            row.phase = Phase.LAUNCH
            await handle.signal("wake")
            assert await handle.result() == "done"
    assert held == ["bind", "mark_waiting"]
    assert "timerStartedEventAttributes" not in history


def _scheduled_clock() -> tuple[datetime, float]:
    """The attempt's scheduled time and the real `time.monotonic()` of that moment,
    without the time the task then waited for a worker."""
    info = activity.info()
    queued = info.started_time - info.current_attempt_scheduled_time
    return (
        info.current_attempt_scheduled_time,
        time.monotonic() - queued.total_seconds(),
    )


async def test_a_wait_row_acts_when_its_due_time_fires_and_not_before() -> None:
    """A WAIT row acts at its due time, never earlier."""
    row = FakeRow(Phase.WAIT)
    acted: list[datetime] = []
    started: list[datetime] = []
    real: list[float] = []

    @activity.defn(name="job_state")
    async def state(step: JobStep) -> JobState:
        """Arm 90 s on the first read; ADMIT once that time has passed."""
        now, at = _scheduled_clock()
        if row.not_before is None:
            started.append(now)
            real.append(at)
            row.not_before = now + timedelta(seconds=90)
        elif row.phase is Phase.WAIT and now >= row.not_before:
            row.phase = Phase.ADMIT
            acted.append(now)
            real.append(at)
        return JobState(row.phase, row.not_before)

    row.state = state  # type: ignore[method-assign]
    assert (await _run(row))[0] == "done"
    # A skipped clock also counts real time: the act may trail by the real time
    # that passed between the two schedulings.
    late = timedelta(seconds=92 + real[1] - real[0])
    assert timedelta(seconds=90) <= acted[0] - started[0] < late


async def test_another_writers_wake_rearms_a_wait_rows_backoff() -> None:
    """A bulk `wait_reason` UPDATE wakes a WAIT row 30 s in: it re-arms the same due
    time and still acts at about 90 s."""
    row = FakeRow(Phase.WAIT)
    acted: list[datetime] = []
    started: list[datetime] = []
    real: list[float] = []

    @activity.defn(name="job_state")
    async def state(step: JobStep) -> JobState:
        """Arm 90 s on the first read; ADMIT once that time has passed."""
        now, at = _scheduled_clock()
        if row.not_before is None:
            started.append(now)
            real.append(at)
            row.not_before = now + timedelta(seconds=90)
        elif row.phase is Phase.WAIT and now >= row.not_before:
            row.phase = Phase.ADMIT
            acted.append(now)
            real.append(at)
        return JobState(row.phase, row.not_before)

    row.state = state  # type: ignore[method-assign]
    async with await WorkflowEnvironment.start_time_skipping() as env:
        queue = f"jobs-rearm-{uuid4()}"
        async with Worker(
            env.client, task_queue=queue, workflows=[JobWorkflow], activities=row.all()
        ):
            handle = await env.client.start_workflow(
                JobWorkflow.run,
                JobInput(job_id=str(uuid4())),
                id=f"job-{uuid4()}",
                task_queue=queue,
            )
            await asyncio.wait_for(row.armed.wait(), timeout=60)
            row.armed.clear()
            await env.sleep(timedelta(seconds=30))
            await handle.signal("wake")
            await asyncio.wait_for(row.armed.wait(), timeout=60)
            waker = asyncio.create_task(_due_waker(env, handle, row))
            try:
                assert await _await_result(env, handle) == "done"
            finally:
                waker.cancel()
    assert row.calls[:4] == ["bind", "look_later", "bind", "look_later"]
    assert row.dues[0] == row.dues[1] == row.not_before
    # A skipped clock also counts real time: the act may trail by the real time
    # that passed between the two schedulings.
    late = timedelta(seconds=92 + real[1] - real[0])
    assert timedelta(seconds=90) <= acted[0] - started[0] < late


async def test_a_launch_left_unchanged_arms_its_retry_then_recovers() -> None:
    """A launch that left the row unchanged retries through recovery."""
    row = FakeRow(Phase.ADMIT)
    row.launch_error = "boom"
    original = row.recover_launch

    @activity.defn(name="job_recover_launch")
    async def recover_then_succeed(step: JobStep) -> None:
        """Clear the launch error, then recover as the fake row does."""
        row.launch_error = None
        await original(step)

    row.recover_launch = recover_then_succeed  # type: ignore[method-assign]
    await _run(row, JobInput(job_id=str(uuid4()), retry_seconds=30))
    retry = row.calls.index("look_later")
    assert row.calls[retry - 1 : retry + 3] == [
        "launch",
        "look_later",
        "bind",
        "recover_launch",
    ]


async def test_each_wake_in_poll_runs_one_poll_and_wakes_during_it_run_one_more() -> (
    None
):
    """Each wake runs one poll, and wakes during a poll run one more."""
    row = FakeRow(Phase.POLL)
    row.auto_wake = False
    polls = asyncio.Event()
    release = asyncio.Event()

    @activity.defn(name="job_poll_once")
    async def poll_once(step: JobStep) -> bool:
        """Hold the second poll open; the third ends the run."""
        row.calls.append("poll_once")
        polls.set()
        if row.calls.count("poll_once") == 2:
            await release.wait()
        if row.calls.count("poll_once") == 3:
            row.phase = Phase.TERMINALIZE
            return False
        return True

    row.poll_once = poll_once  # type: ignore[method-assign]
    async with await WorkflowEnvironment.start_time_skipping() as env:
        queue = f"jobs-poll-{uuid4()}"
        async with Worker(
            env.client, task_queue=queue, workflows=[JobWorkflow], activities=row.all()
        ):
            handle = await env.client.start_workflow(
                JobWorkflow.run,
                JobInput(job_id=str(uuid4())),
                id=f"job-{uuid4()}",
                task_queue=queue,
            )
            await polls.wait()
            polls.clear()
            await env.sleep(timedelta(minutes=5))
            assert row.calls.count("poll_once") == 1
            await handle.signal("wake")
            await polls.wait()
            await handle.signal("wake")
            await handle.signal("wake")
            release.set()
            assert await handle.result() == "done"
    assert row.calls.count("poll_once") == 3


async def test_a_refused_gateway_release_is_retried_without_finishing_again() -> None:
    """Only the revoke repeats: the run's copies and reviews are not walked twice."""
    row = FakeRow(Phase.DONE)
    row.stuck["release_gateway"] = 1
    result, _ = await _run(row)
    assert result == "done"
    assert row.calls == ["bind", "finish", "release_gateway", "release_gateway"]


async def test_a_history_closed_before_the_release_step_still_replays() -> None:
    """A history recorded before the release step existed ended at `job_finish`; the
    step sits behind a patch marker, so that history replays without it."""
    from pathlib import Path

    from temporalio.worker import Replayer

    recorded = Path(__file__).parent / "data" / "job_workflow_timerless_history.json"
    history = WorkflowHistory.from_json("job-before-release-step", recorded.read_text())

    await Replayer(workflows=[JobWorkflow]).replay_workflow(history)


async def test_cancellation_is_one_step_then_done() -> None:
    row = FakeRow(Phase.CANCEL)
    await _run(row)
    assert row.calls == ["bind", "cancel", "finish", "release_gateway"]


async def test_finishing_runs_on_the_queue_the_row_names() -> None:
    """Walking a run's tree holds the Python lock, so it leaves the workflows' process;
    the job queue here has no finishing activity to run it on."""
    row = FakeRow(Phase.TERMINALIZE)
    finishing = [row.terminalize]
    async with await WorkflowEnvironment.start_time_skipping() as env:
        queue = f"jobs-test-{uuid4()}"
        row.finish_queue = f"finish-test-{uuid4()}"
        async with (
            Worker(
                env.client,
                task_queue=queue,
                workflows=[JobWorkflow],
                activities=[fn for fn in row.all() if fn not in finishing],
            ),
            Worker(env.client, task_queue=row.finish_queue, activities=finishing),
        ):
            result = await asyncio.wait_for(
                env.client.execute_workflow(
                    JobWorkflow.run,
                    JobInput(job_id=str(uuid4())),
                    id=f"job-{uuid4()}",
                    task_queue=queue,
                    execution_timeout=timedelta(days=2),
                ),
                timeout=60,
            )
    assert result == "done"
    assert row.finished_on == [row.finish_queue]


async def test_a_cancel_never_waits_on_the_finish_queue() -> None:
    """A cancel stops a paid VM, so it runs where the job runs: nothing polls this
    finish queue, and the step still has to happen."""
    row = FakeRow(Phase.CANCEL)
    row.finish_queue = f"finish-test-{uuid4()}"
    result, _ = await _run(row)
    assert result == "done"
    assert row.calls == ["bind", "cancel", "finish", "release_gateway"]


async def test_a_row_naming_no_finish_queue_finishes_on_its_own_queue() -> None:
    """A host lane's trees are on that host's disk, and its workflow already is."""
    row = FakeRow(Phase.TERMINALIZE)
    await _run(row)
    assert len(row.finished_on) == 1
    assert row.finished_on[0].startswith("jobs-test-")


async def test_an_image_hold_is_prepared_before_the_row_waits_for_capacity() -> None:
    row = FakeRow(Phase.PREPARE)
    await _run(row)
    assert row.calls[:3] == ["bind", "prepare", "mark_waiting"]


async def test_a_launch_failure_carrying_a_credential_never_reaches_history() -> None:
    assert scrub(CANARY) != CANARY
    row = FakeRow(Phase.ADMIT)
    row.launch_error = f"provider said: bad key {CANARY}"
    original = row.recover_launch

    @activity.defn(name="job_recover_launch")
    async def recover_then_succeed(step: JobStep) -> None:
        row.launch_error = None
        await original(step)

    row.recover_launch = recover_then_succeed  # type: ignore[method-assign]
    _, histories = await _run(row)
    assert any("provider said: bad key" in text for text in histories)
    assert not any(CANARY in text for text in histories)


async def test_the_boundary_scrubs_the_message_and_drops_the_cause() -> None:
    @boundary
    async def leaky() -> None:
        raise ValueError(f"token {CANARY}")

    with pytest.raises(ApplicationError) as caught:
        await leaky()
    assert CANARY not in caught.value.message
    assert caught.value.type == "ValueError"
    assert caught.value.__cause__ is None
    assert caught.value.__suppress_context__


class FakeDispatch:
    def __init__(self) -> None:
        """Start with no passes recorded and no scripted looks."""
        self.passes: list[str] = []
        #: What each due-look pass returns, in order; None once the script runs out.
        self.next_looks: list[float | None] = []
        #: Workflow-clock times the due-look pass was scheduled at.
        self.due_at: list[datetime] = []
        #: Real `time.monotonic()` at each due-look pass's scheduling, for the real
        #: time between two passes.
        self.real_at: list[float] = []
        # Review finding shown invalid: the fake's activities are `async def`, which
        # Temporal runs on the worker's event loop, the test's own, and the condition
        # binds that loop on first use, so creating it here is safe.
        #: Notified after each admit pass, so a test can wait on the pass count.
        self.admitted = asyncio.Condition()
        self.finished_due = asyncio.Event()

    @activity.defn(name="dispatch_wake_due")
    async def wake_due(self) -> float | None:
        """Record the due-look pass and return the scripted seconds to the next look."""
        self.passes.append("due")
        due, at = _scheduled_clock()
        self.due_at.append(due)
        self.real_at.append(at)
        self.finished_due.set()
        return self.next_looks.pop(0) if self.next_looks else None

    @activity.defn(name="dispatch_start_workflows")
    async def start_workflows(self) -> int:
        self.passes.append("start")
        return 0

    @activity.defn(name="dispatch_deliver_cancellations")
    async def deliver_cancellations(self) -> int:
        self.passes.append("cancel")
        return 0

    @activity.defn(name="dispatch_admit")
    async def admit(self) -> int:
        """Record the admit pass and notify anyone waiting on `admitted`."""
        self.passes.append("admit")
        async with self.admitted:
            self.admitted.notify_all()
        return 0

    @activity.defn(name="dispatch_start_plugin_runs")
    async def plugin_runs(self) -> int:
        """Record the plugin-run pass."""
        self.passes.append("plugins")
        return 0

    @activity.defn(name="dispatch_task_qa")
    async def task_qa(self) -> int:
        """Record the conversational plugin reconciliation pass."""
        self.passes.append("task-qa")
        return 0

    @activity.defn(name="dispatch_trace_conversions")
    async def trace_conversions(self) -> int:
        """Record the uploaded trace conversion reconciliation pass."""
        self.passes.append("trace-conversions")
        return 0

    @activity.defn(name="dispatch_start_awaiters")
    async def start_awaiters(self) -> int:
        """Record the pass that starts each waiting build's awaiter."""
        self.passes.append("awaiters")
        return 0

    @activity.defn(name="dispatch_held_image_handoffs")
    async def held_image_handoffs(self) -> int:
        """Record the pass that drains committed held-image handoffs."""
        self.passes.append("handoffs")
        return 0


def _dispatch_activities(fake: FakeDispatch) -> list[object]:
    """The pass activities the dispatcher runs, from *fake*."""
    return [
        fake.start_workflows,
        fake.deliver_cancellations,
        fake.admit,
        fake.plugin_runs,
        fake.task_qa,
        fake.trace_conversions,
        fake.start_awaiters,
        fake.held_image_handoffs,
        fake.wake_due,
    ]


async def test_the_dispatcher_runs_start_admit_and_due_looks_in_order_each_pass() -> (
    None
):
    """A cancel sets its row's look, so the due-look pass replaces cancel delivery.
    One pass runs at start and one per wake, each in the same order."""
    fake = FakeDispatch()
    async with await WorkflowEnvironment.start_time_skipping() as env:
        queue = f"dispatch-test-{uuid4()}"
        async with Worker(
            env.client,
            task_queue=queue,
            workflows=[JobDispatcherWorkflow],
            activities=_dispatch_activities(fake),
        ):
            handle = await env.client.start_workflow(
                JobDispatcherWorkflow.run,
                DispatcherInput(pass_seconds=30),
                id=f"job-dispatcher-{uuid4()}",
                task_queue=queue,
            )
            await env.sleep(timedelta(seconds=65))
            for _ in range(2):
                await handle.signal(JobDispatcherWorkflow.wake)
                await env.sleep(timedelta(seconds=1))
            await handle.terminate()
    each = [
        "start",
        "admit",
        "plugins",
        "task-qa",
        "trace-conversions",
        "awaiters",
        "handoffs",
        "due",
    ]
    assert fake.passes == each * 3


async def test_the_patched_dispatcher_runs_no_pass_without_a_wake_or_a_stored_deadline() -> (  # noqa: E501
    None
):
    """Ten minutes with nothing stored and no wake: the one start-up pass, no timer."""
    fake = FakeDispatch()
    async with await WorkflowEnvironment.start_time_skipping() as env:
        queue = f"dispatch-idle-{uuid4()}"
        async with Worker(
            env.client,
            task_queue=queue,
            workflows=[JobDispatcherWorkflow],
            activities=_dispatch_activities(fake),
        ):
            handle = await env.client.start_workflow(
                JobDispatcherWorkflow.run,
                DispatcherInput(pass_seconds=30),
                id=f"job-dispatcher-{uuid4()}",
                task_queue=queue,
            )
            await env.sleep(timedelta(minutes=10))
            idle = len(fake.passes)
            history = await handle.fetch_history()
            await handle.signal(JobDispatcherWorkflow.wake)
            await env.sleep(timedelta(seconds=1))
            woken = len(fake.passes)
            await handle.terminate()
    timers = [e for e in history.events if e.HasField("timer_started_event_attributes")]
    assert (idle, woken, timers) == (8, 16, [])


async def test_a_stored_look_still_wakes_its_due_rows_alone_on_time() -> None:
    """One look due in 7 s: the due pass runs alone at 7 s, within a second of its due
    time, and no full pass follows at 30 s."""
    fake = FakeDispatch()
    fake.next_looks = [7.0, None]
    async with await WorkflowEnvironment.start_time_skipping() as env:
        queue = f"dispatch-due-{uuid4()}"
        async with Worker(
            env.client,
            task_queue=queue,
            workflows=[JobDispatcherWorkflow],
            activities=_dispatch_activities(fake),
        ):
            handle = await env.client.start_workflow(
                JobDispatcherWorkflow.run,
                DispatcherInput(pass_seconds=30),
                id=f"job-dispatcher-{uuid4()}",
                task_queue=queue,
            )
            await env.sleep(timedelta(seconds=35))
            await handle.terminate()
    assert fake.passes == [
        "start", "admit", "plugins", "task-qa", "trace-conversions",
        "awaiters", "handoffs", "due", "due",
    ]  # fmt: skip
    first, alone = fake.due_at[:2]
    # A skipped clock also counts real time: the pass may trail by the real time
    # that passed between the two schedulings.
    real = fake.real_at[1] - fake.real_at[0]
    assert timedelta(seconds=6) <= alone - first <= timedelta(seconds=8 + real)


async def test_a_look_that_keeps_failing_never_shortens_the_sleep() -> None:
    """The due pass reports only future looks: with none, the dispatcher sleeps until
    a wake, however long, and the wake runs one full pass."""
    fake = FakeDispatch()
    async with await WorkflowEnvironment.start_time_skipping() as env:
        queue = f"dispatch-quiet-{uuid4()}"
        async with Worker(
            env.client,
            task_queue=queue,
            workflows=[JobDispatcherWorkflow],
            activities=_dispatch_activities(fake),
        ):
            handle = await env.client.start_workflow(
                JobDispatcherWorkflow.run,
                DispatcherInput(pass_seconds=30),
                id=f"job-dispatcher-{uuid4()}",
                task_queue=queue,
            )
            await env.sleep(timedelta(seconds=65))
            quiet = fake.passes.count("due")
            await handle.signal(JobDispatcherWorkflow.wake)
            await env.sleep(timedelta(seconds=1))
            await handle.terminate()
    assert (quiet, fake.passes.count("due")) == (1, 2)


async def test_a_timerless_job_history_recorded_before_the_removal_still_replays() -> (
    None
):
    """Admission, a failed launch recovered, a poll and a retried terminalize, recorded
    from main (c7fc30cee): the workflow without `_legacy_pause` must replay it."""
    from pathlib import Path

    from temporalio.worker import Replayer

    recorded = Path(__file__).parent / "data" / "job_workflow_timerless_history.json"
    history = WorkflowHistory.from_json("job-timerless", recorded.read_text())

    await Replayer(workflows=[JobWorkflow]).replay_workflow(history)


async def test_a_dispatcher_recorded_on_main_before_this_change_still_replays() -> None:
    """Passes recorded from main's dispatcher (c7fc30cee) on a local server, with its
    three patch markers and 30 s waits: the wake-only dispatcher replays them."""
    from pathlib import Path

    from temporalio.worker import Replayer

    recorded = (
        Path(__file__).parent / "data" / "dispatcher_before_reconcile_wake_history.json"
    )
    history = WorkflowHistory.from_json("dispatcher-recorded", recorded.read_text())

    await Replayer(workflows=[JobDispatcherWorkflow]).replay_workflow(history)


@workflow.defn(name="JobDispatcherWorkflow", sandboxed=False)
class _DispatcherBeforeWake:
    """The dispatcher as deployed at c7fc30cee: due-look passes, a 30 s timed wait."""

    def __init__(self) -> None:
        self._woken = False

    @workflow.signal
    def wake(self) -> None:
        """A row changed."""
        self._woken = True

    @workflow.run
    async def run(self, request: DispatcherInput) -> None:
        """Every pass in order behind the three markers, then wait `pass_seconds`."""
        import contextlib

        assert workflow.patched("plugin-run-pass")
        assert workflow.patched("task-qa-pass")
        assert workflow.patched("due-look-pass")
        while True:
            self._woken = False
            for name in (
                "dispatch_start_workflows",
                "dispatch_admit",
                "dispatch_start_plugin_runs",
                "dispatch_task_qa",
                "dispatch_start_awaiters",
                "dispatch_wake_due",
            ):
                await workflow.execute_activity(
                    name, start_to_close_timeout=timedelta(seconds=30)
                )
            with contextlib.suppress(TimeoutError):
                await workflow.wait_condition(
                    lambda: self._woken,
                    timeout=timedelta(seconds=request.pass_seconds),
                )


@workflow.defn(name="JobDispatcherWorkflow", sandboxed=False)
class _DispatcherBeforeHandoffs:
    """Wake-only dispatcher before the held-image handoff pass was added."""

    def __init__(self) -> None:
        self._woken = False

    @workflow.signal
    def wake(self) -> None:
        """Request another full pass."""
        self._woken = True

    @workflow.run
    async def run(self, request: DispatcherInput) -> None:
        """Run the original full pass at startup and on each wake."""
        for patch in ("plugin-run-pass", "task-qa-pass", "due-look-pass"):
            workflow.deprecate_patch(patch)
        while True:
            self._woken = False
            assert workflow.patched("reconcile-wake-v1")
            for name in (
                "dispatch_start_workflows",
                "dispatch_admit",
                "dispatch_start_plugin_runs",
                "dispatch_task_qa",
                "dispatch_start_awaiters",
                "dispatch_wake_due",
            ):
                await workflow.execute_activity(
                    name,
                    start_to_close_timeout=timedelta(minutes=10),
                    heartbeat_timeout=timedelta(seconds=request.heartbeat_seconds),
                    retry_policy=_DISPATCH_RETRY,
                )
            await workflow.wait_condition(lambda: self._woken)


async def test_live_wake_only_dispatcher_adds_handoff_pass_after_upgrade() -> None:
    """A live pre-handoff execution replays and drains on its next wake."""
    fake = FakeDispatch()
    async with await WorkflowEnvironment.start_local() as env:
        queue = f"dispatch-handoff-upgrade-{uuid4()}"
        async with Worker(
            env.client,
            task_queue=queue,
            workflows=[_DispatcherBeforeHandoffs],
            activities=_dispatch_activities(fake),
        ):
            handle = await env.client.start_workflow(
                "JobDispatcherWorkflow",
                DispatcherInput(pass_seconds=30),
                id=f"job-dispatcher-{uuid4()}",
                task_queue=queue,
            )
            await asyncio.wait_for(fake.finished_due.wait(), timeout=60)
            fake.finished_due.clear()
        async with Worker(
            env.client,
            task_queue=queue,
            workflows=[JobDispatcherWorkflow],
            activities=_dispatch_activities(fake),
            max_cached_workflows=0,
        ):
            await handle.signal(JobDispatcherWorkflow.wake)
            await asyncio.wait_for(fake.finished_due.wait(), timeout=60)
            await handle.terminate()
    assert fake.passes == [
        "start", "admit", "plugins", "task-qa", "awaiters", "due",
        "start", "admit", "plugins", "task-qa", "trace-conversions",
        "awaiters", "handoffs", "due",
    ]  # fmt: skip


# Review finding shown invalid: Temporal writes a workflow task's command events in the
# same batch as its WorkflowTaskCompleted, so this history holds any timer the pass
# started; with no timer and nothing scheduled, only a `wake` can start another pass.
async def _after_first_pass(handle: WorkflowHandle[Any, Any]) -> WorkflowHistory:
    """The run's history once it has handled the result of the last activity in its
    first pass, read event by event as the server records them."""
    completed = 0
    async for event in handle.fetch_history_events(wait_new_event=True):
        if event.HasField("activity_task_completed_event_attributes"):
            completed += 1
        elif completed == len(PASS_ACTIVITIES) and event.HasField(
            "workflow_task_completed_event_attributes"
        ):
            return await handle.fetch_history()
    raise AssertionError("the run closed before it finished one pass")


async def test_a_dispatcher_running_the_old_shape_continues_as_new_into_the_wake_shape() -> (  # noqa: E501
    None
):
    """The run live at deploy has not decided `reconcile-wake-v1`: it continues as new
    at its next wake-up, and the new run makes one pass, then waits on `wake` alone."""
    fake = FakeDispatch()
    activities = _dispatch_activities(fake)
    async with await WorkflowEnvironment.start_local() as env:
        queue = f"dispatch-wake-upgrade-{uuid4()}"
        workflow_id = f"job-dispatcher-{uuid4()}"
        async with Worker(
            env.client,
            task_queue=queue,
            workflows=[_DispatcherBeforeWake],
            activities=activities,
        ):
            first = await env.client.start_workflow(
                "JobDispatcherWorkflow",
                DispatcherInput(pass_seconds=1),
                id=workflow_id,
                task_queue=queue,
            )
            # Review finding shown invalid: each 60 s bound is a one-shot deadline
            # (Code rule 11), not a cap; a passing run never reaches it, and without it
            # a broken dispatcher would hang the suite, which has no global timeout.
            async with fake.admitted:
                await asyncio.wait_for(
                    fake.admitted.wait_for(lambda: fake.passes.count("admit") >= 3),
                    timeout=60,
                )
        async with Worker(
            env.client,
            task_queue=queue,
            workflows=[JobDispatcherWorkflow],
            activities=activities,
            max_cached_workflows=0,
        ):
            with pytest.raises(WorkflowContinuedAsNewError) as continued:
                await asyncio.wait_for(first.result(follow_runs=False), timeout=60)
            upgraded = env.client.get_workflow_handle(
                workflow_id, run_id=continued.value.new_execution_run_id
            )
            history = await asyncio.wait_for(_after_first_pass(upgraded), timeout=60)
            await upgraded.terminate()
    scheduled = [
        event.activity_task_scheduled_event_attributes.activity_type.name
        for event in history.events
        if event.HasField("activity_task_scheduled_event_attributes")
    ]
    timers = [e for e in history.events if e.HasField("timer_started_event_attributes")]
    assert (scheduled, timers) == (list(PASS_ACTIVITIES), [])


async def test_every_step_uses_the_heartbeat_its_input_names() -> None:
    """The live proof's launch waited 2 minutes, not the configured 20 seconds,
    before a dead worker's step moved: the input's heartbeat was never read."""
    row = FakeRow(Phase.ADMIT)
    _, histories = await _run(row, JobInput(job_id=str(uuid4()), heartbeat_seconds=7))

    timeouts = {
        event["activityTaskScheduledEventAttributes"]["heartbeatTimeout"]
        for event in _events(histories)
        if "activityTaskScheduledEventAttributes" in event
    }
    assert timeouts == {"7s"}


async def test_a_failed_wake_logs_only_scrubbed_text(caplog) -> None:
    """The frontend's error text is untrusted, like all text this file logs."""
    from temporalio.service import RPCError, RPCStatusCode

    from ge_core.config import TemporalSettings
    from ge_worker.activities import JobActivities

    class Handle:
        async def signal(self, name: str) -> None:
            raise RPCError(
                f"proxy echoed Bearer {CANARY}", RPCStatusCode.UNAVAILABLE, b""
            )

    class Client:
        def get_workflow_handle(self, workflow_id: str) -> Handle:
            return Handle()

    activities = JobActivities(
        object(), Client(), TemporalSettings(), host_queue=HOST_QUEUE
    )  # type: ignore[arg-type]

    with caplog.at_level("WARNING", logger="ge_worker.activities"):
        assert await activities._signal([(uuid4(), None)]) == ([], 0)

    assert "wake job-" in caplog.text
    assert CANARY not in caplog.text


async def test_a_wake_sent_before_the_pause_still_ends_it() -> None:
    """The dispatcher admits on `job_mark_waiting`'s commit and signals `wake`
    before that activity returns; the admitted job must not sit out the fallback."""
    row = FakeRow(Phase.ADMIT)
    times: dict[str, datetime] = {}
    original = row.launch

    @activity.defn(name="job_mark_waiting")
    async def admit_and_wake(step: JobStep) -> None:
        info = activity.info()
        times["admitted"] = info.current_attempt_scheduled_time
        row.calls.append("mark_waiting")
        row.phase = Phase.LAUNCH
        await activity.client().get_workflow_handle(info.workflow_id).signal("wake")

    @activity.defn(name="job_launch")
    async def timed_launch(step: JobStep) -> None:
        times["launched"] = activity.info().current_attempt_scheduled_time
        await original(step)

    row.mark_waiting = admit_and_wake  # type: ignore[method-assign]
    row.launch = timed_launch  # type: ignore[method-assign]
    result, _ = await _run(row)

    assert result == "done"
    assert times["launched"] - times["admitted"] < timedelta(seconds=30)


async def test_a_pass_signals_rows_in_parallel_up_to_its_bound() -> None:
    import asyncio

    from ge_core.config import TemporalSettings
    from ge_worker.activities import FAN_OUT, JobActivities

    in_flight = peak = 0

    class Handle:
        async def signal(self, name: str) -> None:
            nonlocal in_flight, peak
            in_flight += 1
            peak = max(peak, in_flight)
            await asyncio.sleep(0.01)
            in_flight -= 1

    class Client:
        def get_workflow_handle(self, workflow_id: str) -> Handle:
            return Handle()

    activities = JobActivities(
        object(), Client(), TemporalSettings(), host_queue=HOST_QUEUE
    )  # type: ignore[arg-type]

    rows = [(uuid4(), None) for _ in range(FAN_OUT * 2)]
    delivered, woken = await activities._signal(rows)
    assert woken == FAN_OUT * 2
    assert sorted(delivered) == sorted(rows)
    assert peak == FAN_OUT


def test_a_new_job_activity_is_served_on_the_job_queue_by_its_name() -> None:
    from ge_worker.main import split_activities

    @activity.defn(name="job_next_step")
    async def next_step(step: JobStep) -> None: ...

    @activity.defn(name="dispatch_next_pass")
    async def next_pass() -> None: ...

    job, control = split_activities([next_step, next_pass])

    assert job == [next_step]
    assert control == [next_pass]


async def test_preparation_waits_arm_a_due_time_and_release_activity_slots():
    """Repeated preparation looks leave no sleeping activity and no timer in history:
    the next look is the row's due time."""
    from temporalio.worker import Replayer

    row = FakeRow(Phase.PREPARE)
    looks = []

    @activity.defn(name="job_prepare_wait")
    async def prepare_wait(step: JobStep) -> bool:
        """Wait once with a 10 s due time, then complete on the next look."""
        looks.append(step.run_id)
        if len(looks) == 1:
            now = activity.info().current_attempt_scheduled_time
            row.arm(now + timedelta(seconds=10))
            return True
        row.phase = Phase.ADMIT
        return False

    row.prepare_wait = prepare_wait  # type: ignore[method-assign]
    result, histories = await _run(row)
    assert result == "done"
    assert len(looks) == 2
    events = _events(histories)
    names = [
        event["activityTaskScheduledEventAttributes"]["activityType"]["name"]
        for event in events
        if "activityTaskScheduledEventAttributes" in event
    ]
    assert names.count("job_prepare_wait") == 2
    assert "job_prepare" not in names
    assert "job_prepare_once" not in names
    assert not any("timerStartedEventAttributes" in event for event in events)
    for text in histories:
        await Replayer(workflows=[JobWorkflow]).replay_workflow(
            WorkflowHistory.from_json("prepared", text)
        )


def test_the_long_step_timeout_outlasts_batchs_longest_job():
    """A 20 h phase must not meet the poll step's clock: Batch runs a job up to 14 days
    after queueing it up to 2 (cloud.google.com/batch/quotas, read 2026-10-29)."""

    from ge_worker.workflows.job_workflow import _LONG

    assert _LONG.total_seconds() >= 16 * 86400
