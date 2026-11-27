"""The score drain workflow: one run per deployment however many commits ask, one more
pass per change or ask in a pass, a failed pass rerun after a wait, a short history."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest
import test_analyze_rebuild as rebuild_tests
from temporalio import activity, workflow
from temporalio.client import (
    Client,
    WorkflowFailureError,
    WorkflowHandle,
    WorkflowHistory,
)
from temporalio.exceptions import ApplicationError, CancelledError
from temporalio.testing import ActivityEnvironment, WorkflowEnvironment
from temporalio.worker import (
    Interceptor,
    Replayer,
    UnsandboxedWorkflowRunner,
    Worker,
    WorkflowInboundInterceptor,
)
from workflow_timeline import timeline

from ge_api.services.temporal_control import TemporalDatasetWorkflowClient
from ge_core.config import TemporalSettings
from ge_worker import main as worker_main
from ge_worker import score_drain
from ge_worker.settings import WorkerSettings
from ge_worker.workflows import score_drain as drain_workflow
from ge_worker.workflows.retry import THREE_ATTEMPTS
from ge_worker.workflows.score_drain import ScoreDrainWorkflow

SETTINGS = TemporalSettings(score_task_queue="score-drain-test")
DATA = Path(__file__).parent / "data"
#: A scripted answer: the pass raises a non-retryable error, as one out of tries does.
FAILED = None


class Passes:
    """A stand-in `score_drain_pass` that answers from a script."""

    def __init__(self, answers: list[bool | None], failures: int = 0) -> None:
        """Break *failures* attempts, then answer from *answers*, then False."""
        self.answers = list(answers)
        self.failures = failures
        self.calls = 0
        self.runs: list[str | None] = []
        self.heartbeat_timeouts: list[timedelta | None] = []
        #: Commits landing after a pass's last read, one per pass, as the gap has them.
        self.commits: list[Callable[[], Awaitable[object]]] = []
        self.gate = asyncio.Event()
        self.gate.set()
        self.arrived = asyncio.Event()

    @activity.defn(name="score_drain_pass")
    async def run(self) -> bool:
        """Record the pass, wait for the gate, and answer the next scripted value."""
        self.calls += 1
        self.runs.append(activity.info().workflow_run_id)
        self.heartbeat_timeouts.append(activity.info().heartbeat_timeout)
        self.arrived.set()
        await self.gate.wait()
        if self.failures:
            self.failures -= 1
            raise RuntimeError("the database is restarting")
        answer = self.answers.pop(0) if self.answers else False
        if self.commits:
            await self.commits.pop(0)()
        if answer is FAILED:
            raise ApplicationError("the pass ran out of tries", non_retryable=True)
        return answer


@asynccontextmanager
async def _running(passes: Passes, **options: Any) -> AsyncIterator[Client]:
    """A time-skipping Temporal client with a worker serving the scripted pass."""
    async with await WorkflowEnvironment.start_time_skipping() as env:
        worker = Worker(
            env.client,
            task_queue=SETTINGS.score_task_queue,
            workflows=[ScoreDrainWorkflow],
            activities=[passes.run],
            **options,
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
    """Ask for the drain exactly as a commit's starter does, and return the drain's
    handle."""
    starts = _Starts(client)
    starter = TemporalDatasetWorkflowClient(SETTINGS, client=cast(Client, starts))
    await starter.start_score_drain()
    assert starts.handle is not None
    return starts.handle


async def _result(drain: WorkflowHandle[Any, Any]) -> None:
    """Wait for the drain to finish, across any continue-as-new."""
    await drain.result(follow_runs=True)


async def test_every_commit_asking_while_a_pass_runs_joins_one_drain() -> None:
    """Twenty asks during an open pass cost one run and one more pass, not twenty: the
    pass may have read the queue before their commits."""
    passes = Passes([False])
    passes.gate.clear()
    async with _running(passes) as client:
        drains = [await _ask(client) for _ in range(20)]
        passes.gate.set()
        await _result(drains[-1])
    assert passes.calls == 2


async def test_a_commit_after_a_passs_last_read_runs_one_more_pass() -> None:
    """The gap: a pass reads that nothing waits, then a commit queues a score and starts
    the drain before the run closes; that start's ask runs one more pass."""
    passes = Passes([False, False])
    async with _running(passes) as client:
        passes.commits.append(lambda: _ask(client))
        drain = await _ask(client)
        await _result(drain)
    assert passes.calls == 2


