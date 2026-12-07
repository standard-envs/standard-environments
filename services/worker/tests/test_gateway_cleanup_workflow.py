"""The gateway cleanup workflow: one run per deployment however many commits ask, one
more pass per ask in a pass, a refused pass rerun after a wait, a short history."""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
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
    WorkflowHistory,
)
from temporalio.exceptions import ApplicationError, CancelledError
from temporalio.testing import ActivityEnvironment, WorkflowEnvironment
from temporalio.worker import Replayer, UnsandboxedWorkflowRunner, Worker
from temporalio.worker.workflow_sandbox import SandboxedWorkflowRunner
from workflow_timeline import timeline

from ge_api.services.temporal_control import TemporalDatasetWorkflowClient
from ge_core.config import TemporalSettings
from ge_core.ports.gateway_cleanup import (
    CleanupKind,
    CleanupRequest,
    CleanupResult,
    CleanupVersion,
)
from ge_worker import main as worker_main
from ge_worker.activities import JobActivities
from ge_worker.gateway_cleanup import GatewayCleanupActivities
from ge_worker.service import GatewayCleanupRefused, JobService
from ge_worker.settings import WorkerSettings
from ge_worker.workflows.gateway_cleanup import GatewayCleanupWorkflow
from ge_worker.workflows.retry import THREE_ATTEMPTS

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
        self.versioned_calls: list[bool] = []
        self.runs: list[str | None] = []
        self.heartbeat_timeouts: list[timedelta | None] = []
        self.gate = asyncio.Event()
        self.gate.set()
        self.arrived = asyncio.Event()

    @activity.defn(name="gateway_cleanup_pass")
    async def run(self, request: dict[str, Any] | None = None) -> dict[str, Any] | None:
        """Record the pass, wait for the gate, and answer the next scripted value."""
        self.calls += 1
        self.versioned_calls.append(request is not None)
        self.runs.append(activity.info().workflow_run_id)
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


def _version(
    kind: CleanupKind,
    name: str,
    *,
    token_id: str | None = None,
) -> CleanupVersion:
    """Build an exact version with the same datetime type as the activity."""
    return CleanupVersion(
        kind=kind,
        row_id=name if kind == "login" else str(uuid5(NAMESPACE_URL, name)),
        gateway_id=None if kind == "context" else "gateway-1",
        token_fingerprint=(
            hashlib.sha256(token_id.encode()).hexdigest() if token_id else None
        ),
        generation_at=(
            datetime(2026, 11, 23, 12, tzinfo=UTC)
            if kind in ("login", "route")
            else None
        ),
    )


class VersionedCleanupPass:
    """Temporal activity seam exposing provider attempts for individual versions."""

    def __init__(self, initial_refusals: list[CleanupVersion]) -> None:
        """Record individual target attempts from the workflow timeout seam."""
        self.refused: list[CleanupVersion] = []
        self.pending_refusals = list(initial_refusals)
        self.pending_successes: list[CleanupVersion] = []
        self.lock_once: set[CleanupVersion] = set()
        self.provider_attempts: list[tuple[CleanupVersion, float, str | None]] = []
        self.successful_new: list[CleanupVersion] = []
        self.requests: list[CleanupRequest | None] = []
        self.run_ids: list[str | None] = []
        self.calls = 0
        self.completed = 0
        self.changed = asyncio.Event()

    def queue_refusal(self, version: CleanupVersion) -> None:
        """Make a second refused target visible to the next pass."""
        self.pending_refusals.append(version)

    def queue_success(self, version: CleanupVersion) -> None:
        """Make one successful target visible to the next scan."""
        self.pending_successes.append(version)

    @activity.defn(name="gateway_cleanup_pass")
    async def run(self, request: CleanupRequest | None = None) -> CleanupResult:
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
                include_new = request.include_new
                due = [version for version in self.refused if version in request.due]
            locked = self.lock_once.intersection(due)
            self.lock_once.difference_update(locked)
            due = [version for version in due if version not in locked]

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

            retained = [*request.held, *locked]
            return CleanupResult(refused=due, retained=retained, completed=completed)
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
    passes: VersionedCleanupPass, version: CleanupVersion
) -> list[tuple[CleanupVersion, float, str | None]]:
    """Read the recorded provider attempts for this exact version."""
    return [attempt for attempt in passes.provider_attempts if attempt[0] == version]


