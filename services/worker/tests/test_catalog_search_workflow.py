"""The catalog search build workflow: one builder per burst, and one more pass only
when the catalog changed during a build."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path

import test_analyze_rebuild as rebuild_tests
from temporalio import activity
from temporalio.client import Client, WorkflowHandle, WorkflowHistory
from temporalio.common import WorkflowIDConflictPolicy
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
        self.failures = failures
        self.gate = asyncio.Event()
        self.gate.set()
        self.arrived = asyncio.Event()

    @activity.defn(name="catalog_search_build")
    async def run(self) -> str:
        """Count the build, wait for the gate, and break if scripted to."""
        self.calls += 1
        self.runs.append(activity.info().workflow_run_id)
        self.arrived.set()
        await self.gate.wait()
        if self.failures:
            self.failures -= 1
            raise RuntimeError("the build broke")
        return "digest"


@asynccontextmanager
async def _running(builds: _Builds) -> AsyncIterator[Client]:
    """A time-skipping Temporal client with a worker serving the stand-in build."""
    async with (
        await WorkflowEnvironment.start_time_skipping() as env,
        Worker(
            env.client,
            task_queue=_QUEUE,
            workflows=[CatalogSearchIndexWorkflow],
            activities=[builds.run],
        ),
    ):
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


async def test_an_ask_during_a_failing_build_still_earns_one_more() -> None:
    """The build that lands read its snapshot before the ask, so one more follows."""
    builds = _Builds(failures=3)
    builds.gate.clear()
    async with _running(builds) as client:
        handle = await _ask(client)
        await builds.arrived.wait()
        await _ask(client)
        builds.gate.set()
        await handle.result()
    assert builds.calls == 5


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
