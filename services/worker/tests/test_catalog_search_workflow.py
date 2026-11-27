"""The catalog search build workflow: one builder per burst, and one more pass only
when the catalog changed during a build."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
import test_analyze_rebuild as rebuild_tests
from temporalio import activity, workflow
from temporalio.client import (
    Client,
    WorkflowFailureError,
    WorkflowHandle,
    WorkflowHistory,
)
from temporalio.common import WorkflowIDConflictPolicy
from temporalio.exceptions import CancelledError
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Replayer, UnsandboxedWorkflowRunner, Worker

from ge_worker.workflows import catalog_search as search_workflow
from ge_worker.workflows.catalog_search import CatalogSearchIndexWorkflow

_QUEUE = "catalog-search-test"
_ID = "catalog-search-index"


class _Builds:
    """A stand-in `catalog_search_build` the test can hold open or break."""

    def __init__(self, failures: int = 0) -> None:
        """Break *failures* attempts; let builds through until the gate is cleared."""
        self.calls = 0
        self.runs: list[str | None] = []
        self.started: list[float] = []
        self.failures = failures
        #: A catalog change landing while each build runs.
        self.during: Callable[[], Awaitable[object]] | None = None
        self.gate = asyncio.Event()
        self.gate.set()
        self.arrived = asyncio.Event()

    @activity.defn(name="catalog_search_build")
    async def run(self) -> str:
        """Count the build, wait for the gate, and break if scripted to."""
        self.calls += 1
        self.runs.append(activity.info().workflow_run_id)
        self.started.append(activity.info().started_time.timestamp())
        self.arrived.set()
        await self.gate.wait()
        if self.during:
            await self.during()
        if self.failures:
            self.failures -= 1
            raise RuntimeError("the build broke")
        return "digest"

    def waits(self) -> list[float]:
        """Seconds between one build's start and the next, on the workflow's clock."""
        return [
            round(b - a) for a, b in zip(self.started, self.started[1:], strict=False)
        ]


@asynccontextmanager
async def _environment(
    builds: _Builds, **options: Any
) -> AsyncIterator[WorkflowEnvironment]:
    """A time-skipping Temporal environment with a worker serving the stand-in build."""
    async with (
        await WorkflowEnvironment.start_time_skipping() as env,
        Worker(
            env.client,
            task_queue=_QUEUE,
            workflows=[CatalogSearchIndexWorkflow],
            activities=[builds.run],
            **options,
        ),
    ):
        yield env


@asynccontextmanager
async def _running(builds: _Builds) -> AsyncIterator[Client]:
    """The client of a time-skipping environment serving the stand-in build."""
    async with _environment(builds) as env:
        yield env.client


async def _ask(client: Client) -> WorkflowHandle:
    """Start or join the build exactly as the API's ask does."""
    return await client.start_workflow(
        "CatalogSearchIndexWorkflow",
        {},
        id=_ID,
        task_queue=_QUEUE,
        id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
        start_signal="ask",
    )


async def test_one_ask_builds_once_and_the_workflow_ends() -> None:
    """No later change means no later build."""
    builds = _Builds()
    async with _running(builds) as client:
        await (await _ask(client)).result()
    assert builds.calls == 1


async def test_a_burst_of_asks_before_the_build_shares_one_build() -> None:
    """Every commit in the gap is covered by the snapshot read after it."""
    builds = _Builds()
    async with _running(builds) as client:
        handle = await _ask(client)
        for _ in range(5):
            await _ask(client)
        await handle.result()
    assert builds.calls == 1


async def test_an_ask_during_a_build_earns_exactly_one_more() -> None:
    """A change after the snapshot was read needs another; many cost only one."""
    builds = _Builds()
    builds.gate.clear()
    async with _running(builds) as client:
        handle = await _ask(client)
        await builds.arrived.wait()
        for _ in range(3):
            await _ask(client)
        builds.gate.set()
        await handle.result()
    assert builds.calls == 2


