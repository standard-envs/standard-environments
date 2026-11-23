"""The gateway cleanup workflow: one run per deployment however many commits ask, one
more pass per ask in a pass, a refused pass rerun after a wait, a short history."""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import NAMESPACE_URL, uuid5

import pytest
from temporalio import activity, workflow
from temporalio.client import (
    Client,
    WorkflowContinuedAsNewError,
    WorkflowFailureError,
    WorkflowHandle,
)
from temporalio.exceptions import ApplicationError, CancelledError
from temporalio.testing import ActivityEnvironment, WorkflowEnvironment
from temporalio.worker import Replayer, UnsandboxedWorkflowRunner, Worker
from temporalio.worker.workflow_sandbox import SandboxedWorkflowRunner

from ge_api.services.temporal_control import TemporalDatasetWorkflowClient
from ge_core.config import TemporalSettings
from ge_worker import main as worker_main
from ge_worker.activities import JobActivities
from ge_worker.gateway_cleanup import GatewayCleanupActivities
from ge_worker.service import GatewayCleanupRefused, JobService
from ge_worker.settings import WorkerSettings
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
    async def run(self, request: dict[str, Any] | None = None) -> dict[str, Any] | None:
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
        if request is not None:
            return {"refused": [], "retained": [], "completed": 0}
        return None

    def waits(self) -> list[float]:
        """Seconds between one pass's start and the next, on the workflow's clock."""
        return [
            round(b - a) for a, b in zip(self.started, self.started[1:], strict=False)
        ]


def _version(
    kind: str,
    name: str,
    *,
    token_id: str | None = None,
) -> dict[str, str | None]:
    """Build a cleanup version in the same shape as the activity payload."""
    return {
        "kind": kind,
        "row_id": name if kind == "login" else str(uuid5(NAMESPACE_URL, name)),
        "gateway_id": None if kind == "context" else "gateway-1",
        "token_fingerprint": (
            hashlib.sha256(token_id.encode()).hexdigest() if token_id else None
        ),
        "generation_at": (
            "2026-11-23T12:00:00+00:00" if kind in ("login", "route") else None
        ),
    }


class VersionedCleanupPass:
    """Temporal activity seam exposing provider attempts for individual versions."""

    def __init__(self, initial_refusals: list[dict[str, Any]]) -> None:
        """Record individual target attempts from the workflow timeout seam."""
        self.refused: list[dict[str, Any]] = []
        self.pending_refusals = list(initial_refusals)
        self.pending_successes: list[dict[str, Any]] = []
        self.provider_attempts: list[tuple[dict[str, Any], float, str | None]] = []
        self.successful_new: list[dict[str, Any]] = []
        self.requests: list[dict[str, Any] | None] = []
        self.run_ids: list[str | None] = []
        self.calls = 0
        self.completed = 0
        self.changed = asyncio.Event()

    def queue_refusal(self, version: dict[str, Any]) -> None:
        """Make a second refused target visible to the next pass."""
        self.pending_refusals.append(version)

    def queue_success(self, version: dict[str, Any]) -> None:
        """Make one successful target visible to the next scan."""
        self.pending_successes.append(version)

    @activity.defn(name="gateway_cleanup_pass")
    async def run(self, request: dict[str, Any] | None = None) -> dict[str, Any]:
        """Refuse held or newly found versions, and clear newly cleanable work."""
        self.calls += 1
        self.requests.append(request)
        now = activity.info().started_time.timestamp()
        run_id = activity.info().workflow_run_id
        self.run_ids.append(run_id)
        try:
            if request is None:
                # The old no-argument contract tries every visible refusal each pass.
                due = list(self.refused)
                include_new = True
            else:
                include_new = request["include_new"]
                due = [version for version in self.refused if version in request["due"]]

            completed = 0
            if include_new:
                due.extend(self.pending_refusals)
                self.refused.extend(self.pending_refusals)
                self.pending_refusals.clear()
                completed = len(self.pending_successes)
                self.successful_new.extend(self.pending_successes)
                self.pending_successes.clear()
            self.provider_attempts.extend((version, now, run_id) for version in due)
            if request is None:
                raise ApplicationError(
                    "gateway cleanup versions remain refused",
                    type="GatewayCleanupRefused",
                    non_retryable=True,
                )

            retained = [version for version in request["held"] if version not in due]
            return {
                "refused": due,
                "retained": retained,
                "completed": completed,
            }
        finally:
            self.completed += 1
            self.changed.set()


