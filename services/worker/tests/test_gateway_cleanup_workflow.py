"""The gateway cleanup workflow: one run per deployment however many commits ask, one
more pass per ask in a pass, a refused pass rerun after a wait, a short history."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest
from temporalio import activity, workflow
from temporalio.client import Client, WorkflowFailureError, WorkflowHandle
from temporalio.exceptions import ApplicationError, CancelledError
from temporalio.testing import ActivityEnvironment, WorkflowEnvironment
from temporalio.worker import UnsandboxedWorkflowRunner, Worker
from temporalio.worker.workflow_sandbox import SandboxedWorkflowRunner

from ge_api.services.temporal_control import TemporalDatasetWorkflowClient
from ge_core.config import TemporalSettings
from ge_worker import main as worker_main
from ge_worker.activities import JobActivities
from ge_worker.gateway_cleanup import GatewayCleanupActivities
from ge_worker.service import GatewayCleanupRefused, JobService
from ge_worker.settings import WorkerSettings
from ge_worker.workflows import gateway_cleanup as cleanup_workflow
from ge_worker.workflows.gateway_cleanup import GatewayCleanupWorkflow
from ge_worker.workflows.retry import FIRST_FAILURE_WAIT, THREE_ATTEMPTS

SETTINGS = TemporalSettings(control_task_queue="gateway-cleanup-test")
#: A scripted answer: the pass raises a non-retryable error, as a refused step does.
REFUSED = None


class Passes:
    """A stand-in `gateway_cleanup_pass` that answers from a script."""

    def __init__(self, answers: list[bool | None], failures: int = 0) -> None:
        """Break *failures* attempts, then answer from *answers*, then True."""
        self.answers = list(answers)
        self.failures = failures
        self.calls = 0
        self.runs: list[str | None] = []
        self.started: list[float] = []
        self.heartbeat_timeouts: list[timedelta | None] = []
        self.gate = asyncio.Event()
        self.gate.set()
        self.arrived = asyncio.Event()

    @activity.defn(name="gateway_cleanup_pass")
    async def run(self) -> None:
        """Record the pass, wait for the gate, and answer the next scripted value."""
        self.calls += 1
        self.runs.append(activity.info().workflow_run_id)
        self.started.append(activity.info().started_time.timestamp())
        self.heartbeat_timeouts.append(activity.info().heartbeat_timeout)
        self.arrived.set()
        await self.gate.wait()
        if self.failures:
            self.failures -= 1
            raise RuntimeError("the database is restarting")
        if (self.answers.pop(0) if self.answers else True) is REFUSED:
            raise ApplicationError("the gateway refused", non_retryable=True)

    def waits(self) -> list[float]:
        """Seconds between one pass's start and the next, on the workflow's clock."""
        return [
            round(b - a) for a, b in zip(self.started, self.started[1:], strict=False)
        ]


@asynccontextmanager
async def _running(
    passes: Passes, *, unsandboxed: bool = False
) -> AsyncIterator[Client]:
    """A time-skipping Temporal client with a worker serving the scripted pass; the
    sandbox re-imports the workflow, so a test that patches it sets *unsandboxed*."""
    async with await WorkflowEnvironment.start_time_skipping() as env:
        worker = Worker(
            env.client,
            task_queue=SETTINGS.control_task_queue,
            workflows=[GatewayCleanupWorkflow],
            activities=[passes.run],
            workflow_runner=(
                UnsandboxedWorkflowRunner()
                if unsandboxed
                else SandboxedWorkflowRunner()
            ),
        )
        async with worker:
            yield env.client


async def _passes_reach(passes: Passes, count: int) -> None:
    """Wait up to 10 s for *count* passes; with no result awaited, no time skips."""
    async with asyncio.timeout(10):
        while passes.calls < count:
            passes.arrived.clear()
            await passes.arrived.wait()


class _Starts:
    """The test client as the starter sees it, keeping the handle each start returns;
    the time-skipping server skips a run's timers only while that handle waits."""

    def __init__(self, client: Client) -> None:
        """Forward starts to *client*."""
        self.client = client
        self.handle: WorkflowHandle[Any, Any] | None = None

    async def start_workflow(
        self, *args: Any, **kwargs: Any
    ) -> WorkflowHandle[Any, Any]:
        """Start as asked, and keep the handle."""
        self.handle = await self.client.start_workflow(*args, **kwargs)
        return self.handle


