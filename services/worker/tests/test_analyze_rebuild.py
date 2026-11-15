"""The Analyze board rebuild workflow: one run per owner however many ask, one more
pass when a mark arrives during a pass, and a history that stays short."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from datetime import timedelta
from uuid import uuid4

import pytest
from temporalio import activity, workflow
from temporalio.api.enums.v1 import EventType
from temporalio.client import Client, WorkflowFailureError
from temporalio.common import WorkflowIDConflictPolicy
from temporalio.exceptions import ActivityError
from temporalio.testing import ActivityEnvironment, WorkflowEnvironment
from temporalio.worker import Replayer, UnsandboxedWorkflowRunner, Worker
from temporalio.worker.workflow_sandbox import SandboxedWorkflowRunner

from ge_worker import analyze_rebuild
from ge_worker.workflows.analyze_rebuild import (
    GAPPED_PASSES,
    PASSES_PER_EXECUTION,
    REBUILD_GAP,
    AnalyzeBoardRebuildWorkflow,
    AnalyzeRebuildInput,
)
from ge_worker.workflows.retry import THREE_ATTEMPTS

QUEUE = "analyze-rebuild-test"


class Passes:
    """A stand-in `analyze_rebuild_pass` that answers from a script."""

    def __init__(self, answers: list[bool], failures: int = 0) -> None:
        """Break *failures* attempts, then answer from *answers*, then False."""
        self.answers = list(answers)
        self.failures = failures
        self.calls: list[AnalyzeRebuildInput] = []
        self.heartbeat_timeouts: list[timedelta | None] = []
        self.gate = asyncio.Event()
        self.gate.set()
        self.arrived = asyncio.Event()

    @activity.defn(name="analyze_rebuild_pass")
    async def run(self, request: AnalyzeRebuildInput) -> bool:
        """Record the pass, wait for the gate, and answer the next scripted value."""
        self.calls.append(request)
        self.arrived.set()
        self.heartbeat_timeouts.append(activity.info().heartbeat_timeout)
        await self.gate.wait()
        if self.failures:
            self.failures -= 1
            raise RuntimeError("the pass broke")
        return self.answers.pop(0) if self.answers else False


@asynccontextmanager
async def _running(
    passes: Passes, *, unsandboxed: bool = False
) -> AsyncIterator[Client]:
    """A time-skipping Temporal client with a worker serving the scripted pass."""
    runner = UnsandboxedWorkflowRunner() if unsandboxed else None
    async with await WorkflowEnvironment.start_time_skipping() as env:
        worker = Worker(
            env.client,
            task_queue=QUEUE,
            workflows=[AnalyzeBoardRebuildWorkflow],
            activities=[passes.run],
            workflow_runner=runner or SandboxedWorkflowRunner(),
        )
        async with worker:
            yield env.client


class _Suggested:
    """Workflow info with Temporal's continue-as-new suggestion switched on."""

    def __init__(self, info: workflow.Info) -> None:
        """Keep the real info for every other field."""
        self._info = info

    def is_continue_as_new_suggested(self) -> bool:
        """Always suggest it, as a busy run's history would."""
        return True

    def __getattr__(self, name: str):
        """Read every other field from the real info."""
        return getattr(self._info, name)


def _suggest_continue_as_new(monkeypatch) -> None:
    """The test server never suggests a rollover, so set the suggestion on the info.
    Only an unsandboxed run sees this patch, since the sandbox re-imports Temporal."""
    real_info = workflow.info
    monkeypatch.setattr(workflow, "info", lambda: _Suggested(real_info()))


async def _start(client: Client, owner: str, *, run_finished: bool = False):
    """Start (or join) the owner's rebuild exactly as the API's starter does."""
    return await client.start_workflow(
        "AnalyzeBoardRebuildWorkflow",
        {"kind": "benchmark", "owner_id": owner},
        id=f"analyze-rebuild-benchmark-{owner}",
        task_queue=QUEUE,
        id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
        start_signal="ask",
        start_signal_args=[True] if run_finished else [],
    )


async def _passes_reach(passes: Passes, count: int) -> None:
    """Wait up to 10 s for *count* passes; no time skips here, so the gap never ends."""
    async with asyncio.timeout(10):
        while len(passes.calls) < count:
            passes.arrived.clear()
            await passes.arrived.wait()