async def test_a_build_that_keeps_failing_is_retried_until_it_lands() -> None:
    """Nothing else asks again, and until a first build lands every search is a 503."""
    builds = _Builds(failures=5)
    async with _running(builds) as client:
        await (await _ask(client)).result()
    assert builds.calls == 6


async def test_an_ask_during_a_failing_build_is_served_by_a_later_build() -> None:
    """The ask ends the first failure wait, and the build that lands read its snapshot
    after the ask, so none follows it."""
    builds = _Builds(failures=3)
    builds.gate.clear()
    async with _running(builds) as client:
        handle = await _ask(client)
        await builds.arrived.wait()
        await _ask(client)
        builds.gate.set()
        await handle.result()
    assert builds.calls == 4
    assert builds.waits() == pytest.approx([120, 180, 240], abs=5)


async def test_a_build_that_always_fails_is_rerun_after_a_doubling_wait() -> None:
    """Over an hour a build that never lands runs 7 times, each failure wait doubled
    and followed by the 2 min gap, where a 2 min retry ceiling made 34 tries."""
    builds = _Builds(failures=1_000)
    async with _environment(builds) as env:
        handle = await _ask(env.client)
        await env.sleep(timedelta(hours=1))
        waits = builds.waits()
        await env.client.get_workflow_handle(handle.id).terminate()
    assert waits == pytest.approx([150, 180, 240, 360, 600, 1080], abs=5)


async def test_asks_during_failing_builds_keep_to_the_gap_after_a_failure() -> None:
    """An ask ends the failure wait but not the 2 min gap, so a busy catalog reruns a
    failing build about 30 times an hour."""
    builds = _Builds(failures=1_000)
    async with _environment(builds) as env:
        builds.during = lambda: _ask(env.client)
        handle = await _ask(env.client)
        await env.sleep(timedelta(hours=1))
        attempts = builds.calls
        await env.client.get_workflow_handle(handle.id).terminate()
    assert 25 <= attempts <= 31


async def test_a_build_that_lands_resets_the_wait_after_the_next_failure() -> None:
    """After a landed build the next one waits the 1 min gap, and its failure waits like
    a first one: 30 s, then the 2 min gap."""
    builds = _Builds(failures=2)
    async with _running(builds) as client:

        async def ask_then_break_the_next_build() -> None:
            """Ask during the build that lands, and break the one that ask earns."""
            if builds.calls == 3:
                await _ask(client)
            if builds.calls == 4:
                builds.failures = 1

        builds.during = ask_then_break_the_next_build
        await (await _ask(client)).result()
    assert builds.waits() == pytest.approx([150, 180, 60, 150], abs=5)


async def test_the_failed_builds_in_a_row_survive_a_continue_as_new(
    monkeypatch,
) -> None:
    """A run that continues as new after a failed build keeps the failure count, so each
    rerun waits the gap plus a failure wait that keeps doubling across the handoff."""
    monkeypatch.setattr(
        workflow.Info,
        "is_continue_as_new_suggested",
        lambda info: (
            info.continued_run_id is None and info.get_current_history_length() >= 20
        ),
    )
    builds = _Builds(failures=3)
    async with _environment(builds, workflow_runner=UnsandboxedWorkflowRunner()) as env:
        await (await _ask(env.client)).result()
    assert builds.waits() == pytest.approx([150, 180, 240], abs=5)
    assert len(set(builds.runs)) == 2


