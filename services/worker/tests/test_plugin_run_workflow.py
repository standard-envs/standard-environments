"""`PluginRunWorkflow` stages, launches and follows a run until it ends, then files it
and deletes its secret, whether it finished, failed to start or was cancelled."""

from __future__ import annotations

import asyncio
import contextlib
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from temporalio import activity
from temporalio.client import (
    WorkflowExecutionStatus,
    WorkflowFailureError,
    WorkflowHistory,
)
from temporalio.exceptions import ApplicationError, CancelledError
from temporalio.service import RPCError
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from ge_core.adapters.cloud_run_jobs import ExecutionState
from ge_worker.plugin_runs import STARTED_CANCELLED, STARTED_FAILURE, Launched, Seen
from ge_worker.workflows.plugin_run import PluginRunWorkflow
from ge_worker.workflows.retry import STEP_RETRY

LAUNCHED = Launched(
    execution="projects/p/locations/r/jobs/ge-plugin-run/executions/e1",
    secret_version="projects/p/secrets/ge-plugin-a/versions/1",
    secret_ref="vault/ref",
)


class FakeRun:
    """Activities recording each call: the stage's skill, the launch's result and the
    states the polls see, in order."""

    def __init__(
        self,
        *,
        skill: str = "cas:sha256:" + "a" * 64 + "/analyze-runs",
        launched: Launched = LAUNCHED,
        states: tuple[ExecutionState, ...] = (ExecutionState.SUCCEEDED,),
        launch_error: str | None = None,
        started_before_failure: bool = False,
        cancel_started_launch: bool = False,
        hold_launch: asyncio.Event | None = None,
        poll_failures: int = 0,
        hold_stage: asyncio.Event | None = None,
        waiting_sources: int = 0,
        release_refusals: int = 0,
    ) -> None:
        """A run that goes as these arguments say; the first *poll_failures* looks
        fail as a Cloud Run API outage would, and the first *release_refusals*
        releases as a gateway outage would."""
        self.skill, self.launched, self.states = skill, launched, list(states)
        self.launch_error = launch_error
        self.started_before_failure = started_before_failure
        self.cancel_started_launch = cancel_started_launch
        self.hold_launch = hold_launch
        self.poll_failures = poll_failures
        self.hold_stage = hold_stage
        self.waiting_sources = waiting_sources
        self.release_refusals = release_refusals
        self.calls: list[tuple[str, object]] = []
        self.deadlines: list[str | None] = []
        self.released: list[str] = []
        self.finishes_seen_at_release: list[int] = []

    @activity.defn(name="plugin_run_stage")
    async def stage(self, analysis_id: str, deadline: str | None = None) -> str:
        """The staged skill, or "" when the analysis is no longer queued."""
        self.calls.append(("stage", analysis_id))
        self.deadlines.append(deadline)
        if self.hold_stage is not None:
            await self.hold_stage.wait()
        if self.waiting_sources:
            self.waiting_sources -= 1
            return "wait:analyses"
        return self.skill

    @activity.defn(name="plugin_run_launch")
    async def launch(self, analysis_id: str, skill: str) -> Launched:
        """The started execution, or the refusal that stops it starting."""
        self.calls.append(("launch", skill))
        if self.hold_launch is not None:
            await self.hold_launch.wait()
        if self.cancel_started_launch:
            try:
                while True:
                    activity.heartbeat()
                    await asyncio.sleep(0.01)
            except asyncio.CancelledError as exc:
                raise ApplicationError(
                    "cancelled after start",
                    self.launched.model_dump(),
                    type=STARTED_CANCELLED,
                    non_retryable=True,
                ) from exc
        if self.launch_error:
            if self.started_before_failure:
                raise ApplicationError(
                    self.launch_error,
                    self.launched.model_dump(),
                    type=STARTED_FAILURE,
                    non_retryable=True,
                )
            raise RuntimeError(self.launch_error)
        return self.launched

    @activity.defn(name="plugin_run_poll")
    async def poll(self, analysis_id: str, execution: str) -> Seen:
        """The next state."""
        self.calls.append(("poll", execution))
        if self.poll_failures:
            self.poll_failures -= 1
            raise RuntimeError("503 Service Unavailable")
        return Seen(state=self.states.pop(0), message="exit 137")

    @activity.defn(name="plugin_run_finish")
    async def finish(
        self, analysis_id: str, seen: Seen, launched: Launched | None = None
    ) -> None:
        """Record how the run is filed."""
        self.calls.append(("finish", (seen.state, launched)))

    @activity.defn(name="plugin_run_release_gateway")
    async def release_gateway(self, analysis_id: str) -> None:
        """Record the release and how many finishes came first; refuse while told to."""
        self.finishes_seen_at_release.append(
            sum(1 for name, _ in self.calls if name == "finish")
        )
        if self.release_refusals:
            self.release_refusals -= 1
            raise RuntimeError("gateway unavailable")
        self.released.append(analysis_id)