async def test_concurrent_starts_for_one_owner_share_one_run() -> None:
    """Twenty asks while a pass is open join one workflow; one more pass follows."""
    passes = Passes([False])
    passes.gate.clear()
    async with _running(passes) as client:
        owner = str(uuid4())
        handles = [await _start(client, owner) for _ in range(20)]
        assert len({h.result_run_id for h in handles}) == 1
        passes.gate.set()
        await handles[0].result()
    assert len(passes.calls) <= 2


async def test_a_mark_arriving_during_a_pass_runs_one_more_pass() -> None:
    """A pass that reports a late mark is followed by exactly one more."""
    passes = Passes([True, False])
    async with _running(passes) as client:
        await (await _start(client, str(uuid4()))).result()
    assert len(passes.calls) == 2


async def test_an_ask_during_a_pass_runs_one_more_pass() -> None:
    """A run finishing after a pass's last look joins it; its ask still counts."""
    passes = Passes([False])
    passes.gate.clear()
    async with _running(passes) as client:
        owner = str(uuid4())
        handle = await _start(client, owner)
        while not passes.calls:
            await asyncio.sleep(0.01)
        await _start(client, owner)
        await handle.describe()
        passes.gate.set()
        await handle.result()
    assert len(passes.calls) == 2


async def test_forty_job_ends_cost_one_pass_now_and_one_after_the_gap() -> None:
    """The first ask runs at once; the rest wait out the gap and share one pass."""
    passes = Passes([])
    async with _running(passes) as client:
        owner = str(uuid4())
        handle = await _start(client, owner)
        await _passes_reach(passes, 1)
        for _ in range(39):
            await _start(client, owner)
        await handle.describe()
        await asyncio.sleep(0.2)
        assert len(passes.calls) == 1
        await handle.result()
    assert len(passes.calls) == 2


async def test_a_quiet_gap_ends_the_run_with_no_second_pass() -> None:
    """A lone ask costs one pass: the gap only keeps the run open for later asks."""
    passes = Passes([])
    async with _running(passes) as client:
        await (await _start(client, str(uuid4()))).result()
    assert len(passes.calls) == 1


async def test_a_run_finishing_skips_the_gap() -> None:
    """The run's last job asks past the gap, so its board does not wait it out."""
    passes = Passes([])
    async with _running(passes) as client:
        owner = str(uuid4())
        handle = await _start(client, owner)
        await _passes_reach(passes, 1)
        await _start(client, owner, run_finished=True)
        await _passes_reach(passes, 2)
        await handle.result()
    assert len(passes.calls) == 2


async def test_a_run_finishing_during_a_pass_runs_the_next_at_once() -> None:
    """The flag outlives the pass it arrived during."""
    passes = Passes([])
    passes.gate.clear()
    async with _running(passes) as client:
        owner = str(uuid4())
        handle = await _start(client, owner)
        await _passes_reach(passes, 1)
        await _start(client, owner, run_finished=True)
        await handle.describe()
        passes.gate.set()
        await _passes_reach(passes, 2)
        await handle.result()
    assert len(passes.calls) == 2


@workflow.defn(name="AnalyzeBoardRebuildWorkflow", sandboxed=False)
class GaplessRebuildWorkflow:
    """The workflow before the gap, so its history stands for a run in flight."""

    def __init__(self) -> None:
        """No ask has arrived yet."""
        self.asked = False

    @workflow.signal
    def ask(self) -> None:
        """Run one more pass."""
        self.asked = True

    @workflow.run
    async def run(self, request: AnalyzeRebuildInput) -> None:
        """One pass, and one more for an ask or a mark, with no wait between them."""
        while True:
            self.asked = False
            again = await workflow.execute_activity(
                "analyze_rebuild_pass",
                request,
                start_to_close_timeout=timedelta(minutes=30),
                heartbeat_timeout=timedelta(seconds=request.heartbeat_seconds),
                result_type=bool,
            )
            if not (again or self.asked):
                return


async def test_a_run_begun_before_the_gap_replays_without_it() -> None:
    """A deploy may land mid-run: an older history keeps the path it took."""
    passes = Passes([True, False])
    async with (
        await WorkflowEnvironment.start_time_skipping() as env,
        Worker(
            env.client,
            task_queue=QUEUE,
            workflows=[GaplessRebuildWorkflow],
            activities=[passes.run],
        ),
    ):
        handle = await _start(env.client, str(uuid4()))
        await handle.result()
        history = await handle.fetch_history()
    await Replayer(workflows=[AnalyzeBoardRebuildWorkflow]).replay_workflow(history)


