"""The round registry workflow: one registrar per burst of marks, and one more pass
only when a dataset was marked during a pass."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import timedelta
from typing import Any, cast

import pytest
import test_analyze_rebuild as rebuild_tests
import test_score_drain_workflow as drain_tests
from temporalio import activity, workflow
from temporalio.client import Client, WorkflowFailureError, WorkflowHandle
from temporalio.exceptions import CancelledError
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
    """A stand-in `housekeeping` activity the test can hold open, break, or give a step
    to run at the end of a numbered clean pass."""

    def __init__(self, failures: int = 0) -> None:
        """Break *failures* attempts; let passes through until the gate is cleared."""
        self.methods: list[str] = []
        self.runs: list[str | None] = []
        self.started: list[float] = []
        self.failures = failures
        self.during: dict[int, Callable[[], Awaitable[object]]] = {}
        self.gate = asyncio.Event()
        self.gate.set()
        self.arrived = asyncio.Event()

    @activity.defn(name="housekeeping")
    async def run(self, method: str) -> None:
        """Record the sweep it was asked for, wait for the gate, break if scripted, and
        otherwise run this pass's step, if it has one."""
        self.methods.append(method)
        self.runs.append(activity.info().workflow_run_id)
        self.started.append(activity.info().started_time.timestamp())
        self.arrived.set()
        await self.gate.wait()
        if self.failures:
            self.failures -= 1
            raise RuntimeError("a dataset failed and kept its marks")
        if step := self.during.pop(len(self.methods), None):
            await step()

    def waits(self) -> list[float]:
        """Seconds between one pass's start and the next, on the workflow's clock."""
        return [
            round(b - a) for a, b in zip(self.started, self.started[1:], strict=False)
        ]


@asynccontextmanager
async def _running(
    passes: _Passes, **options: Any
) -> AsyncIterator[WorkflowEnvironment]:
    """A time-skipping Temporal environment with a worker serving the stand-in pass."""
    async with (
        await WorkflowEnvironment.start_time_skipping() as env,
        Worker(
            env.client,
            task_queue=SETTINGS.control_task_queue,
            workflows=[RoundRegistryWorkflow],
            activities=[passes.run],
            **options,
        ),
    ):
        yield env


async def _ask(client: Client) -> WorkflowHandle[Any, Any]:
    """Ask exactly as a marking commit's starter does, and return the registrar's
    handle, which lets the time-skipping server skip its gap while the test waits."""
    starts = drain_tests._Starts(client)
    starter = TemporalDatasetWorkflowClient(SETTINGS, client=cast(Client, starts))
    await starter.start_round_registry()
    assert starts.handle is not None
    return starts.handle


async def _finished(registrar: WorkflowHandle[Any, Any]) -> None:
    """Wait for the deployment's registrar to end, across any continue-as-new."""
    await registrar.result(follow_runs=True)


async def _timeline(registrar: WorkflowHandle[Any, Any]) -> list[str]:
    """Each timer's start (its seconds), end ("fired" or "cancelled") and each pass, in
    history order, so dispatch delay cannot move a step and overlapping timers show."""
    steps: list[str] = []
    for event in (await registrar.fetch_history()).events:
        if event.HasField("timer_started_event_attributes"):
            fire = event.timer_started_event_attributes.start_to_fire_timeout
            steps.append(str(round(fire.ToTimedelta().total_seconds())))
        elif event.HasField("timer_fired_event_attributes"):
            steps.append("fired")
        elif event.HasField("timer_canceled_event_attributes"):
            steps.append("cancelled")
        elif event.HasField("activity_task_scheduled_event_attributes"):
            steps.append("pass")
    return steps


async def test_one_ask_runs_the_round_sweep_once_and_the_workflow_ends() -> None:
    """The pass is the registry sweep, and no later mark means no later pass."""
    passes = _Passes()
    async with _running(passes) as env:
        await _finished(await _ask(env.client))
    assert passes.methods == ["register_completed_rounds"]


async def test_a_burst_of_asks_before_the_pass_shares_one_pass() -> None:
    """Every mark committed in the gap is read by the pass that follows it."""
    passes = _Passes()
    async with _running(passes) as env:
        registrars = [await _ask(env.client) for _ in range(6)]
        await _finished(registrars[-1])
    assert len(passes.methods) == 1


async def test_an_ask_during_a_pass_earns_exactly_one_more() -> None:
    """A mark after the pass read the marks needs another pass; many cost only one."""
    passes = _Passes()
    passes.gate.clear()
    async with _running(passes) as env:
        await _ask(env.client)
        # Skip the gap so the first pass opens; the server skips nothing on its own.
        await env.sleep(registry_workflow.REGISTRY_GAP)
        async with asyncio.timeout(10):
            await passes.arrived.wait()
        registrars = [await _ask(env.client) for _ in range(3)]
        passes.gate.set()
        await _finished(registrars[-1])
    assert len(passes.methods) == 2