def _holding_completion(
    held: threading.Event, release: threading.Event
) -> type[Interceptor]:
    """A worker interceptor that holds the run's first live completion until *release*,
    setting *held* once it does; the workflow thread blocks, so no deadlock check."""

    class Hold(WorkflowInboundInterceptor):
        """Hold the run's return before its completion goes to the server."""

        async def execute_workflow(self, input: Any) -> Any:
            """Run the workflow; on its first live return, hold until released."""
            result = await super().execute_workflow(input)
            if not workflow.unsafe.is_replaying() and not held.is_set():
                held.set()
                release.wait(10)
            return result

    class Holding(Interceptor):
        """Install `Hold` on every workflow."""

        def workflow_interceptor_class(self, input: Any) -> type[Hold]:
            """The inbound interceptor for each run."""
            return Hold

    return Holding


async def test_an_ask_while_the_run_completes_reopens_it() -> None:
    """A start landing while the run's completion is in flight: the server refuses the
    completion, the run replays with the ask and runs one more pass."""
    held, release = threading.Event(), threading.Event()
    passes = Passes([False, False])
    async with _running(
        passes,
        interceptors=[_holding_completion(held, release)()],
        workflow_runner=UnsandboxedWorkflowRunner(),
        debug_mode=True,
    ) as client:
        target = client.service_client.config.target_host

        def commit() -> None:
            """Ask through a client of its own, since the held run blocks this loop."""

            async def ask() -> None:
                """Start the drain exactly as a commit's starter does."""
                await _ask(await Client.connect(target))

            held.wait(10)
            asyncio.run(ask())
            release.set()

        committing = threading.Thread(target=commit)
        committing.start()
        drain = await _ask(client)
        await _result(drain)
        committing.join(10)
    assert passes.calls == 2


async def test_a_pass_out_of_tries_waits_and_runs_again() -> None:
    """A pass failing its three tries does not fail the drain: it waits 30 s and passes
    again, and that clean pass ends the run."""
    passes = Passes([], failures=THREE_ATTEMPTS.maximum_attempts)
    async with _running(passes) as client:
        drain = await _ask(client)
        await _result(drain)
        steps = await timeline(client, drain.id)
    assert passes.calls == THREE_ATTEMPTS.maximum_attempts + 1
    assert steps == ["pass", "30", "fired", "pass"]


async def test_the_wait_doubles_per_failed_pass_and_resets_after_a_clean_one() -> None:
    """30 s, then 60 s; a clean pass that found a change passes again at once; the
    failure after it waits 30 s again, not 120 s."""
    passes = Passes([FAILED, FAILED, True, FAILED, False])
    async with _running(passes) as client:
        drain = await _ask(client)
        await _result(drain)
        steps = await timeline(client, drain.id)
    assert steps == [
        *["pass", "30", "fired", "pass", "60", "fired"],
        *["pass", "pass", "30", "fired", "pass"],
    ]


async def test_cancelling_the_drain_during_a_pass_ends_it() -> None:
    """A cancel during a pass reaches the run as a cancelled activity: the drain ends
    cancelled instead of counting it as a failed pass and waiting."""
    passes = Passes([])
    passes.gate.clear()
    async with _running(passes) as client:
        drain = await _ask(client)
        await _passes_reach(passes, 1)
        await drain.cancel()
        with pytest.raises(WorkflowFailureError) as ended:
            await asyncio.wait_for(drain.result(), 10)
    assert isinstance(ended.value.cause, CancelledError)
    assert passes.calls == 1


async def test_an_ask_ends_the_wait_after_a_failed_pass_at_once() -> None:
    """No time skips here, so only the ask can start the second pass inside 10 s, and
    the same run takes it: a failed run would leave the ask to start a new one."""
    passes = Passes([FAILED, False])
    async with _running(passes) as client:
        await _ask(client)
        await _passes_reach(passes, 1)
        await asyncio.sleep(0.2)
        assert passes.calls == 1
        drain = await _ask(client)
        await _passes_reach(passes, 2)
        await _result(drain)
    assert passes.calls == 2
    assert len(set(passes.runs)) == 1