async def test_an_ask_during_a_pass_that_runs_out_of_tries_runs_one_more() -> None:
    """A failed workflow reads no more signals, so it answers the ask before failing."""
    passes = Passes([False], failures=3)
    passes.gate.clear()
    async with _running(passes) as client:
        owner = str(uuid4())
        handle = await _start(client, owner)
        while not passes.calls:
            await asyncio.sleep(0.01)
        await _start(client, owner)
        await handle.describe()
        passes.gate.set()
        await handle.result()
    assert len(passes.calls) == 4


async def test_a_pass_that_runs_out_of_tries_with_no_ask_fails_the_workflow() -> None:
    """With nothing waiting, the failure shows, and a mark stays for the next event."""
    passes = Passes([], failures=3)
    async with _running(passes) as client:
        handle = await _start(client, str(uuid4()))
        with pytest.raises(WorkflowFailureError):
            await handle.result()
    assert len(passes.calls) == 3


async def test_different_owners_run_apart() -> None:
    """Two owners' asks are two workflows."""
    passes = Passes([])
    async with _running(passes) as client:
        first = await _start(client, str(uuid4()))
        second = await _start(client, str(uuid4()))
        await first.result()
        await second.result()
    assert len(passes.calls) == 2


async def test_a_run_that_keeps_finding_marks_continues_as_new() -> None:
    """A fresh run continues as new after 50 passes, and an earlier run keeps 100.
    Its first run's completed passes are counted against the literal 50."""
    passes = Passes([True] * (PASSES_PER_EXECUTION + 1))
    async with _running(passes) as client:
        handle = await _start(client, str(uuid4()))
        first_run = handle.result_run_id
        await handle.result(follow_runs=True)
        closed = await client.get_workflow_handle(
            handle.id, run_id=first_run
        ).fetch_history()
    completed = [
        e for e in closed.events
        if e.event_type == EventType.EVENT_TYPE_ACTIVITY_TASK_COMPLETED
    ]  # fmt: skip
    # The literal 50 the plan sets, not the imported constant, so a changed bound fails.
    assert len(completed) == 50
    assert closed.events[-1].event_type == (
        EventType.EVENT_TYPE_WORKFLOW_EXECUTION_CONTINUED_AS_NEW
    )
    assert len(passes.calls) == PASSES_PER_EXECUTION + 2


async def test_a_run_continues_as_new_when_temporal_suggests_it(monkeypatch) -> None:
    """A suggested rollover ends the run after the pass that found a mark, before 100
    passes. The test server never suggests one, so the test sets it on the info."""
    _suggest_continue_as_new(monkeypatch)
    passes = Passes([True, True, True, False])
    async with _running(passes, unsandboxed=True) as client:
        first = await _start(client, str(uuid4()))
        first_run = first.result_run_id
        await first.result(follow_runs=True)
        closed = await client.get_workflow_handle(
            first.id, run_id=first_run
        ).fetch_history()
    assert len(passes.calls) == 4
    last = closed.events[-1]
    assert last.event_type == EventType.EVENT_TYPE_WORKFLOW_EXECUTION_CONTINUED_AS_NEW


async def test_an_ask_during_a_rollover_runs_a_pass_in_the_new_run(monkeypatch) -> None:
    """An ask that arrives during a pass is still pending when the run rolls over; the
    new run's first pass serves it, so the ask is not lost in the rollover."""
    _suggest_continue_as_new(monkeypatch)
    passes = Passes([False])
    passes.gate.clear()
    async with _running(passes, unsandboxed=True) as client:
        owner = str(uuid4())
        handle = await _start(client, owner)
        first_run = handle.result_run_id
        while not passes.calls:
            await asyncio.sleep(0.01)
        await _start(client, owner)
        await handle.describe()
        passes.gate.set()
        await handle.result(follow_runs=True)
        closed = await client.get_workflow_handle(
            handle.id, run_id=first_run
        ).fetch_history()
    assert closed.events[-1].event_type == (
        EventType.EVENT_TYPE_WORKFLOW_EXECUTION_CONTINUED_AS_NEW
    )
    assert len(passes.calls) == 2