async def _ask(client: Client) -> WorkflowHandle[Any, Any]:
    """Ask for cleanup exactly as a commit's starter does, and return its handle."""
    starts = _Starts(client)
    starter = TemporalDatasetWorkflowClient(SETTINGS, client=cast(Client, starts))
    await starter.start_gateway_cleanup()
    assert starts.handle is not None
    return starts.handle


async def _result(run: WorkflowHandle[Any, Any]) -> None:
    """Wait for the cleanup to finish, across any continue-as-new."""
    await run.result(follow_runs=True)


async def test_every_ask_while_a_pass_runs_joins_one_cleanup() -> None:
    """Twenty asks during an open pass cost one run and one more pass, not twenty: the
    pass may have read its rows before their commits."""
    passes = Passes([])
    passes.gate.clear()
    async with _running(passes) as client:
        runs = [await _ask(client) for _ in range(20)]
        passes.gate.set()
        await _result(runs[-1])
    assert passes.calls == 2
    assert len(set(passes.runs)) == 1


async def test_a_pass_with_nothing_asked_during_it_ends_the_run() -> None:
    """A clean pass nobody asked during closes the run, so an idle deployment holds no
    open workflow."""
    passes = Passes([])
    async with _running(passes) as client:
        await _result(await _ask(client))
    assert passes.calls == 1


async def test_a_pass_out_of_tries_waits_and_runs_again() -> None:
    """A pass failing its three tries does not fail the run: it waits 30 s and passes
    again, and that clean pass ends the run."""
    passes = Passes([], failures=THREE_ATTEMPTS.maximum_attempts)
    async with _running(passes) as client:
        await _result(await _ask(client))
    assert passes.calls == THREE_ATTEMPTS.maximum_attempts + 1
    assert passes.waits()[-1] == FIRST_FAILURE_WAIT.total_seconds()


async def test_the_wait_doubles_per_refused_pass() -> None:
    """A refused pass waits 30 s, the next 60 s, and a clean pass ends the run."""
    passes = Passes([REFUSED, REFUSED, True])
    async with _running(passes) as client:
        await _result(await _ask(client))
    assert passes.waits() == [30, 60]


async def test_cancelling_the_cleanup_during_a_pass_ends_it() -> None:
    """A cancel during a pass reaches the run as a cancelled activity: the run ends
    cancelled instead of counting it as a refused pass and waiting."""
    passes = Passes([])
    passes.gate.clear()
    async with _running(passes) as client:
        run = await _ask(client)
        await _passes_reach(passes, 1)
        await run.cancel()
        with pytest.raises(WorkflowFailureError) as ended:
            await asyncio.wait_for(run.result(), 10)
    assert isinstance(ended.value.cause, CancelledError)
    assert passes.calls == 1


async def test_an_ask_ends_the_wait_after_a_refused_pass_at_once() -> None:
    """No time skips here, so only the ask can start the second pass inside 10 s, and
    the same run takes it: a failed run would leave the ask to start a new one."""
    passes = Passes([REFUSED, True])
    async with _running(passes) as client:
        await _ask(client)
        await _passes_reach(passes, 1)
        await asyncio.sleep(0.2)
        assert passes.calls == 1
        run = await _ask(client)
        await _passes_reach(passes, 2)
        await _result(run)
    assert passes.calls == 2
    assert len(set(passes.runs)) == 1