async def _wake_until_done(
    env: WorkflowEnvironment,
    handle,
    advance: timedelta = timedelta(minutes=1),
) -> None:
    """Send `wake` until the workflow ends, moving the clock by *advance* first, since
    the test server skips time only while a result is awaited."""
    while (await handle.describe()).status == WorkflowExecutionStatus.RUNNING:
        await asyncio.sleep(0.02)
        await env.sleep(advance)
        with contextlib.suppress(RPCError):
            await handle.signal("wake")
    await handle.result()


async def _run(
    fake: FakeRun,
    *,
    unsandboxed: bool = False,
    advance: timedelta = timedelta(minutes=1),
) -> list[tuple[str, object]]:
    """Run the workflow once against *fake*, waking it after each look; the calls it
    made."""
    from temporalio.worker import UnsandboxedWorkflowRunner
    from temporalio.worker.workflow_sandbox import SandboxedWorkflowRunner

    async with await WorkflowEnvironment.start_time_skipping() as env:
        queue = f"plugin-run-test-{uuid4()}"
        async with Worker(
            env.client,
            task_queue=queue,
            workflows=[PluginRunWorkflow],
            workflow_runner=UnsandboxedWorkflowRunner()
            if unsandboxed
            else SandboxedWorkflowRunner(),
            activities=[
                fake.stage,
                fake.launch,
                fake.poll,
                fake.finish,
                fake.release_gateway,
            ],
        ):
            handle = await env.client.start_workflow(
                PluginRunWorkflow.run,
                "a1",
                id=f"plugin-run-{uuid4()}",
                task_queue=queue,
            )
            await _wake_until_done(env, handle, advance)
    return fake.calls


async def test_a_run_is_followed_until_it_ends_then_filed() -> None:
    """Polls continue while the execution runs; the end is filed with the launch."""
    fake = FakeRun(
        states=(
            ExecutionState.RUNNING,
            ExecutionState.RUNNING,
            ExecutionState.SUCCEEDED,
        )
    )

    calls = await _run(fake)

    assert [name for name, _ in calls] == [
        "stage",
        "launch",
        "poll",
        "poll",
        "poll",
        "finish",
    ]
    assert calls[-1] == ("finish", (ExecutionState.SUCCEEDED, LAUNCHED))


async def test_a_refused_gateway_release_is_retried_without_filing_again() -> None:
    """The run's key is released in a step of its own after finish, which a refusal
    repeats alone: the run is filed once, and the release lands on its second try."""
    fake = FakeRun(release_refusals=1)

    calls = await _run(fake)

    assert [name for name, _ in calls].count("finish") == 1
    assert fake.finishes_seen_at_release == [1, 1]
    assert fake.released == ["a1"]


def _release_policy(
    history: WorkflowHistory, release: str
) -> tuple[timedelta, float, timedelta]:
    """The initial wait, growth and longest wait the server recorded when it scheduled
    the activity named *release*."""
    scheduled = [
        event.activity_task_scheduled_event_attributes
        for event in history.events
        if event.HasField("activity_task_scheduled_event_attributes")
    ]
    policy = next(a.retry_policy for a in scheduled if a.activity_type.name == release)
    return (
        policy.initial_interval.ToTimedelta(),
        policy.backoff_coefficient,
        policy.maximum_interval.ToTimedelta(),
    )