@workflow.defn(name="AnalyzeBoardRebuildWorkflow", sandboxed=False)
class PriorRebuildWorkflow:
    """The run loop as it stood before the history check, copied so its history can be
    recorded and replayed against the current workflow."""

    def __init__(self) -> None:
        """No ask has arrived yet."""
        self.asked = False
        self.run_finished = False

    @workflow.signal
    def ask(self, run_finished: bool = False) -> None:
        """Run one more pass."""
        self.asked = True
        self.run_finished = self.run_finished or run_finished

    @workflow.run
    async def run(self, request: AnalyzeRebuildInput) -> None:
        """Rebuild the owner's marked boards, with the gap, and no history check."""
        gapped = workflow.patched(GAPPED_PASSES)
        for _ in range(PASSES_PER_EXECUTION):
            self.asked = False
            self.run_finished = False
            try:
                again = await workflow.execute_activity(
                    "analyze_rebuild_pass",
                    request,
                    start_to_close_timeout=timedelta(minutes=30),
                    heartbeat_timeout=timedelta(seconds=request.heartbeat_seconds),
                    retry_policy=THREE_ATTEMPTS,
                    result_type=bool,
                )
            except ActivityError:
                if self.asked:
                    continue
                raise
            if gapped:
                with suppress(TimeoutError):
                    await workflow.wait_condition(
                        lambda: self.run_finished, timeout=REBUILD_GAP
                    )
            if not (again or self.asked):
                return
        workflow.continue_as_new(request)


async def test_a_history_recorded_before_the_history_check_replays() -> None:
    """A run begun before the history check keeps the path it took: its history replays
    under the current workflow, which reads the new marker as not patched."""
    passes = Passes([True, False])
    async with (
        await WorkflowEnvironment.start_time_skipping() as env,
        Worker(
            env.client,
            task_queue=QUEUE,
            workflows=[PriorRebuildWorkflow],
            activities=[passes.run],
        ),
    ):
        handle = await _start(env.client, str(uuid4()))
        await handle.result()
        history = await handle.fetch_history()
    await Replayer(workflows=[AnalyzeBoardRebuildWorkflow]).replay_workflow(history)


async def test_a_pre_patch_run_keeps_its_100_pass_bound_on_replay() -> None:
    """A run begun before the history check passes 100 times, then continues as new.
    Its recorded history replays under the current workflow, so a fallback to the
    50-pass bound would diverge from it after pass 50 and fail replay."""
    passes = Passes([True] * (PASSES_PER_EXECUTION + 1))
    async with (
        await WorkflowEnvironment.start_time_skipping() as env,
        Worker(
            env.client,
            task_queue=QUEUE,
            workflows=[PriorRebuildWorkflow],
            activities=[passes.run],
        ),
    ):
        handle = await _start(env.client, str(uuid4()))
        first_run = handle.result_run_id
        await handle.result(follow_runs=True)
        history = await env.client.get_workflow_handle(
            handle.id, run_id=first_run
        ).fetch_history()
    completed = [
        e for e in history.events
        if e.event_type == EventType.EVENT_TYPE_ACTIVITY_TASK_COMPLETED
    ]  # fmt: skip
    assert len(completed) == PASSES_PER_EXECUTION
    await Replayer(workflows=[AnalyzeBoardRebuildWorkflow]).replay_workflow(history)


async def test_a_pass_lost_with_its_worker_times_out_on_its_heartbeat() -> None:
    """A deploy kills a pass mid-run: its heartbeat timeout frees the owner's rebuild,
    where the start-to-close timeout would hold every later ask for 30 minutes."""
    passes = Passes([])
    async with _running(passes) as client:
        await (await _start(client, str(uuid4()))).result()
    assert passes.heartbeat_timeouts == [timedelta(seconds=120)]


async def _no_listing(*_args) -> None:
    """Stand in for a benchmark that is not on the public site."""


@pytest.mark.parametrize(("again", "checked"), [(False, 1), (True, 0)])
async def test_a_quiet_pass_ends_on_the_watched_group_check(
    monkeypatch, again: bool, checked: int
) -> None:
    """A pass that found no new mark checks the owner's watched groups; one that did
    leaves that to the pass after it."""

    async def rebuilt(*_args) -> bool:
        """Answer whether a mark arrived."""
        return again

    calls: list[tuple] = []

    async def launch(*args) -> None:
        """Record the check."""
        calls.append(args)

    monkeypatch.setattr(analyze_rebuild, "rebuild_owner", rebuilt)
    monkeypatch.setattr(analyze_rebuild, "refresh_listed", _no_listing)
    owner = uuid4()
    found = await ActivityEnvironment().run(
        analyze_rebuild.AnalyzeRebuildActivities(None, launch).rebuild,
        AnalyzeRebuildInput("benchmark", str(owner)),
    )
    assert found is again
    assert calls == [("benchmark", owner)] * checked


