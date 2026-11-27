"""The round registry workflow: one registrar per burst of marks, and one more pass
only when a dataset was marked during a pass."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta

import test_analyze_rebuild as rebuild_tests
from temporalio import activity
from temporalio.client import Client
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Replayer, UnsandboxedWorkflowRunner, Worker

from ge_api.services.temporal_control import TemporalDatasetWorkflowClient
from ge_core.config import TemporalSettings
from ge_worker import main as worker_main
from ge_worker.activities import JobActivities
from ge_worker.settings import WorkerSettings
from ge_worker.workflows import round_registry as registry_workflow
from ge_worker.workflows.round_registry import RoundRegistryWorkflow

SETTINGS = TemporalSettings(control_task_queue="round-registry-test")


class _Passes:
    """A stand-in `housekeeping` activity the test can hold open or break."""

    def __init__(self, failures: int = 0) -> None:
        """Break *failures* attempts; let passes through until the gate is cleared."""
        self.methods: list[str] = []
        self.runs: list[str | None] = []
        self.failures = failures
        self.gate = asyncio.Event()
        self.gate.set()
        self.arrived = asyncio.Event()

    @activity.defn(name="housekeeping")
    async def run(self, method: str) -> None:
        """Record the sweep it was asked for, wait for the gate, break if scripted."""
        self.methods.append(method)
        self.runs.append(activity.info().workflow_run_id)
        self.arrived.set()
        await self.gate.wait()
        if self.failures:
            self.failures -= 1
            raise RuntimeError("a dataset failed and kept its marks")


@asynccontextmanager
async def _running(passes: _Passes) -> AsyncIterator[Client]:
    """A time-skipping Temporal client with a worker serving the stand-in pass."""
    async with (
        await WorkflowEnvironment.start_time_skipping() as env,
        Worker(
            env.client,
            task_queue=SETTINGS.control_task_queue,
            workflows=[RoundRegistryWorkflow],
            activities=[passes.run],
        ),
    ):
        yield env.client


async def _ask(client: Client) -> None:
    """Ask exactly as a marking commit's starter does."""
    await TemporalDatasetWorkflowClient(SETTINGS, client=client).start_round_registry()


async def _finished(client: Client) -> None:
    """Wait for the deployment's registrar to end."""
    await client.get_workflow_handle(SETTINGS.round_registry_workflow_id).result()


async def test_one_ask_runs_the_round_sweep_once_and_the_workflow_ends() -> None:
    """The pass is the registry sweep, and no later mark means no later pass."""
    passes = _Passes()
    async with _running(passes) as client:
        await _ask(client)
        await _finished(client)
    assert passes.methods == ["register_completed_rounds"]


async def test_a_burst_of_asks_before_the_pass_shares_one_pass() -> None:
    """Every mark committed in the gap is read by the pass that follows it."""
    passes = _Passes()
    async with _running(passes) as client:
        for _ in range(6):
            await _ask(client)
        await _finished(client)
    assert len(passes.methods) == 1


async def test_an_ask_during_a_pass_earns_exactly_one_more() -> None:
    """A mark after the pass read the marks needs another pass; many cost only one."""
    passes = _Passes()
    passes.gate.clear()
    async with _running(passes) as client:
        await _ask(client)
        await passes.arrived.wait()
        for _ in range(3):
            await _ask(client)
        passes.gate.set()
        await _finished(client)
    assert len(passes.methods) == 2


async def test_a_pass_that_keeps_failing_is_retried_until_it_lands() -> None:
    """With no row behind it, a failed dataset's marks wait for this retry."""
    passes = _Passes(failures=4)
    async with _running(passes) as client:
        await _ask(client)
        await _finished(client)
    assert len(passes.methods) == 5


async def test_an_ask_after_the_last_pass_starts_a_new_workflow() -> None:
    """The next mark after a quiet end still reaches a pass."""
    passes = _Passes()
    async with _running(passes) as client:
        await _ask(client)
        await _finished(client)
        await _ask(client)
        await _finished(client)
    assert len(passes.methods) == 2


async def test_asks_arriving_during_passes_end_the_run_on_the_servers_suggestion(
    monkeypatch,
) -> None:
    """Repeated asks during passes hand over when Temporal suggests continue-as-new."""
    monkeypatch.setattr(registry_workflow, "REGISTRY_GAP", timedelta(seconds=0.01))
    passes = _Passes()
    passes.gate.clear()
    async with (
        rebuild_tests._suggesting_server(rebuild_tests.SUGGEST_AT) as env,
        Worker(
            env.client,
            task_queue=SETTINGS.control_task_queue,
            workflows=[RoundRegistryWorkflow],
            activities=[passes.run],
            workflow_runner=UnsandboxedWorkflowRunner(),
        ),
    ):
        await _ask(env.client)
        for opened in range(1, 7):
            async with asyncio.timeout(10):
                while len(passes.methods) < opened:
                    passes.arrived.clear()
                    await passes.arrived.wait()
            for _ in range(15):
                await _ask(env.client)
            passes.gate.set()
            passes.gate.clear()
        async with asyncio.timeout(10):
            while len(passes.methods) < 7:
                passes.arrived.clear()
                await passes.arrived.wait()
        workflow_id = SETTINGS.round_registry_workflow_id
        runs = list(dict.fromkeys(passes.runs))
        histories = [
            await env.client.get_workflow_handle(
                workflow_id, run_id=run
            ).fetch_history()
            for run in runs
        ]
        await env.client.get_workflow_handle(workflow_id).terminate()
        passes.gate.set()
    assert len(runs) > 1
    assert max(len(h.events) for h in histories) < 3 * rebuild_tests.SUGGEST_AT
    await Replayer(workflows=[RoundRegistryWorkflow]).replay_workflow(histories[0])


def test_the_control_worker_serves_the_registrar_and_its_sweep(monkeypatch) -> None:
    """An ask lands on the control queue, so its worker runs the workflow and the
    `housekeeping` activity the pass calls; without them the ask would wait forever."""
    built: list[dict] = []
    monkeypatch.setattr(
        worker_main, "Worker", lambda client, **kwargs: built.append(kwargs)
    )
    activities = JobActivities(object(), object(), TemporalSettings(), host_queue="q")  # type: ignore[arg-type]

    worker_main._worker(object(), "control", "q", activities, WorkerSettings())  # type: ignore[arg-type]

    assert RoundRegistryWorkflow in built[0]["workflows"]
    assert "housekeeping" in {
        worker_main.activity_name(fn) for fn in built[0]["activities"]
    }