async def test_the_refused_passes_in_a_row_survive_a_continue_as_new(
    monkeypatch,
) -> None:
    """A run that hands over mid-refusal keeps its count, so the next wait doubles on
    from where the last run stopped."""
    monkeypatch.setattr(
        workflow.Info,
        "is_continue_as_new_suggested",
        lambda info: (
            info.continued_run_id is None and info.get_current_history_length() >= 20
        ),
    )
    passes = Passes([REFUSED, REFUSED, REFUSED, True])
    async with _running(passes, unsandboxed=True) as client:
        await _result(await _ask(client))
    assert not hasattr(cleanup_workflow, "PASSES_PER_EXECUTION")
    assert passes.waits() == [30, 60, 120]
    assert len(set(passes.runs)) == 2


async def test_asks_arriving_during_passes_end_the_run_on_the_servers_suggestion() -> (
    None
):
    """Repeated asks during cleanup passes hand over when Temporal suggests it."""
    import test_analyze_rebuild as rebuild_tests
    from temporalio.worker import Replayer

    passes = Passes([])
    passes.gate.clear()
    async with (
        rebuild_tests._suggesting_server(rebuild_tests.SUGGEST_AT) as env,
        Worker(
            env.client,
            task_queue=SETTINGS.control_task_queue,
            workflows=[GatewayCleanupWorkflow],
            activities=[passes.run],
        ),
    ):
        run = await _ask(env.client)
        for opened in range(1, 7):
            await _passes_reach(passes, opened)
            for _ in range(15):
                await _ask(env.client)
            passes.gate.set()
            passes.gate.clear()
        await _passes_reach(passes, 7)
        runs = list(dict.fromkeys(passes.runs))
        histories = [
            await env.client.get_workflow_handle(run.id, run_id=item).fetch_history()
            for item in runs
        ]
        await env.client.get_workflow_handle(run.id).terminate()
        passes.gate.set()
    assert len(runs) > 1
    assert max(len(h.events) for h in histories) < 3 * rebuild_tests.SUGGEST_AT
    await Replayer(workflows=[GatewayCleanupWorkflow]).replay_workflow(histories[0])


async def test_a_pass_lost_with_its_worker_times_out_on_its_heartbeat() -> None:
    """A deploy kills a pass mid-run: its heartbeat timeout frees the run, where the
    start-to-close timeout would hold every later ask for 30 minutes."""
    passes = Passes([])
    async with _running(passes) as client:
        await _result(await _ask(client))
    assert passes.heartbeat_timeouts == [timedelta(seconds=120)]


async def test_a_refusal_in_the_real_pass_fails_it_without_a_retry() -> None:
    """The service's refusal reaches Temporal as a non-retryable error, so the
    workflow's wait answers it and the three tries are not spent on a refusal."""
    service = SimpleNamespace(
        run_gateway_cleanup=AsyncMock(side_effect=GatewayCleanupRefused(2))
    )
    activities = GatewayCleanupActivities(cast(JobService, service))

    with pytest.raises(ApplicationError) as failed:
        await ActivityEnvironment().run(activities.clean)

    assert failed.value.non_retryable
    assert "2 gateway cleanup steps refused" in str(failed.value)


def test_only_the_control_worker_runs_the_cleanup_workflow(monkeypatch) -> None:
    """An ask starts the workflow on the control queue, so that worker registers it
    and a job worker, which has no cleanup activity, does not."""
    built: dict[str, dict] = {}
    monkeypatch.setattr(
        worker_main,
        "Worker",
        lambda client, **kw: built.setdefault(kw["task_queue"], kw),
    )
    activities = JobActivities(object(), object(), TemporalSettings(), host_queue="q")  # type: ignore[arg-type]

    for scope in ("control", "host"):
        worker_main._worker(object(), scope, scope, activities, WorkerSettings())  # type: ignore[arg-type]

    assert GatewayCleanupWorkflow in built["control"]["workflows"]
    assert GatewayCleanupWorkflow not in built["host"]["workflows"]