async def test_a_pass_heartbeats_while_it_rebuilds(monkeypatch) -> None:
    """The real activity beats while the owner's boards rebuild."""

    async def rebuilt(*_args) -> bool:
        """Yield once, so the beat runs, and find no new mark."""
        await asyncio.sleep(0)
        return False

    monkeypatch.setattr(analyze_rebuild, "rebuild_owner", rebuilt)
    monkeypatch.setattr(analyze_rebuild, "refresh_listed", _no_listing)
    beats: list[tuple] = []
    environment = ActivityEnvironment()
    environment.on_heartbeat = lambda *details: beats.append(details)
    await environment.run(
        analyze_rebuild.AnalyzeRebuildActivities(None).rebuild,
        AnalyzeRebuildInput("benchmark", str(uuid4())),
    )
    assert beats


@pytest.mark.parametrize(("kind", "refreshes"), [("benchmark", 1), ("dataset", 0)])
async def test_a_benchmark_pass_refreshes_its_listing_after_its_boards(
    monkeypatch, kind, refreshes
) -> None:
    """The public documents follow the app's boards, and only a benchmark has any."""
    owner, order, sessions = uuid4(), [], object()

    async def rebuild(*_args) -> bool:
        """Record the boards' rebuild."""
        order.append("boards")
        return False

    async def refresh(given, benchmark_id) -> None:
        """Record the refresh and what it was given."""
        assert (given, benchmark_id) == (sessions, owner)
        order.append("listing")

    monkeypatch.setattr(analyze_rebuild, "rebuild_owner", rebuild)
    monkeypatch.setattr(analyze_rebuild, "refresh_listed", refresh)
    activities = analyze_rebuild.AnalyzeRebuildActivities(sessions)
    await ActivityEnvironment().run(
        activities.rebuild, AnalyzeRebuildInput(kind=kind, owner_id=str(owner))
    )
    assert order == ["boards", "listing"][: 1 + refreshes]


async def test_a_failed_listing_refresh_still_checks_the_watched_groups(
    monkeypatch,
) -> None:
    """The refresh raises for the pass's retry, and a run the check owes has started."""
    owner, checked = uuid4(), []

    async def rebuild(*_args) -> bool:
        """Finish with no mark left."""
        return False

    async def refresh(*_args) -> None:
        """Fail as a broken read would."""
        raise RuntimeError("the read broke")

    async def watched(kind, watched_owner) -> None:
        """Record the check."""
        checked.append((kind, watched_owner))

    monkeypatch.setattr(analyze_rebuild, "rebuild_owner", rebuild)
    monkeypatch.setattr(analyze_rebuild, "refresh_listed", refresh)
    activities = analyze_rebuild.AnalyzeRebuildActivities(object(), watched)
    with pytest.raises(RuntimeError, match="the read broke"):
        await ActivityEnvironment().run(
            activities.rebuild,
            AnalyzeRebuildInput(kind="benchmark", owner_id=str(owner)),
        )
    assert checked == [("benchmark", owner)]


async def test_a_failed_watched_check_still_refreshes_the_listing(monkeypatch) -> None:
    """A watched launch that keeps breaking raises for the retry, and the public listing
    has refreshed first, so retries that run out leave no stale page behind."""
    owner, refreshed = uuid4(), []

    async def rebuild(*_args) -> bool:
        """Finish with no mark left."""
        return False

    async def refresh(_sessions, refreshed_owner) -> None:
        """Record the refresh."""
        refreshed.append(refreshed_owner)

    async def watched(*_args) -> None:
        """Fail as a broken launch would."""
        raise RuntimeError("the launch broke")

    monkeypatch.setattr(analyze_rebuild, "rebuild_owner", rebuild)
    monkeypatch.setattr(analyze_rebuild, "refresh_listed", refresh)
    activities = analyze_rebuild.AnalyzeRebuildActivities(object(), watched)
    with pytest.raises(RuntimeError, match="the launch broke"):
        await ActivityEnvironment().run(
            activities.rebuild,
            AnalyzeRebuildInput(kind="benchmark", owner_id=str(owner)),
        )
    assert refreshed == [owner]
