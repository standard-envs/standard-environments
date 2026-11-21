"""TaskQaWorkflow's credential expiry deadline: arming, refreshable sign-ins, replay."""

import asyncio as _asyncio
import contextlib
import dataclasses
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from temporalio import workflow as _workflow
from test_cli_model_listing import SALT, _codex_auth
from test_plugin_run_activities import (
    ADMIN,
    FakeGateway,
    FakeJobs,
    FakeSecrets,
    _deps,
    _route,
)
from test_plugin_run_activities import sessions as sessions
from test_plugin_run_activities import store as store
from test_task_qa_activities import EXECUTION, seed_conversation

from ge_api.db.tables import (
    Analysis,
    PluginSettings,
    UserCredential,
)
from ge_api.db.tables.task_qa import TaskQaSession
from ge_api.services.credential_import import Discovered, _backfill_expiry
from ge_core.adapters.cloud_run_jobs import (
    ExecutionState as _ExecutionState,
)
from ge_core.models.credential import CredentialKind, CredentialProvider
from ge_worker.activities import JobActivities
from ge_worker.plugin_runs import Seen as _Seen
from ge_worker.service import JobService
from ge_worker.task_qa import TaskQaActivities
from ge_worker.workflows.retry import (
    ONE_ATTEMPT as _ONE_ATTEMPT,
)
from ge_worker.workflows.retry import (
    STEP_RETRY as _STEP_RETRY,
)
from ge_worker.workflows.task_qa import (
    RELEASE_GATEWAY as _RELEASE_GATEWAY,
)
from ge_worker.workflows.task_qa import (
    TIMERLESS_WAITS as _TIMERLESS_WAITS,
)


async def _seed_expiring_conversation(
    sessions, store, *, hours: float = 3.0
) -> tuple[UUID, UUID, datetime]:
    """Seed a Task QA session on an OpenAI key whose expiry is *hours* away, as
    Settings stores one; a key is never refreshed, so its expiry arms the deadline."""
    expires_at = datetime.now(UTC) + timedelta(hours=hours)
    session_id = await seed_conversation(sessions, store, expires_at=expires_at)
    async with sessions() as db:
        row = await db.get_one(TaskQaSession, session_id)
    assert row.credential_id is not None
    return session_id, row.credential_id, expires_at


async def _keyed_deps(
    sessions, store, tmp_path, session_id: UUID, jobs: FakeJobs, secrets: FakeSecrets
) -> Any:
    """Run deps whose gateway serves the conversation's key route, as launch needs."""
    async with sessions() as db:
        analysis_id = await db.scalar(sa.select(Analysis.analysis_id))
    gateway = FakeGateway()
    await _route(sessions, analysis_id, gateway, run_id=session_id)
    return dataclasses.replace(
        _deps(sessions, store, tmp_path, jobs, secrets),
        gateway=gateway,
        byok_enabled=True,
    )


def _timer_durations(events: Any) -> list[float]:
    """Seconds of every `TimerStarted` command recorded in *events*."""
    return [
        e.timer_started_event_attributes.start_to_fire_timeout.ToTimedelta().total_seconds()
        for e in events
        if e.HasField("timer_started_event_attributes")
    ]


def _timer_deadlines(events: Any) -> list[datetime]:
    """When each recorded timer fires: its `TimerStarted` time plus its duration."""
    return [
        e.event_time.ToDatetime().replace(tzinfo=UTC)
        + e.timer_started_event_attributes.start_to_fire_timeout.ToTimedelta()
        for e in events
        if e.HasField("timer_started_event_attributes")
    ]