async def test_each_pass_waits_the_gap_after_the_ask_that_earned_it() -> None:
    """The first pass starts one gap after the first ask, and an ask during a clean pass
    earns another pass one gap later."""
    passes = _Passes()
    async with _running(passes) as env:
        passes.during[1] = lambda: _ask(env.client)
        registrar = await _ask(env.client)
        await _finished(registrar)
        steps = await _timeline(registrar)
    assert steps == ["300", "fired", "pass", "300", "fired", "pass"]


async def test_cancelling_the_registrar_during_a_pass_ends_it() -> None:
    """A cancel during a pass reaches the run as a cancelled activity: the registrar
    ends cancelled instead of counting it as a failed pass and waiting."""
    passes = _Passes()
    passes.gate.clear()
    async with _running(passes) as env:
        registrar = await _ask(env.client)
        await env.sleep(registry_workflow.REGISTRY_GAP)
        async with asyncio.timeout(10):
            await passes.arrived.wait()
        await registrar.cancel()
        with pytest.raises(WorkflowFailureError) as ended:
            await asyncio.wait_for(registrar.result(), 10)
    assert isinstance(ended.value.cause, CancelledError)
    assert len(passes.methods) == 1


async def test_a_pass_that_keeps_failing_is_retried_until_it_lands() -> None:
    """With no row behind it, a failed dataset's marks wait for this retry."""
    passes = _Passes(failures=4)
    async with _running(passes) as env:
        await _finished(await _ask(env.client))
    assert len(passes.methods) == 5


async def test_a_dataset_that_keeps_failing_is_read_less_often_than_mains_row() -> None:
    """Over an hour a pass that always fails still runs again, at most the 12 times
    main's five-minute row read the same marks."""
    passes = _Passes(failures=1_000)
    async with _running(passes) as env:
        await _ask(env.client)
        await env.sleep(timedelta(minutes=60))
        attempts = len(passes.methods)
        await env.client.get_workflow_handle(
            SETTINGS.round_registry_workflow_id
        ).terminate()
    assert 1 < attempts <= 12


async def test_the_failed_passes_in_a_row_survive_a_continue_as_new(
    monkeypatch,
) -> None:
    """A run that continues as new after a failed pass keeps the failure count, so each
    rerun waits the gap plus a failure wait that keeps doubling across the handoff."""
    monkeypatch.setattr(
        workflow.Info,
        "is_continue_as_new_suggested",
        lambda info: (
            info.continued_run_id is None and info.get_current_history_length() >= 20
        ),
    )
    passes = _Passes(failures=3)
    async with _running(passes, workflow_runner=UnsandboxedWorkflowRunner()) as env:
        await _finished(await _ask(env.client))
    assert passes.waits() == [330, 360, 420]
    assert len(set(passes.runs)) == 2


async def test_an_ask_ends_the_wait_after_a_failed_pass_at_once() -> None:
    """An ask 10 s into the 30 s wait after a failed pass ends that wait: the same run
    reruns one gap after the ask, not one gap after the whole wait."""
    passes = _Passes(failures=1)
    async with _running(passes) as env:
        registrar = await _ask(env.client)
        await env.sleep(registry_workflow.REGISTRY_GAP)
        async with asyncio.timeout(10):
            await passes.arrived.wait()
        # The server skips these 10 s only once the failed pass's wait has begun.
        await env.sleep(timedelta(seconds=10))
        await _ask(env.client)
        await _finished(registrar)
        steps = await _timeline(registrar)
    # Review finding (Devin) shown invalid: the workflow task that takes the ask
    # cancels the failure wait's timer as its timeout exits, then starts the next gap,
    # and history records one task's commands in the order they were issued.
    assert steps == [
        *["300", "fired", "pass", "30", "cancelled"],
        *["300", "fired", "pass"],
    ]
    assert len(set(passes.runs)) == 1


async def test_the_wait_doubles_per_failed_pass_and_resets_after_a_clean_one() -> None:
    """Reruns wait the gap plus 30 s, then 60 s. A mark during the clean third pass
    earns a pass one gap later, and the failure after it waits 30 s again, not 120 s."""
    passes = _Passes(failures=2)
    async with _running(passes) as env:

        async def mark_then_break_the_next_pass() -> None:
            """A mark commits during the clean pass, and the pass it earns fails."""
            await _ask(env.client)
            passes.failures = 1

        passes.during[3] = mark_then_break_the_next_pass
        registrar = await _ask(env.client)
        await _finished(registrar)
        steps = await _timeline(registrar)
    assert steps == [
        *["300", "fired", "pass", "30", "fired"],
        *["300", "fired", "pass", "60", "fired"],
        *["300", "fired", "pass"],
        *["300", "fired", "pass", "30", "fired"],
        *["300", "fired", "pass"],
    ]


async def test_an_ask_after_the_last_pass_starts_a_new_workflow() -> None:
    """The next mark after a quiet end still reaches a pass."""
    passes = _Passes()
    async with _running(passes) as env:
        await _finished(await _ask(env.client))
        await _finished(await _ask(env.client))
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