async def _ten_serial_asks(
    client: Client,
    passes: VersionedCleanupPass,
    work: list[CleanupVersion],
    *,
    expected_refusal_attempts: int,
    refused: list[CleanupVersion],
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
            request = passes.requests[-1]
            assert request is not None
            assert request.include_new is False
            assert request.held == []
            assert set(request.due) == set(old)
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
    first = _version("login", "login-first")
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
            resumed_request = passes.requests[-1]
            assert resumed_request is not None
            assert set(resumed_request.held) == {first, second}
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


async def test_a_due_version_held_by_a_lock_waits_for_an_ask() -> None:
    """A skipped due row resumes on an ask after the lock releases."""
    version = _version("context", "locked-context")
    passes = VersionedCleanupPass([version])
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
        passes.lock_once.add(version)
        await env.sleep(timedelta(seconds=30))
        await _versioned_passes_reach(passes, 2)
        assert len(_attempts_for(passes, version)) == 1

        await env.sleep(timedelta(seconds=5))
        assert passes.calls == 2
        await _ask(env.client)
        await _versioned_passes_reach(passes, 3)
        request = passes.requests[-1]
        assert request is not None
        assert request.due == [version]
        assert len(_attempts_for(passes, version)) == 2
        await run.terminate()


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


async def _ask(client: Client, *versions: CleanupVersion) -> WorkflowHandle[Any, Any]:
    """Ask for cleanup exactly as a commit's starter does, and return its handle."""
    starts = _Starts(client)
    starter = TemporalDatasetWorkflowClient(SETTINGS, client=cast(Client, starts))
    await starter.start_gateway_cleanup(versions)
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
        run = await _ask(client)
        await _result(run)
        steps = await timeline(client, run.id)
    assert passes.calls == THREE_ATTEMPTS.maximum_attempts + 1
    assert steps == ["pass", "30", "fired", "pass"]


async def test_the_wait_doubles_per_refused_pass() -> None:
    """A refused pass waits 30 s, the next 60 s, and a clean pass ends the run."""
    passes = Passes([REFUSED, REFUSED, True])
    async with _running(passes) as client:
        run = await _ask(client)
        await _result(run)
        steps = await timeline(client, run.id)
    assert steps == ["pass", "30", "fired", "pass", "60", "fired", "pass"]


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
        run = await _ask(client)
        await _result(run)
        steps = await timeline(client, run.id)
    # Review finding (the continued position depends on the history length) shown
    # invalid: the hand-over is pinned before the doubled wait on purpose, since a later
    # one leaves this list unchanged for a run that drops the carried count.
    assert steps == [
        *["pass", "30", "fired", "pass", "60", "fired"],
        "continued",
        *["pass", "120", "fired", "pass"],
    ]
    assert len(set(passes.runs)) == 2


async def test_main_history_before_version_retries_replays(monkeypatch) -> None:
    """Replay refusal waits and continuation recorded on pre-G1 main c22804051a."""
    monkeypatch.setattr(
        workflow.Info,
        "is_continue_as_new_suggested",
        lambda info: (
            info.continued_run_id is None and info.get_current_history_length() >= 20
        ),
    )
    recorded = (
        Path(__file__).with_name("data")
        / "gateway_cleanup_before_version_retries_history.json"
    )
    replayer = Replayer(
        workflows=[GatewayCleanupWorkflow],
        workflow_runner=UnsandboxedWorkflowRunner(),
    )
    for history in json.loads(recorded.read_text())["histories"]:
        await replayer.replay_workflow(
            WorkflowHistory.from_json("gateway-cleanup", history)
        )


async def test_an_open_legacy_run_adopts_the_versioned_pass(monkeypatch) -> None:
    """Upgrade during an old activity and keep the old failure in the next wait."""
    passes = Passes([REFUSED, REFUSED, True])
    passes.gate.clear()
    async with (
        await WorkflowEnvironment.start_time_skipping() as env,
        Worker(
            env.client,
            task_queue=SETTINGS.control_task_queue,
            activities=[passes.run],
        ),
    ):
        workflow_worker = {
            "task_queue": SETTINGS.control_task_queue,
            "workflows": [GatewayCleanupWorkflow],
            "max_cached_workflows": 0,
            "workflow_runner": UnsandboxedWorkflowRunner(),
        }
        with monkeypatch.context() as old_code:
            old_code.setattr(workflow, "patched", lambda _: False)
            async with Worker(env.client, **workflow_worker):
                run = await _ask(env.client)
                await _passes_reach(passes, 1)
        async with Worker(env.client, **workflow_worker):
            passes.gate.set()
            await _result(run)
        steps = await timeline(env.client, run.id)
    assert passes.versioned_calls == [False, True, True]
    assert steps == ["pass", "30", "fired", "pass", "60", "fired", "pass"]


#: A secret a commit gave up.
DISCARDED = CleanupVersion("secret", "file:0a")


class DiscardPass:
    """A cleanup pass that records what was due, and refuses as often as it is told."""

    def __init__(self, refusals: int = 0) -> None:
        """Refuse every due target in the first *refusals* passes that have one."""
        self.refusals = refusals
        self.due: list[list[CleanupVersion]] = []
        self.gate = asyncio.Event()
        self.gate.set()
        self.arrived = asyncio.Event()

    @property
    def tries(self) -> int:
        """How many passes tried the discarded secret."""
        return sum(DISCARDED in due for due in self.due)

    @activity.defn(name="gateway_cleanup_pass")
    async def run(self, request: CleanupRequest) -> CleanupResult:
        """Record the pass, wait for the gate, and refuse or finish what was due."""
        self.due.append(request.due)
        self.arrived.set()
        await self.gate.wait()
        if request.due and self.refusals:
            self.refusals -= 1
            return CleanupResult(refused=request.due, retained=request.held)
        return CleanupResult(retained=request.held)


async def test_a_discarded_secret_is_due_in_the_pass_its_commit_asks_for() -> None:
    """One pass takes it, and the run ends with nothing left to do."""
    passes = DiscardPass()
    async with _running(passes) as client:
        await _result(await _ask(client, DISCARDED))
    assert passes.tries == 1


async def test_a_secret_discarded_during_a_pass_is_due_in_the_next() -> None:
    """The open pass began before its commit, so the same run takes it next."""
    passes = DiscardPass()
    passes.gate.clear()
    async with _running(passes) as client:
        await _ask(client)
        async with asyncio.timeout(10):
            await passes.arrived.wait()
        run = await _ask(client, DISCARDED)
        passes.gate.set()
        await _result(run)
    assert passes.due == [[], [DISCARDED]]


async def test_a_refused_secret_is_tried_again_across_a_continue_as_new(
    monkeypatch,
) -> None:
    """The run that hands over carries the refused secret to the one that retries it."""
    monkeypatch.setattr(
        workflow.Info,
        "is_continue_as_new_suggested",
        lambda info: info.continued_run_id is None and bool(passes.tries),
    )
    passes = DiscardPass(refusals=2)
    async with _running(passes, unsandboxed=True) as client:
        run = await _ask(client, DISCARDED)
        await _result(run)
        steps = await timeline(client, run.id)
    assert passes.tries == 3
    assert "continued" in steps


async def test_a_run_the_last_release_left_open_replays_with_its_discards(
    monkeypatch,
) -> None:
    """A new API signals `discard` to a worker that has no such signal; the worker that
    replaces it replays that run and takes the secret in its next pass."""
    passes = DiscardPass()
    passes.gate.clear()
    async with (
        await WorkflowEnvironment.start_time_skipping() as env,
        Worker(
            env.client,
            task_queue=SETTINGS.control_task_queue,
            activities=[passes.run],
        ),
    ):
        workflow_worker = {
            "task_queue": SETTINGS.control_task_queue,
            "workflows": [GatewayCleanupWorkflow],
            "max_cached_workflows": 0,
            "workflow_runner": UnsandboxedWorkflowRunner(),
        }
        signals = workflow._Definition.must_from_class(GatewayCleanupWorkflow).signals
        with monkeypatch.context() as last_release:
            last_release.delitem(signals, "discard")
            async with Worker(env.client, **workflow_worker):
                await _ask(env.client)
                async with asyncio.timeout(10):
                    await passes.arrived.wait()
                run = await _ask(env.client, DISCARDED)
        async with Worker(env.client, **workflow_worker):
            passes.gate.set()
            await _result(run)
        history = await run.fetch_history()
    assert passes.due == [[], [DISCARDED]]
    assert "WORKFLOW_TASK_FAILED" not in str(history.to_json())


async def test_a_discard_alone_starts_no_pass() -> None:
    """It only stores, so a run an older worker left open replays the same commands."""
    passes = DiscardPass()
    passes.gate.clear()
    async with _running(passes) as client:
        run = await _ask(client)
        async with asyncio.timeout(10):
            await passes.arrived.wait()
        await run.signal("discard", [DISCARDED])
        passes.gate.set()
        await asyncio.sleep(0.2)
        assert passes.due == [[]]

        await _result(await _ask(client))
    assert passes.due == [[], [DISCARDED]]


async def test_a_pass_lost_with_its_worker_times_out_on_its_heartbeat() -> None:
    """A deploy kills a pass mid-run: its heartbeat timeout frees the run, where the
    start-to-close timeout would hold every later ask for 30 minutes."""
    passes = Passes([])
    async with _running(passes) as client:
        await _result(await _ask(client))
    assert passes.heartbeat_timeouts == [timedelta(seconds=120)]


async def test_only_a_no_input_cleanup_pass_logs_the_legacy_marker(caplog) -> None:
    """The legacy activity emits one marker; the versioned activity emits none."""
    import logging

    service = SimpleNamespace(run_gateway_cleanup=AsyncMock())
    activities = GatewayCleanupActivities(cast(JobService, service))
    request = CleanupRequest()
    marker = "gateway cleanup legacy pass (no input)"

    with caplog.at_level(logging.INFO, logger="temporalio.activity"):
        await ActivityEnvironment().run(activities.clean)
        legacy_logs = [record.getMessage() for record in caplog.records]
        caplog.clear()
        await ActivityEnvironment().run(activities.clean, request)
        versioned_logs = [record.getMessage() for record in caplog.records]

    assert sum(message.startswith(marker) for message in legacy_logs) == 1
    assert all(not message.startswith(marker) for message in versioned_logs)
    assert service.run_gateway_cleanup.await_args_list[0].args == ()
    assert service.run_gateway_cleanup.await_args_list[1].args == (request,)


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