async def test_an_expiring_credential_wakes_and_cancels_task_qa_at_its_deadline_with_no_sweep(  # noqa: E501
    sessions, store, tmp_path
) -> None:
    """`TaskQaWorkflow` arms one deadline at `Seen.expires_at` and cancels the execution
    when virtual time reaches it, with no `sweep_batch_status` or external `wake`."""
    import asyncio

    from temporalio import activity
    from temporalio.testing import WorkflowEnvironment
    from temporalio.worker import UnsandboxedWorkflowRunner, Worker

    from ge_worker.workflows.task_qa import TaskQaWorkflow

    session_id, _, expires_at = await _seed_expiring_conversation(
        sessions, store, hours=3.0
    )
    jobs, secrets = FakeJobs(), FakeSecrets()
    deps = await _keyed_deps(sessions, store, tmp_path, session_id, jobs, secrets)
    first_poll = asyncio.Event()
    polls = 0

    async with await WorkflowEnvironment.start_time_skipping() as env:
        queue = f"task-qa-expiry-{uuid4()}"
        real = TaskQaActivities(
            deps,
            env.client,
            queue,
            "qa-test",
            "https://api.example.test",
            sessions,
        )

        @activity.defn(name="task_qa_poll")
        async def poll(
            sid: str, gen: int, execution: str, workflow_now: str | None = None
        ):  # noqa: ANN202
            """Delegate to real `poll` and signal once the first look completes."""
            nonlocal polls
            seen = (
                await real.poll(sid, gen, execution)
                if workflow_now is None
                else await real.poll(sid, gen, execution, workflow_now)
            )
            polls += 1
            first_poll.set()
            return seen

        async with Worker(
            env.client,
            task_queue=queue,
            workflows=[TaskQaWorkflow],
            activities=[real.launch, poll, real.finish, real.release_gateway],
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            handle = await env.client.start_workflow(
                TaskQaWorkflow.run,
                args=[str(session_id), 1],
                id=f"task-qa/{session_id}/1",
                task_queue=queue,
            )
            await asyncio.wait_for(first_poll.wait(), timeout=5)
            await env.sleep(timedelta(minutes=30))
            assert polls == 1 and jobs.cancelled == []
            await asyncio.wait_for(handle.result(), timeout=5)
            events = (await handle.fetch_history()).events

    timers = _timer_durations(events)
    assert len(timers) == 1 and timers[0] > 3600
    [deadline] = _timer_deadlines(events)
    assert abs((deadline - expires_at).total_seconds()) < 5
    assert polls == 2
    assert secrets.deleted == [f"ge-task-qa-{session_id}-1"]
    async with sessions() as db:
        row = await db.get_one(TaskQaSession, session_id)
    assert row.execution is not None and set(jobs.cancelled) == {row.execution}
    assert row.status == "failed"


async def test_an_expiry_filled_in_while_waiting_arms_the_deadline_at_the_next_wake(
    sessions, store, tmp_path
) -> None:
    """A Claude Code sign-in with no expiry arms no timer; once a re-import fills its
    `expires_at` (`_backfill_expiry`), the next `wake` arms one at that expiry."""
    import asyncio

    from temporalio import activity
    from temporalio.testing import WorkflowEnvironment
    from temporalio.worker import UnsandboxedWorkflowRunner, Worker

    from ge_worker.workflows.task_qa import TaskQaWorkflow

    token = "sk-ant-oat01-" + "A9x_Kd3" * 8
    session_id = await seed_conversation(
        sessions,
        store,
        provider=CredentialProvider.ANTHROPIC,
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        secret=token,
    )
    async with sessions() as db, db.begin():
        row = await db.get_one(TaskQaSession, session_id)
        settings = await db.get_one(PluginSettings, "task-qa")
        for picked in (row, settings):
            picked.agent = "claude-code"
            picked.model = "claude-sonnet-5-5"
        credential = await db.get_one(UserCredential, row.credential_id)
        assert credential.expires_at is None
    jobs, secrets = FakeJobs(), FakeSecrets()
    deps = _deps(sessions, store, tmp_path, jobs, secrets)
    polled = asyncio.Event()
    seen_expiries: list[datetime | None] = []

    async with await WorkflowEnvironment.start_time_skipping() as env:
        queue = f"task-qa-backfill-{uuid4()}"
        real = TaskQaActivities(
            deps, env.client, queue, "qa-test", "https://api.example.test", sessions
        )

        @activity.defn(name="task_qa_poll")
        async def poll(
            sid: str, gen: int, execution: str, workflow_now: str | None = None
        ):  # noqa: ANN202
            """Delegate to real `poll` and record each returned `expires_at`."""
            seen = (
                await real.poll(sid, gen, execution)
                if workflow_now is None
                else await real.poll(sid, gen, execution, workflow_now)
            )
            seen_expiries.append(seen.expires_at)
            polled.set()
            return seen

        async with Worker(
            env.client,
            task_queue=queue,
            workflows=[TaskQaWorkflow],
            activities=[real.launch, poll, real.finish, real.release_gateway],
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            handle = await env.client.start_workflow(
                TaskQaWorkflow.run,
                args=[str(session_id), 1],
                id=f"task-qa/{session_id}/1",
                task_queue=queue,
            )
            await asyncio.wait_for(polled.wait(), timeout=5)
            polled.clear()
            expires_at = datetime.now(UTC) + timedelta(hours=2)
            found = Discovered(
                provider=CredentialProvider.ANTHROPIC,
                kind=CredentialKind.OAUTH_SUBSCRIPTION,
                label="claude-code",
                secret=token,
                source="test",
                expires_at=expires_at,
            )
            async with sessions() as db, db.begin():
                assert await _backfill_expiry(db, found, user_id=ADMIN, salt=SALT)
            await handle.signal("wake")
            await asyncio.wait_for(polled.wait(), timeout=5)
            await asyncio.wait_for(handle.result(), timeout=5)
            events = (await handle.fetch_history()).events

    assert seen_expiries[0] is None and seen_expiries[1] is not None
    [deadline] = _timer_deadlines(events)
    assert abs((deadline - expires_at).total_seconds()) < 5
    async with sessions() as db:
        row = await db.get_one(TaskQaSession, session_id)
    assert row.execution is not None and set(jobs.cancelled) == {row.execution}


async def _live_sign_in_awaiting_its_expiry(
    sessions, store, status: str = "running"
) -> tuple[str, Discovered]:
    """A conversation in `status` on a Claude Code sign-in with no expiry, its workflow
    id, and the re-import that reads the sign-in's expiry."""
    from ge_worker.task_qa import task_qa_workflow_id

    token = "sk-ant-oat01-" + "A9x_Kd3" * 8
    session_id = await seed_conversation(
        sessions,
        store,
        provider=CredentialProvider.ANTHROPIC,
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        secret=token,
    )
    async with sessions() as db, db.begin():
        row = await db.get_one(TaskQaSession, session_id)
        row.status = status
        await db.flush()
        # Clear any look the `mark_look_at` trigger set, as its wake would.
        await db.execute(
            sa.update(TaskQaSession)
            .where(TaskQaSession.session_id == session_id)
            .values(look_at=None)
        )
    found = Discovered(
        provider=CredentialProvider.ANTHROPIC,
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        label="claude-code",
        secret=token,
        source="test",
        expires_at=datetime.now(UTC) + timedelta(hours=2),
    )
    return task_qa_workflow_id(session_id, row.generation), found


async def _signalled_by_next_wake_due(sessions) -> list[str]:
    """The workflows the dispatcher's next `wake_due` pass signals for `qa-test`."""
    from test_look_at import _Client

    client = _Client()
    await JobActivities(
        SimpleNamespace(sessionmaker=sessions, deployment="qa-test"),  # type: ignore[arg-type]
        client,
        SimpleNamespace(control_task_queue="qa-control"),  # type: ignore[arg-type]
        host_queue=None,
    ).wake_due()
    return client.signals


@pytest.mark.parametrize("status", ["starting", "running"])
async def test_an_expiry_backfilled_onto_a_live_conversation_wakes_it(
    sessions, store, monkeypatch, status
) -> None:
    """Backfilling a live conversation's sign-in expiry marks its `look_at` and asks a
    dispatcher wake on commit, so the next `wake_due` signals its Task QA workflow."""
    from ge_api.db import session as db_session

    workflow_id, found = await _live_sign_in_awaiting_its_expiry(
        sessions, store, status
    )
    asked = _asyncio.Event()

    async def wake_dispatcher() -> None:
        """Record the dispatcher wake the backfill's commit asks for."""
        asked.set()

    monkeypatch.setattr(db_session, "_waker", wake_dispatcher)
    async with sessions() as db, db.begin():
        assert await _backfill_expiry(db, found, user_id=ADMIN, salt=SALT)

    await _asyncio.wait_for(asked.wait(), timeout=5)
    assert await _signalled_by_next_wake_due(sessions) == [workflow_id]


async def test_credentials_import_marks_a_live_conversation_whose_expiry_it_fills(
    sessions, store, monkeypatch
) -> None:
    """`ge credentials import`, a process with no dispatcher waker, marks the live
    conversation whose expiry it backfills, so the next `wake_due` signals it."""
    import argparse

    from ge_api import cli as api_cli
    from ge_api.db import session as db_session
    from ge_api.services import credential_import

    workflow_id, found = await _live_sign_in_awaiting_its_expiry(sessions, store)

    @contextlib.asynccontextmanager
    async def scope() -> Any:
        """The CLI's commit-on-success session, on the test database."""
        async with sessions() as db, db.begin():
            yield db

    secrets = SimpleNamespace(default_user_id=ADMIN, fingerprint_salt=SALT)
    monkeypatch.setattr(db_session, "_waker", None)
    settings = SimpleNamespace(secrets=secrets)
    monkeypatch.setattr(api_cli, "get_settings", lambda: settings)
    monkeypatch.setattr(api_cli, "build_secret_store", lambda _settings: store)
    monkeypatch.setattr(api_cli, "session_scope", scope)
    monkeypatch.setattr(credential_import, "discover", lambda **_: [found])

    imported = argparse.Namespace(as_user=None, include_env=False, dry_run=False)
    assert await api_cli._run_credentials_import(imported) == 0
    assert await _signalled_by_next_wake_due(sessions) == [workflow_id]


async def test_a_backfill_committed_between_a_wakes_signal_and_clear_keeps_its_look(
    sessions, store, monkeypatch
) -> None:
    """A backfill that commits after the dispatcher signals a pending look but before it
    clears that look still leaves a look, which the next `wake_due` delivers."""
    from ge_api.db import session as db_session

    workflow_id, found = await _live_sign_in_awaiting_its_expiry(sessions, store)
    async with sessions() as db, db.begin():
        # The pending look the `mark_look_at` trigger leaves on a status move.
        await db.execute(sa.update(TaskQaSession).values(look_at=sa.func.now()))
    monkeypatch.setattr(db_session, "_waker", None)
    real_signal = JobActivities._signal

    async def signal_then_backfill(self, rows, *args: Any) -> Any:
        """Deliver the pending look, then commit the backfill before the clear."""
        delivered = await real_signal(self, rows, *args)
        if rows:
            async with sessions() as db, db.begin():
                assert await _backfill_expiry(db, found, user_id=ADMIN, salt=SALT)
        return delivered

    monkeypatch.setattr(JobActivities, "_signal", signal_then_backfill)
    assert await _signalled_by_next_wake_due(sessions) == [workflow_id]
    monkeypatch.setattr(JobActivities, "_signal", real_signal)
    assert await _signalled_by_next_wake_due(sessions) == [workflow_id]


async def test_a_worker_clock_behind_the_deadline_revokes_without_a_zero_second_timer(
    sessions, store, tmp_path
) -> None:
    """When the worker clock lags `workflow_now` at deadline fire, `poll` still revokes
    immediately, and an unchanged past `expires_at` never arms a zero-second timer."""
    import asyncio

    from temporalio import activity
    from temporalio.testing import WorkflowEnvironment
    from temporalio.worker import UnsandboxedWorkflowRunner, Worker

    from ge_core.adapters.cloud_run_jobs import ExecutionState
    from ge_worker.plugin_runs import Seen
    from ge_worker.workflows.task_qa import TaskQaWorkflow

    session_id, _, expires_at = await _seed_expiring_conversation(
        sessions, store, hours=3.0
    )
    async with sessions() as db, db.begin():
        row = await db.get_one(TaskQaSession, session_id)
        row.status, row.execution = "running", EXECUTION
    jobs, secrets = FakeJobs(), FakeSecrets()
    activities = TaskQaActivities(
        await _keyed_deps(sessions, store, tmp_path, session_id, jobs, secrets),
        None,  # type: ignore[arg-type]
        "qa-test-q",
        "qa-test",
        "https://api.example.test",
        sessions,
    )
    seen = await activities.poll(str(session_id), 1, EXECUTION, expires_at.isoformat())
    assert seen.state is ExecutionState.CANCELLED
    assert jobs.cancelled == [EXECUTION]

    second_poll = asyncio.Event()
    calls = 0

    async with await WorkflowEnvironment.start_time_skipping() as env:
        queue = f"task-qa-no-zero-{uuid4()}"
        target = datetime.now(UTC) + timedelta(minutes=10)

        @activity.defn(name="task_qa_launch")
        async def launch(_sid: str, _gen: int) -> str:
            """Start a stubbed execution."""
            return "execution"

        @activity.defn(name="task_qa_poll")
        async def stubborn_poll(
            _sid: str, _gen: int, _exec: str, _now: str | None = None
        ) -> Seen:
            """Return an unchanged `expires_at` twice so re-arming would spin at 0 s."""
            nonlocal calls
            calls += 1
            if calls == 2:
                second_poll.set()
            if calls >= 3:
                return Seen(state=ExecutionState.SUCCEEDED)
            return Seen(state=ExecutionState.RUNNING, expires_at=target)

        @activity.defn(name="task_qa_finish")
        async def finish(_sid: str, _gen: int, _exec: str, _err: str) -> None:
            """No-op retirement."""

        @activity.defn(name="task_qa_release_gateway")
        async def release(_sid: str, _gen: int) -> None:
            """No-op gateway release."""

        async with Worker(
            env.client,
            task_queue=queue,
            workflows=[TaskQaWorkflow],
            activities=[launch, stubborn_poll, finish, release],
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            handle = await env.client.start_workflow(
                TaskQaWorkflow.run,
                args=["session", 1],
                id=f"task-qa/{uuid4()}/1",
                task_queue=queue,
            )
            await env.sleep(timedelta(minutes=15))
            await asyncio.wait_for(second_poll.wait(), timeout=5)
            await env.sleep(timedelta(minutes=15))
            assert calls == 2
            await handle.signal("wake")
            await asyncio.wait_for(handle.result(), timeout=5)
            events = (await handle.fetch_history()).events

    timers = _timer_durations(events)
    assert len(timers) == 1 and timers[0] > 0


async def test_a_refreshable_sign_in_past_its_expiry_arms_no_deadline(
    sessions, store, tmp_path
) -> None:
    """A Codex sign-in, which each launch refreshes, returns `Seen.expires_at` None,
    arms no timer, and a look past its `expires_at` keeps the session running."""
    import asyncio

    from temporalio import activity
    from temporalio.testing import WorkflowEnvironment
    from temporalio.worker import UnsandboxedWorkflowRunner, Worker

    from ge_core.adapters.cloud_run_jobs import ExecutionState
    from ge_worker.workflows.task_qa import TaskQaWorkflow

    session_id = await seed_conversation(
        sessions,
        store,
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        secret=_codex_auth("rt-refreshable"),
    )
    async with sessions() as db, db.begin():
        await db.execute(
            sa.update(UserCredential).values(
                expires_at=datetime.now(UTC) + timedelta(hours=3)
            )
        )
    jobs, secrets = FakeJobs(), FakeSecrets()
    looked = asyncio.Event()
    seen_expiries: list[datetime | None] = []

    async with await WorkflowEnvironment.start_time_skipping() as env:
        queue = f"task-qa-refreshable-{uuid4()}"
        real = TaskQaActivities(
            _deps(sessions, store, tmp_path, jobs, secrets),
            env.client,
            queue,
            "qa-test",
            "https://api.example.test",
            sessions,
        )

        @activity.defn(name="task_qa_poll")
        async def poll(
            sid: str, gen: int, execution: str, workflow_now: str | None = None
        ):  # noqa: ANN202
            """Delegate to real `poll` and record each returned `expires_at`."""
            seen = (
                await real.poll(sid, gen, execution)
                if workflow_now is None
                else await real.poll(sid, gen, execution, workflow_now)
            )
            seen_expiries.append(seen.expires_at)
            looked.set()
            return seen

        async with Worker(
            env.client,
            task_queue=queue,
            workflows=[TaskQaWorkflow],
            activities=[real.launch, poll, real.finish, real.release_gateway],
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            handle = await env.client.start_workflow(
                TaskQaWorkflow.run,
                args=[str(session_id), 1],
                id=f"task-qa/{session_id}/1",
                task_queue=queue,
            )
            await asyncio.wait_for(looked.wait(), timeout=5)
            looked.clear()
            await env.sleep(timedelta(hours=4))
            await handle.signal("wake")
            await asyncio.wait_for(looked.wait(), timeout=5)
            assert seen_expiries == [None, None] and jobs.cancelled == []
            jobs.state = ExecutionState.SUCCEEDED
            await handle.signal("wake")
            await asyncio.wait_for(handle.result(), timeout=5)
            events = (await handle.fetch_history()).events

    assert _timer_durations(events) == []


async def test_the_start_pass_wakes_no_session_on_a_refreshable_sign_in(
    sessions, store
) -> None:
    """The deploy start pass skips a live session on a Codex sign-in, whose expiry arms
    no deadline, so it neither marks `look_at` nor wakes the workflow."""
    from ge_worker.task_qa import _wake_expiring_sessions_once

    session_id = await seed_conversation(
        sessions,
        store,
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        secret=_codex_auth("rt-refreshable"),
    )
    async with sessions() as db, db.begin():
        await db.execute(
            sa.update(UserCredential).values(
                expires_at=datetime.now(UTC) + timedelta(hours=3)
            )
        )
        await db.execute(sa.update(TaskQaSession).values(status="running"))
    async with sessions() as db, db.begin():
        await db.execute(sa.update(TaskQaSession).values(look_at=None))
    woken: list[list[UUID]] = []

    async def wake(ids: list[UUID]) -> int:
        """Record the woken session IDs."""
        woken.append(ids)
        return len(ids)

    await _wake_expiring_sessions_once(sessions, "qa-test", wake)

    assert woken == []
    async with sessions() as db:
        row = await db.get_one(TaskQaSession, session_id)
    assert row.look_at is None


@_workflow.defn(name="TaskQaWorkflow", sandboxed=False)
class _PreExpiryTaskQaWorkflow:
    """`TaskQaWorkflow` before `CREDENTIAL_EXPIRY`, holding an untimed wait."""

    def __init__(self) -> None:
        """No wake has arrived yet."""
        self._woken = False

    @_workflow.signal
    def wake(self) -> None:
        """The session's execution ended."""
        self._woken = True

    @_workflow.run
    async def run(self, session_id: str, generation: int) -> None:
        """Launch once, wait untimed, and retire on exit."""
        execution, error = "", ""
        _workflow.deprecate_patch(_TIMERLESS_WAITS)
        try:
            execution = await _workflow.execute_activity(
                "task_qa_launch",
                args=[session_id, generation],
                start_to_close_timeout=timedelta(minutes=5),
                retry_policy=_ONE_ATTEMPT,
                result_type=str,
            )
            if not execution:
                return
            while True:
                self._woken = False
                seen = await _workflow.execute_activity(
                    "task_qa_poll",
                    args=[session_id, generation, execution],
                    start_to_close_timeout=timedelta(minutes=2),
                    schedule_to_close_timeout=timedelta(minutes=10),
                    result_type=_Seen,
                )
                if seen.state is not _ExecutionState.RUNNING:
                    if seen.state is not _ExecutionState.SUCCEEDED:
                        error = seen.message or "Conversation runtime failed"
                    return
                await _workflow.wait_condition(lambda: self._woken)
        except _asyncio.CancelledError:
            error = "Conversation workflow cancelled"
            raise
        except Exception as exc:
            error = str(getattr(exc, "cause", None) or exc)
        finally:
            await _workflow.execute_activity(
                "task_qa_finish",
                args=[session_id, generation, execution, error],
                start_to_close_timeout=timedelta(minutes=5),
            )
            if _workflow.patched(_RELEASE_GATEWAY):
                await _workflow.execute_activity(
                    "task_qa_release_gateway",
                    args=[session_id, generation],
                    start_to_close_timeout=timedelta(minutes=5),
                    retry_policy=_STEP_RETRY,
                )


async def test_a_session_running_before_deploy_adopts_the_expiry_deadline_on_startup_wake(  # noqa: E501
    sessions, store, tmp_path
) -> None:
    """A pre-deploy `TaskQaWorkflow` waiting with no timer receives `wake` from
    `wake_expiring_sessions_beside` at worker start and adopts the expiry deadline."""
    import asyncio

    from temporalio import activity
    from temporalio.testing import WorkflowEnvironment
    from temporalio.worker import UnsandboxedWorkflowRunner, Worker

    from ge_api.db import background
    from ge_core.config import TemporalSettings
    from ge_worker.task_qa import wake_expiring_sessions_beside
    from ge_worker.workflows.task_qa import TaskQaWorkflow

    session_id, _, _ = await _seed_expiring_conversation(sessions, store, hours=3.0)
    jobs, secrets = FakeJobs(), FakeSecrets()
    deps = await _keyed_deps(sessions, store, tmp_path, session_id, jobs, secrets)
    poll_events = [asyncio.Event(), asyncio.Event()]
    polls = 0

    async with await WorkflowEnvironment.start_time_skipping() as env:
        queue = f"task-qa-adopt-{uuid4()}"
        real = TaskQaActivities(
            deps,
            env.client,
            queue,
            "qa-test",
            "https://api.example.test",
            sessions,
        )

        @activity.defn(name="task_qa_poll")
        async def poll(
            sid: str, gen: int, execution: str, workflow_now: str | None = None
        ):  # noqa: ANN202
            """Delegate to real `poll` and signal each completed look."""
            nonlocal polls
            seen = (
                await real.poll(sid, gen, execution)
                if workflow_now is None
                else await real.poll(sid, gen, execution, workflow_now)
            )
            if polls < len(poll_events):
                poll_events[polls].set()
            polls += 1
            return seen

        async with Worker(
            env.client,
            task_queue=queue,
            activities=[real.launch, poll, real.finish, real.release_gateway],
        ):
            async with Worker(
                env.client,
                task_queue=queue,
                workflows=[_PreExpiryTaskQaWorkflow],
                workflow_runner=UnsandboxedWorkflowRunner(),
                max_cached_workflows=0,
            ):
                handle = await env.client.start_workflow(
                    "TaskQaWorkflow",
                    args=[str(session_id), 1],
                    id=f"task-qa/{session_id}/1",
                    task_queue=queue,
                )
                await asyncio.wait_for(poll_events[0].wait(), timeout=5)
                async with sessions() as db, db.begin():
                    row = await db.get_one(TaskQaSession, session_id)
                    row.status = "running"

            service: Any = JobService.__new__(JobService)
            service._sessionmaker = sessions
            service._services = SimpleNamespace(
                settings=SimpleNamespace(deployment="qa-test")
            )
            job_activities = JobActivities(
                service,
                env.client,
                TemporalSettings(control_task_queue=queue),
                host_queue=None,
            )
            try:
                async with Worker(
                    env.client,
                    task_queue=queue,
                    workflows=[TaskQaWorkflow],
                    workflow_runner=UnsandboxedWorkflowRunner(),
                    max_cached_workflows=0,
                ):
                    wake_expiring_sessions_beside(service, job_activities.wake_task_qa)
                    await asyncio.wait_for(poll_events[1].wait(), timeout=5)
                    assert jobs.cancelled == []
                    # Review: "replay keeps the untimed wait" does not hold. The patch
                    # id names each wait (`CREDENTIAL_EXPIRY/<n>`), so the wait after
                    # this wake is past the recorded history and arms the deadline.
                    await asyncio.wait_for(handle.result(), timeout=5)
            finally:
                await background.stop_beside()

    async with sessions() as db:
        row = await db.get_one(TaskQaSession, session_id)
    assert row.execution is not None and set(jobs.cancelled) == {row.execution}


async def test_a_run_waiting_before_the_expiry_deadline_patch_replays(
    monkeypatch,
) -> None:
    """A pre-patch history whose poll carried `expires_at` fails without `patched` and
    replays with no timer under `TaskQaWorkflow`."""
    from pathlib import Path

    from temporalio.client import WorkflowHistory
    from temporalio.worker import Replayer, UnsandboxedWorkflowRunner
    from temporalio.workflow import NondeterminismError

    from ge_worker.workflows import task_qa

    recorded = (
        Path(__file__).parent / "data" / "task_qa_before_expiry_deadline_history.json"
    )
    history = WorkflowHistory.from_json("task-qa", recorded.read_text())
    await Replayer(workflows=[task_qa.TaskQaWorkflow]).replay_workflow(history)
    real_patched = task_qa.workflow.patched
    monkeypatch.setattr(
        task_qa.workflow,
        "patched",
        lambda pid: (
            True if pid.startswith(task_qa.CREDENTIAL_EXPIRY) else real_patched(pid)
        ),
    )
    with pytest.raises(NondeterminismError):
        await Replayer(
            workflows=[task_qa.TaskQaWorkflow],
            workflow_runner=UnsandboxedWorkflowRunner(),
        ).replay_workflow(history)


async def test_a_non_expiring_api_key_conversation_schedules_zero_timers(
    sessions, store, tmp_path
) -> None:
    """An `API_KEY` conversation sets `Seen.expires_at` None and arms zero timers."""
    import asyncio

    from temporalio import activity
    from temporalio.testing import WorkflowEnvironment
    from temporalio.worker import UnsandboxedWorkflowRunner, Worker

    from ge_core.adapters.cloud_run_jobs import ExecutionState
    from ge_worker.workflows.task_qa import TaskQaWorkflow

    session_id = await seed_conversation(sessions, store)
    async with sessions() as db:
        analysis_id = await db.scalar(sa.select(Analysis.analysis_id))
    gateway, jobs, secrets = FakeGateway(), FakeJobs(), FakeSecrets()
    await _route(sessions, analysis_id, gateway, run_id=session_id)
    deps = dataclasses.replace(
        _deps(sessions, store, tmp_path, jobs, secrets),
        gateway=gateway,
        byok_enabled=True,
    )
    first_poll = asyncio.Event()
    seen_expiries: list[datetime | None] = []

    async with await WorkflowEnvironment.start_time_skipping() as env:
        queue = f"task-qa-apikey-{uuid4()}"
        real = TaskQaActivities(
            deps, env.client, queue, "qa-test", "https://api.example.test", sessions
        )

        @activity.defn(name="task_qa_poll")
        async def poll(
            sid: str, gen: int, execution: str, workflow_now: str | None = None
        ):  # noqa: ANN202
            """Delegate to real `poll` and record each returned `expires_at`."""
            seen = (
                await real.poll(sid, gen, execution)
                if workflow_now is None
                else await real.poll(sid, gen, execution, workflow_now)
            )
            seen_expiries.append(seen.expires_at)
            first_poll.set()
            return seen

        async with Worker(
            env.client,
            task_queue=queue,
            workflows=[TaskQaWorkflow],
            activities=[real.launch, poll, real.finish, real.release_gateway],
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            handle = await env.client.start_workflow(
                TaskQaWorkflow.run,
                args=[str(session_id), 1],
                id=f"task-qa/{session_id}/1",
                task_queue=queue,
            )
            await asyncio.wait_for(first_poll.wait(), timeout=5)
            await env.sleep(timedelta(hours=3))
            assert len(seen_expiries) == 1 and seen_expiries[0] is None
            jobs.state = ExecutionState.SUCCEEDED
            await handle.signal("wake")
            await asyncio.wait_for(handle.result(), timeout=5)
            events = (await handle.fetch_history()).events

    assert _timer_durations(events) == []


async def test_wake_expiring_sessions_beside_retries_a_failed_start_pass(
    sessions, store, monkeypatch
) -> None:
    """A transient failure in `wake_expiring_sessions_beside` arms `retry_beside` and
    marks and wakes the live expiring session on the retry."""
    import asyncio

    from ge_api.db import background
    from ge_worker.task_qa import wake_expiring_sessions_beside

    monkeypatch.setattr(background, "FIRST_RETRY_WAIT", 0.05)
    session_id, _, _ = await _seed_expiring_conversation(sessions, store, hours=3.0)
    async with sessions() as db, db.begin():
        row = await db.get_one(TaskQaSession, session_id)
        row.status = "running"
    async with sessions() as db, db.begin():
        await db.execute(sa.update(TaskQaSession).values(look_at=None))

    attempts = 0
    woken_calls: list[tuple[list[UUID], Any]] = []
    retried = asyncio.Event()

    @contextlib.asynccontextmanager
    async def flaky_sessions():  # noqa: ANN202
        """Fail the first DB read so `wake_expiring_sessions_beside` schedules retry."""
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("db unavailable at start")
        async with sessions() as db:
            yield db

    async def wake(ids: list[UUID]) -> int:
        """Record the woken session IDs and signal completion."""
        woken_calls.append(ids)
        retried.set()
        return len(ids)

    service = SimpleNamespace(sessionmaker=flaky_sessions, deployment="qa-test")
    try:
        wake_expiring_sessions_beside(service, wake)
        await asyncio.wait_for(retried.wait(), timeout=5)
    finally:
        await background.stop_beside()

    assert attempts >= 2
    assert woken_calls == [[session_id]]
    async with sessions() as db:
        row = await db.get_one(TaskQaSession, session_id)
    assert row.look_at is not None


async def test_a_start_pass_wake_that_is_not_delivered_reaches_the_next_wake_due(
    sessions, store
) -> None:
    """A failed signal makes the start pass's wake return 0 with `look_at` committed;
    the dispatcher's next `wake_due` pass delivers that wake and clears the look."""
    from test_look_at import _Client

    from ge_worker.task_qa import _wake_expiring_sessions_once, task_qa_workflow_id

    session_id, _, _ = await _seed_expiring_conversation(sessions, store, hours=3.0)
    async with sessions() as db, db.begin():
        row = await db.get_one(TaskQaSession, session_id)
        row.status, row.look_at = "running", None
    workflow_id = task_qa_workflow_id(session_id, row.generation)
    client = _Client()
    client.failures[workflow_id] = 1
    job_activities = JobActivities(
        SimpleNamespace(sessionmaker=sessions, deployment="qa-test"),  # type: ignore[arg-type]
        client,  # type: ignore[arg-type]
        SimpleNamespace(control_task_queue="qa-control"),  # type: ignore[arg-type]
        host_queue=None,
    )

    await _wake_expiring_sessions_once(sessions, "qa-test", job_activities.wake_task_qa)
    async with sessions() as db:
        assert (await db.get_one(TaskQaSession, session_id)).look_at is not None
    assert client.signals == [] and client.failures[workflow_id] == 0

    await job_activities.wake_due()
    assert client.signals == [workflow_id]
    async with sessions() as db:
        assert (await db.get_one(TaskQaSession, session_id)).look_at is None
