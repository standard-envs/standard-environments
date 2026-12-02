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
    from look_at_support import _Client

    client = _Client()
    await JobActivities(
        SimpleNamespace(sessionmaker=sessions, deployment="qa-test"),  # type: ignore[arg-type]
        client,
        SimpleNamespace(control_task_queue="qa-control"),  # type: ignore[arg-type]
        host_queue=None,
    ).wake_due()
    return client.signals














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






