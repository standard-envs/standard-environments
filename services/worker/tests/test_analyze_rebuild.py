"""The Analyze board rebuild workflow: one run per owner however many ask, one more
pass when a mark arrives during a pass, and a history that stays short."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta
from uuid import uuid4

import pytest
from temporalio import activity, workflow
from temporalio.client import Client, WorkflowFailureError
from temporalio.common import WorkflowIDConflictPolicy
from temporalio.testing import ActivityEnvironment, WorkflowEnvironment
from temporalio.worker import Replayer, Worker

from ge_worker import analyze_rebuild
from ge_worker.workflows.analyze_rebuild import (
    PASSES_PER_EXECUTION,
    AnalyzeBoardFollowWorkflow,
    AnalyzeBoardRebuildWorkflow,
    AnalyzeFollowInput,
    AnalyzeRebuildInput,
)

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
async def _running(passes: Passes) -> AsyncIterator[Client]:
    """A time-skipping Temporal client with a worker serving the scripted pass."""
    async with await WorkflowEnvironment.start_time_skipping() as env:
        worker = Worker(
            env.client,
            task_queue=QUEUE,
            workflows=[AnalyzeBoardRebuildWorkflow],
            activities=[passes.run],
        )
        async with worker:
            yield env.client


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
    """After the pass budget the run continues as new instead of growing its history."""
    passes = Passes([True] * (PASSES_PER_EXECUTION + 1))
    async with _running(passes) as client:
        handle = await _start(client, str(uuid4()))
        await handle.result(follow_runs=True)
    assert len(passes.calls) == PASSES_PER_EXECUTION + 2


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


class FollowPasses:
    """A stand-in `analyze_follow_pass` that records each burst it is given."""

    def __init__(self, failures: int = 0) -> None:
        """Break *failures* attempts, then answer."""
        self.failures = failures
        self.calls: list[list[list[object]]] = []
        self.gate = asyncio.Event()
        self.gate.set()

    @activity.defn(name="analyze_follow_pass")
    async def run(self, request: AnalyzeFollowInput) -> None:
        """Record the pass's changes and wait for the gate."""
        self.calls.append(request.changes)
        await self.gate.wait()
        if self.failures:
            self.failures -= 1
            raise RuntimeError("the pass broke")


async def _signal(client: Client, owner: str, changes: list[list[object]]):
    """Signal the owner's follow exactly as the API's starter does."""
    return await client.start_workflow(
        "AnalyzeBoardFollowWorkflow",
        {"kind": "benchmark", "owner_id": owner},
        id=f"analyze-follow-benchmark-{owner}",
        task_queue=QUEUE,
        id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
        start_signal="changed",
        start_signal_args=[changes],
    )


@asynccontextmanager
async def _following(passes: FollowPasses) -> AsyncIterator[Client]:
    """A time-skipping client with a worker serving the scripted follow pass."""
    async with await WorkflowEnvironment.start_time_skipping() as env:
        worker = Worker(
            env.client,
            task_queue=QUEUE,
            workflows=[AnalyzeBoardFollowWorkflow],
            activities=[passes.run],
        )
        async with worker:
            yield env.client


async def test_signals_during_a_follow_pass_run_one_more_pass_with_all_of_them() -> (
    None
):
    """Many signals while a pass is open join one workflow; the next pass takes every
    family and digest they named, merged, and nothing waits after it."""
    passes = FollowPasses()
    passes.gate.clear()
    owner = str(uuid4())
    async with _following(passes) as client:
        handle = await _signal(client, owner, [["o", "a", ["d1"]]])
        while not passes.calls:
            await asyncio.sleep(0.01)
        for digest in ("d2", "d3"):
            await _signal(client, owner, [["o", "a", [digest]], ["o", "b", [digest]]])
        passes.gate.set()
        await handle.result()
    assert passes.calls == [
        [["o", "a", ["d1"]]],
        [["o", "a", ["d2", "d3"]], ["o", "b", ["d2", "d3"]]],
    ]


async def test_a_follow_pass_that_fails_is_dropped_and_the_next_signal_runs() -> None:
    """A pass that keeps failing ends nothing: the workflow goes on to what waits."""
    passes = FollowPasses(failures=3)
    owner = str(uuid4())
    async with _following(passes) as client:
        handle = await _signal(client, owner, [["o", "a", ["d1"]]])
        await handle.result()
    assert len(passes.calls) == 3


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