_STEP_SCHEDULE = (
    STEP_RETRY.initial_interval,
    STEP_RETRY.backoff_coefficient,
    STEP_RETRY.maximum_interval,
)


async def test_a_plugin_runs_release_step_is_scheduled_on_the_job_steps_retry() -> None:
    """The release step retries 2 s doubling to 1 min as a job's does, not on
    Temporal's default."""
    empty = Launched(execution="", secret_version="", secret_ref="")
    fake = FakeRun(launched=empty)
    async with await WorkflowEnvironment.start_time_skipping() as env:
        queue = f"plugin-run-test-{uuid4()}"
        async with Worker(
            env.client,
            task_queue=queue,
            workflows=[PluginRunWorkflow],
            activities=[fake.stage, fake.launch, fake.finish, fake.release_gateway],
        ):
            handle = await env.client.start_workflow(
                PluginRunWorkflow.run,
                "a1",
                id=f"plugin-run-{uuid4()}",
                task_queue=queue,
            )
            await handle.result()
            history = await handle.fetch_history()

    assert _release_policy(history, "plugin_run_release_gateway") == _STEP_SCHEDULE


class FakeConversation:
    """Conversation activities that launch nothing, so the workflow goes straight to
    its finish and release steps."""

    @activity.defn(name="task_qa_launch")
    async def launch(self, session_id: str, generation: int) -> str:
        """Start no execution."""
        return ""

    @activity.defn(name="task_qa_finish")
    async def finish(
        self, session_id: str, generation: int, execution: str, error: str
    ) -> None:
        """Accept the retirement."""

    @activity.defn(name="task_qa_release_gateway")
    async def release_gateway(self, session_id: str, generation: int) -> None:
        """Accept the release."""


async def test_a_conversations_release_step_is_scheduled_on_the_job_steps_retry() -> (
    None
):
    """The release step retries 2 s doubling to 1 min as a job's does, not on
    Temporal's default."""
    from ge_worker.workflows.task_qa import TaskQaWorkflow

    fake = FakeConversation()
    async with await WorkflowEnvironment.start_time_skipping() as env:
        queue = f"task-qa-test-{uuid4()}"
        async with Worker(
            env.client,
            task_queue=queue,
            workflows=[TaskQaWorkflow],
            activities=[fake.launch, fake.finish, fake.release_gateway],
        ):
            handle = await env.client.start_workflow(
                TaskQaWorkflow.run,
                args=["s1", 1],
                id=f"task-qa-{uuid4()}",
                task_queue=queue,
            )
            await handle.result()
            history = await handle.fetch_history()

    assert _release_policy(history, "task_qa_release_gateway") == _STEP_SCHEDULE


async def test_a_launch_that_fails_is_still_filed_and_its_secret_deleted() -> None:
    """A refused launch ends in finish, failed, with nothing launched to follow."""
    calls = await _run(FakeRun(launch_error="the plugin's credential is not usable"))

    assert [name for name, _ in calls] == ["stage", "launch", "finish"]
    assert calls[-1] == ("finish", (ExecutionState.FAILED, None))


async def test_a_run_cancelled_before_staging_starts_nothing() -> None:
    """An analysis no longer queued is filed cancelled without a launch."""
    calls = await _run(FakeRun(skill=""))

    assert [name for name, _ in calls] == ["stage", "finish"]
    assert calls[-1] == ("finish", (ExecutionState.CANCELLED, None))


async def test_a_run_cancelled_before_launch_is_filed_cancelled() -> None:
    """A launch that finds the analysis cancelled starts nothing and is filed so."""
    empty = Launched(execution="", secret_version="", secret_ref="")

    calls = await _run(FakeRun(launched=empty))

    assert [name for name, _ in calls] == ["stage", "launch", "finish"]
    assert calls[-1] == ("finish", (ExecutionState.CANCELLED, empty))