async def test_the_failed_passes_in_a_row_survive_a_continue_as_new(
    monkeypatch,
) -> None:
    """A run that hands over mid-failure keeps its count, so the next wait doubles on
    from where the last run stopped."""
    monkeypatch.setattr(
        workflow.Info,
        "is_continue_as_new_suggested",
        lambda info: (
            info.continued_run_id is None and info.get_current_history_length() >= 20
        ),
    )
    passes = Passes([FAILED, FAILED, FAILED, False])
    async with _running(passes, workflow_runner=UnsandboxedWorkflowRunner()) as client:
        drain = await _ask(client)
        await _result(drain)
        steps = await timeline(client, drain.id)
    # Review finding (the continued position depends on the history length) shown
    # invalid: the hand-over is pinned before the doubled wait on purpose, since a later
    # one leaves this list unchanged for a run that drops the carried count.
    assert steps == [
        *["pass", "30", "fired", "pass", "60", "fired"],
        "continued",
        *["pass", "120", "fired", "pass"],
    ]
    assert len(set(passes.runs)) == 2


@pytest.mark.parametrize(
    "recorded",
    [
        # An ask during a clean pass, which main's code took no notice of.
        "score_drain_ask_before_change_history.json",
        # A pass out of tries, which failed main's run.
        "score_drain_failed_pass_history.json",
    ],
)
async def test_a_run_recorded_before_the_asks_replays(recorded: str) -> None:
    """Histories recorded on `main` at 3d5ea8f7e replay the path they took."""
    history = WorkflowHistory.from_json("score-drain", (DATA / recorded).read_text())
    await Replayer(workflows=[ScoreDrainWorkflow]).replay_workflow(history)


async def test_a_run_past_the_suggestion_before_the_change_still_replays() -> None:
    """A run open past the server's suggestion (30 events, recorded before suggested
    hand-over) replays the passes it took and does not hand over."""
    recorded = DATA / "score_drain_past_suggestion_history.json"
    history = WorkflowHistory.from_json("score-drain", recorded.read_text())
    await Replayer(workflows=[ScoreDrainWorkflow]).replay_workflow(history)


@workflow.defn(name="ScoreDrainWorkflow", sandboxed=False)
class ScoreDrainBeforeAsks:
    """`ScoreDrainWorkflow` as `main` ran it at 3d5ea8f7e, for a run open at deploy."""

    @workflow.run
    async def run(self, request: drain_workflow.ScoreDrainInput) -> None:
        """Project queued changes until a pass leaves none waiting."""
        for _ in range(100):
            again = await workflow.execute_activity(
                "score_drain_pass",
                start_to_close_timeout=timedelta(minutes=30),
                heartbeat_timeout=timedelta(seconds=request.heartbeat_seconds),
                retry_policy=THREE_ATTEMPTS,
                result_type=bool,
            )
            if not again:
                return
        workflow.continue_as_new(request)


@pytest.mark.parametrize(
    ("answer", "ask"),
    [(False, True), (FAILED, False)],
    ids=["an ask in its pass", "its pass out of tries"],
)
async def test_a_run_begun_before_the_change_adopts_it_at_its_next_live_pass(
    answer: bool | None, ask: bool
) -> None:
    """A run open at the deploy read the patch as absent at its start; an ask during its
    live pass runs one more, and its failed live pass waits and runs again."""
    # No cache, so no sticky queue holds a task for the worker that stopped.
    passes = Passes([answer, False])
    passes.gate.clear()
    async with (
        await WorkflowEnvironment.start_time_skipping() as env,
        Worker(
            env.client,
            task_queue=SETTINGS.score_task_queue,
            activities=[passes.run],
        ),
    ):
        async with Worker(
            env.client,
            task_queue=SETTINGS.score_task_queue,
            workflows=[ScoreDrainBeforeAsks],
            max_cached_workflows=0,
        ):
            drain = await _ask(env.client)
            await _passes_reach(passes, 1)
        async with Worker(
            env.client,
            task_queue=SETTINGS.score_task_queue,
            workflows=[ScoreDrainWorkflow],
            max_cached_workflows=0,
        ):
            if ask:
                await _ask(env.client)
            passes.gate.set()
            await _result(drain)
    assert passes.calls == 2


async def test_a_change_arriving_during_a_pass_runs_one_more() -> None:
    """A pass that reports a waiting change is followed by exactly one more."""
    passes = Passes([True, False])
    async with _running(passes) as client:
        drain = await _ask(client)
        await _result(drain)
    assert passes.calls == 2


async def test_a_long_drain_continues_as_new() -> None:
    """A drain whose passes keep finding queued rows continues as new when Temporal
    suggests it, without a fixed pass cap."""
    passes = Passes([True] * 9)
    async with (
        rebuild_tests._suggesting_server(rebuild_tests.SUGGEST_AT) as env,
        Worker(
            env.client,
            task_queue=SETTINGS.score_task_queue,
            workflows=[ScoreDrainWorkflow],
            activities=[passes.run],
        ),
    ):
        drain = await _ask(env.client)
        await _result(drain)
    assert passes.calls == 10
    assert len(set(passes.runs)) >= 2


