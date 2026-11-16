"""The score drain workflow: one run per deployment however many commits ask, one more
pass when a change arrives during a pass, and a history that stays short."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

from temporalio import activity
from temporalio.client import Client
from temporalio.testing import ActivityEnvironment, WorkflowEnvironment
from temporalio.worker import Worker

from ge_api.services.temporal_control import TemporalDatasetWorkflowClient
from ge_core.config import TemporalSettings
from ge_worker import main as worker_main
from ge_worker import score_drain
from ge_worker import service as worker_service
from ge_worker.service import JobService
from ge_worker.settings import WorkerSettings
from ge_worker.workflows.score_drain import (
    PASSES_PER_EXECUTION,
    ScoreDrainWorkflow,
)

SETTINGS = TemporalSettings(score_task_queue="score-drain-test")


class Passes:
    """A stand-in `score_drain_pass` that answers from a script."""

    def __init__(self, answers: list[bool]) -> None:
        """Answer each pass from *answers*, then False."""
        self.answers = list(answers)
        self.calls = 0
        self.heartbeat_timeouts: list[timedelta | None] = []
        self.gate = asyncio.Event()
        self.gate.set()

    @activity.defn(name="score_drain_pass")
    async def run(self) -> bool:
        """Record the pass, wait for the gate, and answer the next scripted value."""
        self.calls += 1
        self.heartbeat_timeouts.append(activity.info().heartbeat_timeout)
        await self.gate.wait()
        return self.answers.pop(0) if self.answers else False


@asynccontextmanager
async def _running(passes: Passes) -> AsyncIterator[Client]:
    """A time-skipping Temporal client with a worker serving the scripted pass."""
    async with await WorkflowEnvironment.start_time_skipping() as env:
        worker = Worker(
            env.client,
            task_queue=SETTINGS.score_task_queue,
            workflows=[ScoreDrainWorkflow],
            activities=[passes.run],
        )
        async with worker:
            yield env.client


async def _ask(client: Client) -> None:
    """Ask for the drain exactly as a commit's starter does."""
    await TemporalDatasetWorkflowClient(SETTINGS, client=client).start_score_drain()


async def _result(client: Client) -> None:
    """Wait for the drain to finish, across any continue-as-new."""
    handle = client.get_workflow_handle(SETTINGS.score_drain_workflow_id)
    await handle.result(follow_runs=True)


async def test_every_commit_asking_while_a_pass_runs_joins_one_drain() -> None:
    """Twenty asks during an open pass cost one run and one pass."""
    passes = Passes([False])
    passes.gate.clear()
    async with _running(passes) as client:
        for _ in range(20):
            await _ask(client)
        passes.gate.set()
        await _result(client)
    assert passes.calls == 1


async def test_a_change_arriving_during_a_pass_runs_one_more() -> None:
    """A pass that reports a waiting change is followed by exactly one more."""
    passes = Passes([True, False])
    async with _running(passes) as client:
        await _ask(client)
        await _result(client)
    assert passes.calls == 2


async def test_a_long_drain_continues_as_new() -> None:
    """After the pass budget the run continues as new instead of growing its history."""
    passes = Passes([True] * (PASSES_PER_EXECUTION + 1))
    async with _running(passes) as client:
        await _ask(client)
        await _result(client)
    assert passes.calls == PASSES_PER_EXECUTION + 2


async def test_the_score_worker_runs_a_drain_from_a_commits_ask(monkeypatch) -> None:
    """The real Worker, sandbox and activity serve what a commit's starter sends."""
    drained = AsyncMock(return_value=1)
    monkeypatch.setattr(score_drain, "drain_queued", drained)
    monkeypatch.setattr(score_drain, "queue_waits", AsyncMock(return_value=False))
    async with await WorkflowEnvironment.start_time_skipping() as env:
        worker = worker_main._score_worker(
            env.client, SETTINGS.score_task_queue, WorkerSettings(), object()
        )
        async with worker:
            await _ask(env.client)
            await _result(env.client)
    drained.assert_awaited_once()