async def test_a_short_cloud_run_outage_does_not_fail_a_running_run() -> None:
    """CodeRabbit (PR 827): five failed looks in a row are an outage, not the run's
    end; following resumes and the run is filed as it ended."""
    calls = await _run(FakeRun(poll_failures=5))

    assert calls[-1] == ("finish", (ExecutionState.SUCCEEDED, LAUNCHED))


async def test_an_outage_past_half_an_hour_ends_the_run_failed_and_still_filed() -> (
    None
):
    """CI review (PR 827): once failed looks pass `_POLL_OUTAGE`, the run is filed
    failed with its launch, so finish stops the execution and deletes its secret."""
    fake = FakeRun(poll_failures=10_000)

    calls = await _run(fake)

    polls = sum(1 for name, _ in calls if name == "poll")
    assert polls > 5
    assert calls[-1] == ("finish", (ExecutionState.FAILED, LAUNCHED))


async def test_a_workflow_cancelled_mid_stage_files_without_waiting_for_it() -> None:
    """A stage reading a large selection takes minutes: a cancel files the run at once
    and leaves the step to its next heartbeat."""
    import asyncio

    hold = asyncio.Event()
    fake = FakeRun(hold_stage=hold)
    async with await WorkflowEnvironment.start_time_skipping() as env:
        queue = f"plugin-run-test-{uuid4()}"
        async with Worker(
            env.client,
            task_queue=queue,
            workflows=[PluginRunWorkflow],
            activities=[
                fake.stage,
                fake.launch,
                fake.poll,
                fake.finish,
                fake.release_gateway,
            ],
        ):
            handle = await env.client.start_workflow(
                PluginRunWorkflow.run,
                "a1",
                id=f"plugin-run-{uuid4()}",
                task_queue=queue,
            )
            while not fake.calls:
                await asyncio.sleep(0.05)
            await handle.cancel()
            with contextlib.suppress(Exception):
                await handle.result()
            filed = list(fake.calls)
            hold.set()

    assert filed == [("stage", "a1"), ("finish", (ExecutionState.CANCELLED, None))]


async def test_a_cancelled_workflow_still_files_and_cleans_up() -> None:
    """Review (PR 827): an operator cancelling the workflow mid-run still gets the
    finish step, told the run was cancelled so it stops the execution."""
    import asyncio

    fake = FakeRun(states=(ExecutionState.RUNNING,) * 1000)
    async with await WorkflowEnvironment.start_time_skipping() as env:
        queue = f"plugin-run-test-{uuid4()}"
        async with Worker(
            env.client,
            task_queue=queue,
            workflows=[PluginRunWorkflow],
            activities=[
                fake.stage,
                fake.launch,
                fake.poll,
                fake.finish,
                fake.release_gateway,
            ],
        ):
            handle = await env.client.start_workflow(
                PluginRunWorkflow.run,
                "a1",
                id=f"plugin-run-{uuid4()}",
                task_queue=queue,
            )
            while not any(name == "poll" for name, _ in fake.calls):
                await asyncio.sleep(0.05)
            await handle.cancel()
            with contextlib.suppress(Exception):
                await handle.result()

    assert fake.calls[-1] == ("finish", (ExecutionState.CANCELLED, LAUNCHED))


async def test_a_workflow_cancelled_during_staging_is_filed_cancelled() -> None:
    """gitar (PR 827): a cancel that lands while an activity runs arrives as an
    ActivityError wrapping Temporal's CancelledError; it is filed cancelled too."""
    release = asyncio.Event()
    fake = FakeRun(hold_stage=release)
    async with await WorkflowEnvironment.start_time_skipping() as env:
        queue = f"plugin-run-test-{uuid4()}"
        async with Worker(
            env.client,
            task_queue=queue,
            workflows=[PluginRunWorkflow],
            activities=[
                fake.stage,
                fake.launch,
                fake.poll,
                fake.finish,
                fake.release_gateway,
            ],
        ):
            handle = await env.client.start_workflow(
                PluginRunWorkflow.run,
                "a1",
                id=f"plugin-run-{uuid4()}",
                task_queue=queue,
            )
            while not fake.calls:
                await asyncio.sleep(0.05)
            await handle.cancel()
            with contextlib.suppress(Exception):
                await handle.result()
            release.set()

    assert fake.calls[-1] == ("finish", (ExecutionState.CANCELLED, None))