async def test_asks_arriving_during_passes_end_the_run_before_the_pass_budget() -> None:
    """Every start's ask fills the run's history without spending a pass, so the
    server's suggestion has to end the run, and the next run's first pass answers it."""
    passes = Passes([])
    passes.gate.clear()
    async with (
        rebuild_tests._suggesting_server(rebuild_tests.SUGGEST_AT) as env,
        Worker(
            env.client,
            task_queue=SETTINGS.score_task_queue,
            workflows=[ScoreDrainWorkflow],
            activities=[passes.run],
        ),
    ):
        drain = await _ask(env.client)
        for opened in range(1, 7):
            await _passes_reach(passes, opened)
            for _ in range(15):
                await _ask(env.client)
            passes.gate.set()
            passes.gate.clear()
        await _passes_reach(passes, 7)
        runs = list(dict.fromkeys(passes.runs))
        histories = [
            await env.client.get_workflow_handle(drain.id, run_id=run).fetch_history()
            for run in runs
        ]
        await env.client.get_workflow_handle(drain.id).terminate()
        passes.gate.set()
    # As in the rebuild's test: a run ends at its first pass after 40 events, and 15
    # asks add at most 60.
    assert len(runs) > 1
    lengths = [len(history.events) for history in histories]
    assert max(lengths) < 3 * rebuild_tests.SUGGEST_AT, lengths
    await Replayer(workflows=[ScoreDrainWorkflow]).replay_workflow(histories[0])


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
            drain = await _ask(env.client)
            await _result(drain)
    drained.assert_awaited_once()


async def test_a_pass_lost_with_its_worker_times_out_on_its_heartbeat() -> None:
    """A deploy kills a pass mid-run: its heartbeat timeout frees the drain, where the
    start-to-close timeout would hold every later ask for 30 minutes."""
    passes = Passes([])
    async with _running(passes) as client:
        drain = await _ask(client)
        await _result(drain)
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
    """A start pass run before the score worker's start-up projection would miss the
    marks it writes, so the pass waits for it."""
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


async def test_the_score_workers_marking_commits_ask_for_a_registry_pass(
    monkeypatch,
) -> None:
    """The drain and its start-up projection mark datasets, and with no reconcile row
    their commits' asks are the only thing that registers those rounds."""
    from ge_api.services import analyze_rebuild, round_registry_ask, score_projection

    stops: list[Callable[[], None]] = []
    loop = asyncio.get_running_loop()
    monkeypatch.setattr(
        loop, "add_signal_handler", lambda _sig, stop: stops.append(stop)
    )
    client = AsyncMock()
    # The ask reaching Temporal stops the worker, so the run ends on the ask itself.
    client.start_workflow.side_effect = lambda *_args, **_kwargs: stops[0]()

    async def project(_sessions) -> None:
        """Commit marks as the start-up projection does; their ask stops the worker."""
        round_registry_ask.start_round_registry()

    @asynccontextmanager
    async def worker(*_args) -> AsyncIterator[None]:
        """No Temporal worker polls here."""
        yield

    async def nothing(*_args) -> None:
        """No schema to check and no engine to dispose."""

    async def no_owed(_sessions) -> int:
        """No rebuild start a dead process lost."""
        return 0

    monkeypatch.setattr(score_projection, "project_queued", project)
    monkeypatch.setattr(analyze_rebuild, "ask_owed_rebuilds", no_owed)
    monkeypatch.setattr(worker_main, "get_sessionmaker", lambda _database: object())
    monkeypatch.setattr(worker_main, "database_settings", lambda *_args: None)
    monkeypatch.setattr(worker_main, "get_api_settings", lambda: None)
    monkeypatch.setattr(worker_main, "assert_database_schema_current", nothing)
    monkeypatch.setattr(worker_main, "connect_temporal", AsyncMock(return_value=client))
    monkeypatch.setattr(worker_main, "_score_worker", worker)
    monkeypatch.setattr(worker_main, "dispose_engine", nothing)

    await asyncio.wait_for(
        worker_main.serve_scores(WorkerSettings(), SETTINGS, "scores"), 5
    )

    asked = [call.args[0] for call in client.start_workflow.await_args_list]
    assert asked == ["RoundRegistryWorkflow"]