async def test_a_pass_lost_with_its_worker_times_out_on_its_heartbeat() -> None:
    """A deploy kills a pass mid-run: its heartbeat timeout frees the drain, where the
    start-to-close timeout would hold every later ask for 30 minutes."""
    passes = Passes([])
    async with _running(passes) as client:
        await _ask(client)
        await _result(client)
    assert passes.heartbeat_timeouts == [timedelta(seconds=120)]


async def test_a_pass_drains_and_reports_what_arrived_meanwhile(monkeypatch) -> None:
    """The real activity projects the queue, then says whether a change still waits."""
    drained = AsyncMock(return_value=2)
    monkeypatch.setattr(score_drain, "drain_queued", drained)
    monkeypatch.setattr(score_drain, "queue_waits", AsyncMock(return_value=True))
    sessions = object()

    again = await ActivityEnvironment().run(
        score_drain.ScoreDrainActivities(sessions).drain
    )

    assert again is True
    drained.assert_awaited_once_with(sessions)


async def test_the_batched_sweep_asks_only_while_a_change_waits(monkeypatch) -> None:
    """One timer over the queue picks up a start lost after a commit."""
    ask = AsyncMock()
    waits = AsyncMock(return_value=False)
    monkeypatch.setattr(worker_service, "ask_score_drain", ask)
    monkeypatch.setattr(worker_service, "queue_waits", waits)
    service = SimpleNamespace(_sessionmaker=object())

    assert await JobService.ask_for_score_drain(service) == 0  # type: ignore[arg-type]
    ask.assert_not_awaited()

    waits.return_value = True
    assert await JobService.ask_for_score_drain(service) == 1  # type: ignore[arg-type]
    ask.assert_awaited_once()


async def test_a_process_serving_only_scores_builds_no_job_machinery(
    monkeypatch,
) -> None:
    """The score worker goes straight to its own loop, past the lease and runners."""
    served = AsyncMock()
    monkeypatch.setattr(worker_main, "serve_scores", served)
    monkeypatch.setattr(
        worker_main,
        "get_settings",
        lambda: SimpleNamespace(job_temporal=SETTINGS, runner_work_dir="unused"),
    )
    settings = WorkerSettings(serves=["scores"])

    await worker_main.serve(settings)

    served.assert_awaited_once_with(settings, SETTINGS, SETTINGS.score_task_queue)


async def test_the_score_worker_runs_its_start_pass_after_its_projection(
    monkeypatch,
) -> None:
    """GitHub review, PR 2109: a start pass run before the score worker's start-up
    projection would miss the marks it writes, so the pass waits for it."""
    from ge_api.services import analyze_rebuild, score_projection

    sessions, seen, stops = object(), [], []
    loop = asyncio.get_running_loop()
    monkeypatch.setattr(
        loop, "add_signal_handler", lambda _sig, stop: stops.append(stop)
    )

    async def project(sessions_arg) -> None:
        """Project the queued changes a few loop turns after starting."""
        for _ in range(3):
            await asyncio.sleep(0)
        seen.append(("projected", sessions_arg))

    async def owed(sessions_arg) -> int:
        """Record the start pass, then stop the worker as SIGTERM would."""
        seen.append(("start pass", sessions_arg))
        stops[0]()
        return 0

    @asynccontextmanager
    async def worker(*_args) -> AsyncIterator[None]:
        """No Temporal worker polls here."""
        yield

    async def nothing(*_args) -> None:
        """No schema to check and no engine to dispose."""

    monkeypatch.setattr(score_projection, "project_queued", project)
    monkeypatch.setattr(analyze_rebuild, "ask_owed_rebuilds", owed)
    monkeypatch.setattr(worker_main, "get_sessionmaker", lambda _database: sessions)
    monkeypatch.setattr(worker_main, "database_settings", lambda *_args: None)
    monkeypatch.setattr(worker_main, "get_api_settings", lambda: None)
    monkeypatch.setattr(worker_main, "assert_database_schema_current", nothing)
    monkeypatch.setattr(worker_main, "connect_temporal", AsyncMock())
    monkeypatch.setattr(worker_main, "_score_worker", worker)
    monkeypatch.setattr(worker_main, "dispose_engine", nothing)

    served = worker_main.serve_scores(WorkerSettings(), SETTINGS, "scores")
    await asyncio.wait_for(served, 5)

    assert seen == [("projected", sessions), ("start pass", sessions)]