async def test_comparison_waits_for_sources_before_starting_a_paid_execution() -> None:
    """The workflow waits for source reports before launching synthesis."""
    calls = await _run(FakeRun(waiting_sources=2))
    assert [name for name, _ in calls] == [
        "stage",
        "stage",
        "stage",
        "launch",
        "poll",
        "finish",
    ]


async def test_waiting_sources_expire_without_starting_paid_execution(
    monkeypatch,
) -> None:
    """The source wait ends failed even when source rows never advance."""
    from datetime import timedelta

    from ge_worker.workflows import plugin_run

    monkeypatch.setattr(plugin_run, "_SOURCE_WAIT_LIMIT", timedelta(seconds=60))
    calls = await _run(
        FakeRun(waiting_sources=10),
        unsandboxed=True,
        advance=timedelta(seconds=30),
    )
    assert not any(name == "launch" for name, _ in calls)
    assert calls[-1] == ("finish", (ExecutionState.FAILED, None))


async def test_failed_launch_carries_started_execution_through_temporal():
    """Serialized failure details retain the handle for terminal cleanup."""
    calls = await _run(
        FakeRun(
            launch_error="recording failed; cancellation failed",
            started_before_failure=True,
        )
    )
    assert calls[-1] == ("finish", (ExecutionState.FAILED, LAUNCHED))


async def test_workflow_cancel_during_launch_retains_started_handle():
    """Cancellation waits for activity metadata before terminal cleanup."""
    fake = FakeRun(cancel_started_launch=True)
    async with await WorkflowEnvironment.start_time_skipping() as env:
        queue = f"plugin-run-test-{uuid4()}"
        async with Worker(
            env.client,
            max_heartbeat_throttle_interval=timedelta(milliseconds=20),
            task_queue=queue,
            workflows=[PluginRunWorkflow],
            activities=[
                fake.stage,
                fake.launch,
                fake.poll,
                fake.finish,
                fake.release_gateway,
            ],
        ):
            handle = await env.client.start_workflow(
                PluginRunWorkflow.run,
                "a1",
                id=f"plugin-run-{uuid4()}",
                task_queue=queue,
            )
            async with asyncio.timeout(10):
                while not any(name == "launch" for name, _ in fake.calls):
                    await asyncio.sleep(0.01)
                await handle.cancel()
                with pytest.raises(WorkflowFailureError) as failure:
                    await handle.result()
            assert isinstance(failure.value.cause, CancelledError)
    assert not any(name == "poll" for name, _ in fake.calls)
    assert fake.calls[-1] == ("finish", (ExecutionState.CANCELLED, LAUNCHED))


async def test_nonheartbeating_launch_keeps_cancellation_after_returning_handle():
    """Production-shaped launch completion cannot consume workflow cancellation."""
    release = asyncio.Event()
    fake = FakeRun(hold_launch=release)
    async with await WorkflowEnvironment.start_time_skipping() as env:
        queue = f"plugin-run-test-{uuid4()}"
        async with Worker(
            env.client,
            task_queue=queue,
            workflows=[PluginRunWorkflow],
            activities=[
                fake.stage,
                fake.launch,
                fake.poll,
                fake.finish,
                fake.release_gateway,
            ],
        ):
            handle = await env.client.start_workflow(
                PluginRunWorkflow.run,
                "a1",
                id=f"plugin-run-{uuid4()}",
                task_queue=queue,
            )
            async with asyncio.timeout(10):
                while not any(name == "launch" for name, _ in fake.calls):
                    await asyncio.sleep(0.01)
                await handle.cancel()
                while not any(
                    event.HasField("activity_task_cancel_requested_event_attributes")
                    for event in (await handle.fetch_history()).events
                ):
                    await asyncio.sleep(0.01)
                release.set()
                with pytest.raises(WorkflowFailureError) as failure:
                    await handle.result()
            assert isinstance(failure.value.cause, CancelledError)
    assert not any(name == "poll" for name, _ in fake.calls)
    assert fake.calls[-1] == ("finish", (ExecutionState.CANCELLED, LAUNCHED))