async def test_a_build_cut_by_a_worker_restart_is_run_again(monkeypatch) -> None:
    """A stopping worker cuts the build, which counts as a failed one, so the next
    worker builds again after the failure wait and the gap, and the workflow ends."""
    # The first build starts on a held server clock, so its gap runs in real time.
    monkeypatch.setattr(search_workflow, "BUILD_GAP", timedelta(seconds=0.01))
    builds = _Builds()
    builds.gate.clear()
    async with await WorkflowEnvironment.start_time_skipping() as env:
        # No cache, so no sticky queue holds a task for the worker that stopped.
        serving: dict[str, Any] = {
            "task_queue": _QUEUE,
            "workflows": [CatalogSearchIndexWorkflow],
            "activities": [builds.run],
            "max_cached_workflows": 0,
            "workflow_runner": UnsandboxedWorkflowRunner(),
        }
        async with asyncio.timeout(60):
            async with Worker(env.client, **serving):
                handle = await _ask(env.client)
                await builds.arrived.wait()
            builds.gate.set()
            async with Worker(env.client, **serving):
                await handle.result()
    assert builds.calls == 2
    assert builds.waits()[0] >= 150


async def test_cancelling_the_builder_during_a_build_ends_it() -> None:
    """A cancel during a build reaches the run as a cancelled activity: the run ends
    cancelled instead of counting it as a failed build and waiting."""
    builds = _Builds()
    builds.gate.clear()
    async with _environment(builds) as env:
        handle = await _ask(env.client)
        # Review finding (sleep may outrun the build timer) shown invalid: the test
        # server holds its clock while the first workflow task is pending, so it cannot
        # jump past a timer not yet set; the arrival wait covers the rest of that task.
        await env.sleep(search_workflow.BUILD_GAP)
        async with asyncio.timeout(10):
            await builds.arrived.wait()
        await handle.cancel()
        with pytest.raises(WorkflowFailureError) as ended:
            await asyncio.wait_for(handle.result(), 10)
    assert isinstance(ended.value.cause, CancelledError)
    assert builds.calls == 1


async def test_an_ask_after_the_last_build_starts_a_new_workflow() -> None:
    """The next catalog change after a quiet end still reaches a build."""
    builds = _Builds()
    async with _running(builds) as client:
        await (await _ask(client)).result()
        await (await _ask(client)).result()
    assert builds.calls == 2


async def test_asks_arriving_during_builds_end_the_run_on_the_servers_suggestion(
    monkeypatch,
) -> None:
    """Repeated asks during builds hand over when Temporal suggests continue-as-new."""
    monkeypatch.setattr(search_workflow, "BUILD_GAP", timedelta(seconds=0.01))
    builds = _Builds()
    builds.gate.clear()
    async with (
        rebuild_tests._suggesting_server(rebuild_tests.SUGGEST_AT) as env,
        Worker(
            env.client,
            task_queue=_QUEUE,
            workflows=[CatalogSearchIndexWorkflow],
            activities=[builds.run],
            workflow_runner=UnsandboxedWorkflowRunner(),
        ),
    ):
        handle = await _ask(env.client)
        for opened in range(1, 7):
            async with asyncio.timeout(10):
                while builds.calls < opened:
                    builds.arrived.clear()
                    await builds.arrived.wait()
            for _ in range(15):
                await _ask(env.client)
            builds.gate.set()
            builds.gate.clear()
        async with asyncio.timeout(10):
            while builds.calls < 7:
                builds.arrived.clear()
                await builds.arrived.wait()
        runs = list(dict.fromkeys(builds.runs))
        histories = [
            await env.client.get_workflow_handle(handle.id, run_id=run).fetch_history()
            for run in runs
        ]
        await env.client.get_workflow_handle(handle.id).terminate()
        builds.gate.set()
    assert len(runs) > 1
    assert max(len(h.events) for h in histories) < 3 * rebuild_tests.SUGGEST_AT
    await Replayer(workflows=[CatalogSearchIndexWorkflow]).replay_workflow(histories[0])


async def test_a_run_past_the_suggestion_before_the_change_still_replays() -> None:
    """A run open at deploy, past the server's suggestion (62 events, recorded before
    suggested hand-over), replays its builds and does not hand over."""
    recorded = (
        Path(__file__).parent / "data" / "catalog_search_past_suggestion_history.json"
    )
    history = WorkflowHistory.from_json("catalog-search-index", recorded.read_text())
    await Replayer(workflows=[CatalogSearchIndexWorkflow]).replay_workflow(history)