async def _versioned_passes_reach(passes: VersionedCleanupPass, count: int) -> None:
    """Wait for an activity to return, then let Temporal apply its result."""
    async with asyncio.timeout(10):
        while passes.completed < count:
            passes.changed.clear()
            await passes.changed.wait()
    await asyncio.sleep(0.02)


def _attempts_for(
    passes: VersionedCleanupPass, version: dict[str, Any]
) -> list[tuple[dict[str, Any], float, str | None]]:
    """Read the recorded provider attempts for this exact version."""
    return [attempt for attempt in passes.provider_attempts if attempt[0] == version]


async def _ten_serial_asks(
    client: Client,
    passes: VersionedCleanupPass,
    work: list[dict[str, Any]],
    *,
    expected_refusal_attempts: int,
    refused: list[dict[str, Any]],
) -> None:
    """Ask for ten newly cleanable items while every held refusal is not due."""
    for version in work:
        calls_after_ask = passes.calls + 1
        passes.queue_success(version)
        await _ask(client)
        await _versioned_passes_reach(passes, calls_after_ask)
        assert [len(_attempts_for(passes, item)) for item in refused] == [
            expected_refusal_attempts
        ] * len(refused)
    assert len(passes.successful_new) >= len(work)


async def test_sequential_asks_do_not_retry_a_refused_gateway_generation_early() -> (
    None
):
    """Ten asks clean new work while four refused generations keep 30/60/120 s waits."""
    old = [
        _version("job", "job-1", token_id="job-key-v1"),
        _version("route", "route-1", token_id="route-key-v1"),
        _version("login", "alias-1"),
        _version("context", "context-1"),
    ]
    work = [
        _version("job", "job-1", token_id="job-key-v2"),
        *[_version("context", f"context-{i}") for i in range(2, 11)],
    ]
    passes = VersionedCleanupPass(old)

    async with (
        await WorkflowEnvironment.start_time_skipping() as env,
        Worker(
            env.client,
            task_queue=SETTINGS.control_task_queue,
            workflows=[GatewayCleanupWorkflow],
            activities=[passes.run],
        ),
    ):
        run = await _ask(env.client)
        await _versioned_passes_reach(passes, 1)
        assert [len(_attempts_for(passes, item)) for item in old] == [1] * 4
        first_attempt_at = passes.provider_attempts[0][1]

        await _ten_serial_asks(
            env.client,
            passes,
            work,
            expected_refusal_attempts=1,
            refused=old,
        )

        for expected_count, seconds in enumerate((30, 60, 120), start=2):
            calls_before = passes.calls
            await env.sleep(timedelta(seconds=seconds))
            await _versioned_passes_reach(passes, calls_before + 1)
            assert passes.requests[-1]["include_new"] is False
            for version in old:
                times = [item[1] for item in _attempts_for(passes, version)]
                assert len(times) == expected_count
                expected_offsets = (0, 30, 90, 210)[:expected_count]
                assert [round(at - first_attempt_at) for at in times] == list(
                    expected_offsets
                )
        await run.terminate()

    assert passes.successful_new == work