async def test_staging_detects_a_lost_worker_within_one_minute() -> None:
    """A killed worker must retry staging before the one-hour upload deadline."""
    timeouts = []

    class ObserveStage(FakeRun):
        """Observe the actual activity options scheduled by the production workflow."""

        @activity.defn(name="plugin_run_stage")
        async def stage(self, analysis_id: str, deadline: str | None = None) -> str:
            """Capture the heartbeat deadline before completing staging."""
            timeouts.append(activity.info().heartbeat_timeout)
            return self.skill

    await _run(ObserveStage())
    assert timeouts == [timedelta(minutes=1)]


async def test_a_stage_cut_more_often_than_the_old_cap_still_completes() -> None:
    """Each worker restart mid-stage costs the stage one attempt; four in a row (one
    more than the old three-attempt cap) still end in a launched, filed run."""

    class CutStage(FakeRun):
        """A stage whose first four attempts end as a restarted worker's do."""

        @activity.defn(name="plugin_run_stage")
        async def stage(self, analysis_id: str, deadline: str | None = None) -> str:
            """Fail attempts 1 to 4 as interrupted, then return the skill."""
            self.calls.append(("stage", activity.info().attempt))
            if activity.info().attempt < 5:
                raise RuntimeError("worker shut down mid-stage")
            return self.skill

    calls = await _run(CutStage())

    assert [call for call in calls if call[0] == "stage"] == [
        ("stage", attempt) for attempt in range(1, 6)
    ]
    assert calls[-1] == ("finish", (ExecutionState.SUCCEEDED, LAUNCHED))


async def test_a_refused_stage_fails_on_its_first_attempt_with_its_message() -> None:
    """A stage refusal is filed at once, with the text the activity raised."""

    class RefusedStage(FakeRun):
        """A stage that refuses as `PluginRunActivities.stage` types a refusal."""

        @activity.defn(name="plugin_run_stage")
        async def stage(self, analysis_id: str, deadline: str | None = None) -> str:
            """Refuse with a non-retryable error."""
            self.calls.append(("stage", activity.info().attempt))
            raise ApplicationError(
                "the plugin's credential is not usable",
                type="PluginRunUnavailable",
                non_retryable=True,
            )

        @activity.defn(name="plugin_run_finish")
        async def finish(
            self, analysis_id: str, seen: Seen, launched: Launched | None = None
        ) -> None:
            """Record the filed state and its message."""
            self.calls.append(("finish", (seen.state, seen.message)))

    calls = await _run(RefusedStage())

    assert calls == [
        ("stage", 1),
        ("finish", (ExecutionState.FAILED, "the plugin's credential is not usable")),
    ]


def _timers(history) -> int:
    """How many timers a workflow history started."""
    return sum(
        1 for e in history.events if e.HasField("timer_started_event_attributes")
    )


async def test_a_running_execution_holds_no_timer_and_one_wake_buys_one_look() -> None:
    """R8: with the execution running the workflow sleeps with no timer; one `wake`
    (the execution-ended event) buys exactly one more look."""
    fake = FakeRun(states=(ExecutionState.RUNNING, ExecutionState.SUCCEEDED))
    async with await WorkflowEnvironment.start_time_skipping() as env:
        queue = f"plugin-run-test-{uuid4()}"
        async with Worker(
            env.client,
            task_queue=queue,
            workflows=[PluginRunWorkflow],
            activities=[
                fake.stage,
                fake.launch,
                fake.poll,
                fake.finish,
                fake.release_gateway,
            ],
        ):
            handle = await env.client.start_workflow(
                PluginRunWorkflow.run,
                "a1",
                id=f"plugin-run-{uuid4()}",
                task_queue=queue,
            )
            while not any(name == "poll" for name, _ in fake.calls):
                await asyncio.sleep(0.02)
            await env.sleep(timedelta(hours=3))
            assert [n for n, _ in fake.calls].count("poll") == 1
            assert _timers(await handle.fetch_history()) == 0
            await handle.signal("wake")
            await handle.result()
            history = await handle.fetch_history()
    assert [n for n, _ in fake.calls].count("poll") == 2
    assert fake.calls[-1] == ("finish", (ExecutionState.SUCCEEDED, LAUNCHED))
    assert _timers(history) == 0


async def test_a_comparison_waits_on_a_wake_with_its_deadline_recorded_by_stage() -> (
    None
):
    """R8: a comparison whose sources are queued holds no timer; the stage is handed
    the 24 hour deadline to record as its look, and runs again only when woken."""
    fake = FakeRun(waiting_sources=1)
    async with await WorkflowEnvironment.start_time_skipping() as env:
        queue = f"plugin-run-test-{uuid4()}"
        async with Worker(
            env.client,
            task_queue=queue,
            workflows=[PluginRunWorkflow],
            activities=[
                fake.stage,
                fake.launch,
                fake.poll,
                fake.finish,
                fake.release_gateway,
            ],
        ):
            handle = await env.client.start_workflow(
                PluginRunWorkflow.run,
                "a1",
                id=f"plugin-run-{uuid4()}",
                task_queue=queue,
            )
            while not fake.calls:
                await asyncio.sleep(0.02)
            await env.sleep(timedelta(hours=3))
            assert [n for n, _ in fake.calls] == ["stage"]
            assert _timers(await handle.fetch_history()) == 0
            await handle.signal("wake")
            await handle.result()
    assert [n for n, _ in fake.calls][:3] == ["stage", "stage", "launch"]
    first, second = (datetime.fromisoformat(d) for d in fake.deadlines[:2] if d)
    assert first == second
    assert first - datetime.now(UTC) > timedelta(hours=23)


async def test_a_source_that_never_finishes_fails_the_comparison_at_the_deadline() -> (
    None
):
    """R8: the dispatcher wakes the row at its recorded look (the deadline); the stage
    then finds the 24 hours spent and the comparison fails with the existing message."""
    fake = FakeRun(waiting_sources=10)
    async with await WorkflowEnvironment.start_time_skipping() as env:
        queue = f"plugin-run-test-{uuid4()}"
        async with Worker(
            env.client,
            task_queue=queue,
            workflows=[PluginRunWorkflow],
            activities=[
                fake.stage,
                fake.launch,
                fake.poll,
                fake.finish,
                fake.release_gateway,
            ],
        ):
            handle = await env.client.start_workflow(
                PluginRunWorkflow.run,
                "a1",
                id=f"plugin-run-{uuid4()}",
                task_queue=queue,
            )
            while not fake.calls:
                await asyncio.sleep(0.02)
            await env.sleep(timedelta(hours=25))
            await handle.signal("wake")
            await handle.result()
    assert not any(name == "launch" for name, _ in fake.calls)
    state, _ = fake.calls[-1][1]
    assert state is ExecutionState.FAILED


@pytest.mark.parametrize(
    "recorded",
    ["plugin_run_timerless_history.json", "task_qa_timerless_history.json"],
)
async def test_a_timerless_history_recorded_before_the_removal_still_replays(
    recorded: str,
) -> None:
    """Runs recorded from main (c7fc30cee) waited on `wake` with no timer: the workflows
    without their `_legacy_pause` branch replay them, and the history holds no timer."""
    from temporalio.client import WorkflowHistory
    from temporalio.worker import Replayer

    from ge_worker.workflows.task_qa import TaskQaWorkflow

    history = WorkflowHistory.from_json(
        "recorded", (Path(__file__).parent / "data" / recorded).read_text()
    )
    assert _timers(history) == 0
    await Replayer(workflows=[PluginRunWorkflow, TaskQaWorkflow]).replay_workflow(
        history
    )