async def test_a_new_refusal_gets_its_own_first_wait(monkeypatch) -> None:
    """A later refusal keeps its first deadline through rollover and restart."""
    first = _version("job", "job-first", token_id="first-key")
    second = _version("route", "route-second", token_id="second-key")
    third = _version("context", "context-after-restart")
    passes = VersionedCleanupPass([first])

    def suggest_mid_wait(info: workflow.Info) -> bool:
        """Suggest rollover after the second refusal enters the first run's history."""
        return info.continued_run_id is None and info.get_current_history_length() >= 20

    monkeypatch.setattr(workflow.Info, "is_continue_as_new_suggested", suggest_mid_wait)

    async with await WorkflowEnvironment.start_time_skipping() as env:
        async with Worker(
            env.client,
            task_queue=SETTINGS.control_task_queue,
            workflows=[GatewayCleanupWorkflow],
            activities=[passes.run],
            max_cached_workflows=0,
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            run = await _ask(env.client)
            await _versioned_passes_reach(passes, 1)
            first_attempt_at = _attempts_for(passes, first)[0][1]
            await env.sleep(timedelta(seconds=10))
            passes.queue_refusal(second)
            calls_before = passes.calls
            await _ask(env.client)
            await _versioned_passes_reach(passes, calls_before + 1)
            assert len(_attempts_for(passes, first)) == 1
            assert len(_attempts_for(passes, second)) == 1
            second_attempt_at = _attempts_for(passes, second)[0][1]
            assert round(second_attempt_at - first_attempt_at) == 10

            old = env.client.get_workflow_handle(run.id, run_id=passes.run_ids[0])
            with (
                env.auto_time_skipping_disabled(),
                pytest.raises(WorkflowContinuedAsNewError),
            ):
                await asyncio.wait_for(old.result(follow_runs=False), 10)

        # The replacement worker resumes the continued execution with both deadlines.
        await env.sleep(timedelta(seconds=5))
        async with Worker(
            env.client,
            task_queue=SETTINGS.control_task_queue,
            workflows=[GatewayCleanupWorkflow],
            activities=[passes.run],
            max_cached_workflows=0,
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            passes.queue_success(third)
            calls_before = passes.calls
            await _ask(env.client)
            await _versioned_passes_reach(passes, calls_before + 1)
            assert len(_attempts_for(passes, first)) == 1
            assert len(_attempts_for(passes, second)) == 1

            calls_before = passes.calls
            await env.sleep(timedelta(seconds=15))
            await _versioned_passes_reach(passes, calls_before + 1)
            assert len(_attempts_for(passes, first)) == 2
            assert len(_attempts_for(passes, second)) == 1
            assert round(_attempts_for(passes, first)[1][1] - first_attempt_at) == 30

            calls_before = passes.calls
            await env.sleep(timedelta(seconds=10))
            await _versioned_passes_reach(passes, calls_before + 1)
            assert len(_attempts_for(passes, second)) == 2
            assert round(_attempts_for(passes, second)[1][1] - second_attempt_at) == 30
            assert len(set(passes.run_ids)) == 2
            await env.client.get_workflow_handle(run.id).terminate()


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


@pytest.mark.parametrize("legacy", [False, True], ids=["versioned", "legacy-replay"])
async def test_the_refused_passes_in_a_row_survive_a_continue_as_new(
    monkeypatch, legacy: bool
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
    with monkeypatch.context() as history_code:
        if legacy:
            history_code.setattr(workflow, "patched", lambda _: False)
        async with _running(passes, unsandboxed=True) as client:
            run = await _ask(client)
            await _result(run)
            if legacy:
                histories = [
                    await client.get_workflow_handle(
                        run.id, run_id=run_id
                    ).fetch_history()
                    for run_id in dict.fromkeys(passes.runs)
                ]
    assert passes.waits() == [30, 60, 120]
    assert len(set(passes.runs)) == 2
    if legacy:
        replayer = Replayer(
            workflows=[GatewayCleanupWorkflow],
            workflow_runner=UnsandboxedWorkflowRunner(),
        )
        for history in histories:
            await replayer.replay_workflow(history)


async def test_asks_arriving_during_passes_end_the_run_on_the_servers_suggestion() -> (
    None
):
    """Repeated asks during cleanup passes hand over when Temporal suggests it."""
    import test_analyze_rebuild as rebuild_tests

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
