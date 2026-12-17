"""Conversation generations are isolated from other workers and container leases."""

import asyncio
import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from temporalio.activity import ActivityCancellationDetails
from temporalio.exceptions import ActivityError, ApplicationError
from test_plugin_run_activities import LAUNCH_CANCELS, LeakedJobs, RefusingJobs
from test_plugin_run_activities import store as store

from ge_api.db.tables import (
    ComputeUsageAttempt,
    User,
    UserCredential,
)
from ge_api.db.tables.task_qa import TaskQaSession
from ge_core.adapters.cloud_run_jobs import CloudRunJobError
from ge_core.models.credential import CredentialKind, CredentialProvider
from ge_core.ports.secrets import SecretNotFound
from ge_worker.activities import JOBS, PLUGIN_RUNS, TASK_QA, JobActivities
from ge_worker.metering import task_qa_attempt_key
from ge_worker.plugin_runs import STARTED_CANCELLED
from ge_worker.task_qa import TaskQaActivities

EXECUTION = (
    "projects/general-envs-poc-20260824/locations/us-east1/jobs/ge-plugin-run"
    "/executions/ge-plugin-run-8kjlc"
)


async def _revoke(sessions, what: str) -> None:
    """Suspend one account, or revoke the credential both rows run on."""
    async with sessions() as db, db.begin():
        if what == "credential":
            await db.execute(
                sa.update(UserCredential).values(revoked_at=datetime.now(UTC))
            )
        else:
            await db.execute(
                sa.update(User).where(User.user_id == what).values(is_active=False)
            )


PROVIDER = "oidc:https://api.workos.com/:client_test"


#: A shipped plugin with roles after the first, whose launch writes a pick and a route.
MULTI_ROLE_PLUGIN, LATER_ROLE = "alert-triage", "executor"


@pytest.fixture(autouse=True)
def _this_stack(monkeypatch) -> None:  # noqa: ANN001
    """Name this module's stack `qa-test`, the deployment its rows are stamped with."""
    monkeypatch.setattr(
        "ge_api.db.base.get_settings", lambda: SimpleNamespace(deployment="qa-test")
    )


async def test_the_sweep_wakes_lost_access_before_it_reads_held_rows() -> None:
    """A failed held-row read cannot hold back a revocation or a local exit; each table
    gets its own wake."""
    run, conversation, local = uuid4(), uuid4(), uuid4()
    calls: list[Any] = []
    activities: Any = JobActivities.__new__(JobActivities)
    activities._service = SimpleNamespace(
        mark_revoked_runs=AsyncMock(return_value=([run], [conversation])),
        mark_exited_supervisors=AsyncMock(return_value=[local]),
        held_heads=AsyncMock(side_effect=ConnectionError("database down")),
    )

    async def wake(ids: list[Any], table: Any = JOBS, *, source: str = "event") -> int:
        """Record each table's wake."""
        calls.append((ids, table))
        return len(ids)

    activities.wake = wake
    activities.wake_deleted_rows = AsyncMock(return_value=0)
    with pytest.raises(ConnectionError):
        await activities.sweep_batch_status()
    assert calls == [([run], PLUGIN_RUNS), ([conversation], TASK_QA), ([local], JOBS)]


async def test_workflow_always_retires_generation(monkeypatch):
    """Empty launches, failed polls and drained launches all run durable cleanup; a
    drain's bare reason and the handle its error carries reach finish (STA-457)."""
    from unittest.mock import AsyncMock

    from ge_core.adapters.cloud_run_jobs import ExecutionState
    from ge_worker.plugin_runs import STARTED_FAILURE, Seen
    from ge_worker.workflows import task_qa

    def failed(cause: ApplicationError) -> ActivityError:
        """The workflow's view of a launch that raised *cause*."""
        error = ActivityError(
            "Activity task failed",
            scheduled_event_id=5,
            started_event_id=6,
            identity="worker",
            activity_type="task_qa_launch",
            activity_id="1",
            retry_state=None,
        )
        error.__cause__ = cause
        return error

    reason = "launch cancelled (worker shutdown); cancellation failed: 503"
    drained = failed(ApplicationError(reason, non_retryable=True))
    started = failed(
        ApplicationError(reason, "execution", type=STARTED_FAILURE, non_retryable=True)
    )
    for results, execution, error in [
        (["", None, None], "", ""),
        ([drained, None, None], "", reason),
        ([started, None, None], "execution", reason),
        (
            [
                "execution",
                Seen(state=ExecutionState.FAILED, message="lost"),
                None,
                None,
            ],
            "execution",
            "lost",
        ),
    ]:
        execute = AsyncMock(side_effect=results)
        monkeypatch.setattr(task_qa.workflow, "execute_activity", execute)
        monkeypatch.setattr(task_qa.workflow, "deprecate_patch", lambda _patch: None)
        monkeypatch.setattr(task_qa.workflow, "patched", lambda _patch: True)
        monkeypatch.setattr(task_qa.workflow, "now", lambda: datetime.now(UTC))
        await task_qa.TaskQaWorkflow().run("session", 1)
        finish, release = execute.call_args_list[-2:]
        assert finish.args == ("task_qa_finish",)
        assert finish.kwargs["args"] == ["session", 1, execution, error]
        assert release.args == ("task_qa_release_gateway",)
        assert release.kwargs["args"] == ["session", 1]


async def test_a_generation_finished_before_the_release_step_skips_it(monkeypatch):
    """A history recorded without the marker replays finish as its last step."""
    from unittest.mock import AsyncMock

    from ge_worker.workflows import task_qa

    execute = AsyncMock(side_effect=["", None])
    monkeypatch.setattr(task_qa.workflow, "execute_activity", execute)
    monkeypatch.setattr(task_qa.workflow, "deprecate_patch", lambda _patch: None)
    monkeypatch.setattr(task_qa.workflow, "patched", lambda _patch: False)
    await task_qa.TaskQaWorkflow().run("session", 1)
    assert [call.args for call in execute.call_args_list] == [
        ("task_qa_launch",),
        ("task_qa_finish",),
    ]


async def test_finish_without_a_handle_stops_the_launch_its_generation_marks() -> None:
    """STA-456: a worker that died after `:run` left no handle on the session; finish
    finds the execution by its generation's open attempt, stops it, and closes it."""
    session_id, started = "00000000-0000-0000-0000-0000000004a7", datetime.now(UTC)
    key = task_qa_attempt_key(session_id, 2)
    attempt = ComputeUsageAttempt(
        attempt_key=key,
        subject_kind="task_qa_session",
        subject_id=session_id,
        started_at=started,
    )
    row = TaskQaSession(
        session_id=UUID(session_id),
        deployment="qa-test",
        generation=2,
        execution=None,
        status="starting",
    )
    jobs = LeakedJobs(key, EXECUTION)
    db = AsyncMock(spec=AsyncSession)

    @asynccontextmanager
    async def sessions():  # noqa: ANN202
        """The mocked session holding the generation's row."""
        yield db

    db.begin = MagicMock(side_effect=lambda: sessions())
    db.get.return_value = row
    db.scalars.return_value = MagicMock(all=MagicMock(return_value=[attempt]))
    deps = SimpleNamespace(sessions=sessions, jobs=jobs, secrets=AsyncMock())
    activities = TaskQaActivities(deps, AsyncMock(), "q", "qa-test", "", sessions)  # type: ignore[arg-type]
    with (
        patch.object(TaskQaActivities, "publish_rotation", AsyncMock()),
        patch.object(TaskQaActivities, "_fail", AsyncMock()),
        patch.object(TaskQaActivities, "_release_gateway", AsyncMock()),
        patch("ge_worker.task_qa.close_cloud_run", new=AsyncMock()) as close,
    ):
        await activities.finish(session_id, 2, "", "launch lost")

    assert jobs.cancelled == [EXECUTION]
    close.assert_awaited_once()
    assert close.await_args.args[2:] == (key, EXECUTION)
    assert jobs.asked == [key]
    # STA-456 review: the lookup itself is narrowed to this generation's key.
    lookup = db.scalars.await_args.args[0].compile(
        compile_kwargs={"literal_binds": True}
    )
    assert f"compute_usage_attempts.attempt_key = '{key}'" in str(lookup)


async def test_a_refused_lookup_still_fails_the_generation_and_deletes_its_secret() -> (
    None
):
    """STA-456 review: a lane refusing the lost-launch lookup leaves nothing to stop;
    finish still fails the generation, closes its attempt and deletes its secret."""
    session_id = "00000000-0000-0000-0000-0000000004a8"
    key = task_qa_attempt_key(session_id, 2)
    attempt = ComputeUsageAttempt(
        attempt_key=key,
        subject_kind="task_qa_session",
        subject_id=session_id,
        started_at=datetime.now(UTC),
    )
    row = TaskQaSession(
        session_id=UUID(session_id),
        deployment="qa-test",
        generation=2,
        execution=None,
        status="starting",
    )
    jobs = RefusingJobs()
    db = AsyncMock(spec=AsyncSession)

    @asynccontextmanager
    async def sessions():  # noqa: ANN202
        """The mocked session holding the generation's row."""
        yield db

    db.begin = MagicMock(side_effect=lambda: sessions())
    db.get.return_value = row
    db.scalars.return_value = MagicMock(all=MagicMock(return_value=[attempt]))
    deps = SimpleNamespace(sessions=sessions, jobs=jobs, secrets=AsyncMock())
    activities = TaskQaActivities(deps, AsyncMock(), "q", "qa-test", "", sessions)  # type: ignore[arg-type]
    with (
        patch.object(TaskQaActivities, "publish_rotation", AsyncMock()),
        patch.object(TaskQaActivities, "_fail", AsyncMock()) as fail,
        patch.object(TaskQaActivities, "_release_gateway", AsyncMock()),
        patch("ge_worker.task_qa.close_cloud_run", new=AsyncMock()) as close,
    ):
        await activities.finish(session_id, 2, "", "launch lost")

    assert jobs.asked == [key]
    assert jobs.cancelled == []
    assert fail.await_args.args[-1] == "launch lost"
    assert close.await_args.args[2:] == (key, "")
    deps.secrets.delete_secret.assert_awaited_once_with(f"ge-task-qa-{session_id}-2")


class _FakeQa:
    """The workflow's four activities, with the states each poll sees in order."""

    def __init__(self, *states, release_refusals: int = 0) -> None:  # noqa: ANN002
        """The states each poll sees, in order; the first *release_refusals* releases
        fail as a gateway outage would."""
        from temporalio import activity

        self.states, self.calls = list(states), []
        self.release_refusals = release_refusals
        self.released: list[tuple[str, int]] = []
        self.finishes_seen_at_release: list[int] = []

        @activity.defn(name="task_qa_launch")
        async def launch(session_id: str, generation: int) -> str:
            """The started execution."""
            self.calls.append("launch")
            return "execution"

        @activity.defn(name="task_qa_poll")
        async def poll(
            session_id: str,
            generation: int,
            execution: str,
            workflow_now: str | None = None,
        ):  # noqa: ANN202
            """The next state."""
            from ge_worker.plugin_runs import Seen

            self.calls.append("poll")
            return Seen(state=self.states.pop(0), message="exit 1")

        @activity.defn(name="task_qa_finish")
        async def finish(
            session_id: str, generation: int, execution: str, error: str
        ) -> None:
            """Record how the generation is retired."""
            self.calls.append(f"finish:{error}")

        @activity.defn(name="task_qa_release_gateway")
        async def release_gateway(session_id: str, generation: int) -> None:
            """Record the release and the finishes before it; refuse while told to."""
            self.finishes_seen_at_release.append(
                sum(1 for call in self.calls if call.startswith("finish"))
            )
            if self.release_refusals:
                self.release_refusals -= 1
                raise RuntimeError("gateway unavailable")
            self.released.append((session_id, generation))

        self.activities = [launch, poll, finish, release_gateway]


async def test_task_qa_follows_its_execution_on_wakes_with_no_timer() -> None:
    """R8, R15: with the execution running the workflow holds no timer; each `wake`
    (the execution-ended event) buys one look, and the generation is retired."""

    from temporalio.testing import WorkflowEnvironment
    from temporalio.worker import Worker

    from ge_core.adapters.cloud_run_jobs import ExecutionState
    from ge_worker.workflows.task_qa import TaskQaWorkflow

    fake = _FakeQa(
        ExecutionState.RUNNING, ExecutionState.RUNNING, ExecutionState.SUCCEEDED
    )
    async with await WorkflowEnvironment.start_time_skipping() as env:
        queue = f"task-qa-test-{uuid4()}"
        async with Worker(
            env.client,
            task_queue=queue,
            workflows=[TaskQaWorkflow],
            activities=fake.activities,
        ):
            handle = await env.client.start_workflow(
                TaskQaWorkflow.run,
                args=["session", 2],
                id=f"task-qa/{uuid4()}/2",
                task_queue=queue,
            )
            while fake.calls.count("poll") < 1:
                await asyncio.sleep(0.02)
            await env.sleep(timedelta(hours=3))
            assert fake.calls.count("poll") == 1
            await handle.signal("wake")
            while fake.calls.count("poll") < 2:
                await asyncio.sleep(0.02)
            await env.sleep(timedelta(hours=3))
            assert fake.calls.count("poll") == 2
            await handle.signal("wake")
            await handle.result()
            events = (await handle.fetch_history()).events

    assert fake.calls == ["launch", "poll", "poll", "poll", "finish:"]
    assert not any(e.HasField("timer_started_event_attributes") for e in events)


async def test_a_refused_gateway_release_is_retried_without_finishing_again() -> None:
    """A refused key release repeats alone after finish: the generation retires once,
    and the release lands on its second try."""
    from temporalio.testing import WorkflowEnvironment
    from temporalio.worker import Worker

    from ge_core.adapters.cloud_run_jobs import ExecutionState
    from ge_worker.workflows.task_qa import TaskQaWorkflow

    fake = _FakeQa(ExecutionState.SUCCEEDED, release_refusals=1)
    async with await WorkflowEnvironment.start_time_skipping() as env:
        queue = f"task-qa-test-{uuid4()}"
        async with Worker(
            env.client,
            task_queue=queue,
            workflows=[TaskQaWorkflow],
            activities=fake.activities,
        ):
            handle = await env.client.start_workflow(
                TaskQaWorkflow.run,
                args=["session", 2],
                id=f"task-qa/{uuid4()}/2",
                task_queue=queue,
            )
            await handle.result()

    assert fake.calls.count("finish:") == 1
    assert fake.finishes_seen_at_release == [1, 1]
    assert fake.released == [("session", 2)]


async def test_task_qa_reports_a_failed_execution_after_one_wake() -> None:
    """A wake after the execution failed ends the workflow with its message."""

    from temporalio.testing import WorkflowEnvironment
    from temporalio.worker import Worker

    from ge_core.adapters.cloud_run_jobs import ExecutionState
    from ge_worker.workflows.task_qa import TaskQaWorkflow

    fake = _FakeQa(ExecutionState.RUNNING, ExecutionState.FAILED)
    async with await WorkflowEnvironment.start_time_skipping() as env:
        queue = f"task-qa-test-{uuid4()}"
        async with Worker(
            env.client,
            task_queue=queue,
            workflows=[TaskQaWorkflow],
            activities=fake.activities,
        ):
            handle = await env.client.start_workflow(
                TaskQaWorkflow.run,
                args=["session", 2],
                id=f"task-qa/{uuid4()}/2",
                task_queue=queue,
            )
            while fake.calls.count("poll") < 1:
                await asyncio.sleep(0.02)
            await handle.signal("wake")
            await handle.result()

    assert fake.calls[-1] == "finish:exit 1"


async def _cancelled_after_run(
    details: ActivityCancellationDetails | None,
    stop: BaseException | None = None,
    write: BaseException | None = None,
    store: MagicMock | None = None,
    secrets: MagicMock | None = None,
    organization: UUID | None = None,
    recorder: MagicMock | None = None,
) -> BaseException:
    """What Task QA's launch raises when its handle write after `:run` raises *write* (a
    cancel with *details* by default) and the always-tried stop raises *stop*."""
    from ge_worker import task_qa

    session_id = str(uuid4())
    row = TaskQaSession(
        session_id=UUID(session_id), owner_id="u1", plugin="task-qa",
        plugin_version="1.0.0", skill_text="", agent="codex", model="gpt-6",
        effort=None, credential_id=uuid4(), deployment="dev", status="starting",
        generation=2, token_totals={}, organization_id=organization,
    )  # fmt: skip
    credential = SimpleNamespace(
        provider=CredentialProvider.ANTHROPIC, kind=CredentialKind.OAUTH_SUBSCRIPTION,
        credential_id=row.credential_id, user_id="u1", secret_ref="sec-ref",
    )  # fmt: skip
    db = MagicMock()
    db.get = AsyncMock(side_effect=[row, None])
    db.get_one = AsyncMock(side_effect=[credential, write or asyncio.CancelledError()])

    @asynccontextmanager
    async def sessions():  # noqa: ANN202
        """The mocked session; the handle write after `:run` raises."""
        yield db

    db.begin = MagicMock(side_effect=lambda: sessions())
    jobs = MagicMock(
        run=AsyncMock(return_value=EXECUTION), cancel=AsyncMock(side_effect=stop)
    )
    deps = SimpleNamespace(
        sessions=sessions,
        jobs=jobs,
        store=store or MagicMock(get=AsyncMock(return_value="stored")),
        secrets=secrets or MagicMock(ensure_secret=AsyncMock(return_value="v1")),
        job_account="qa@p.iam.gserviceaccount.com",
        cas_bucket="cas",
        cas_project="p",
    )
    activities = TaskQaActivities(deps, MagicMock(), "q", "dev", "https://api", None)  # type: ignore[arg-type]
    with (
        patch.object(
            task_qa.DatabasePrincipalRepository,
            "read_principal",
            AsyncMock(return_value=object()),
        ),
        patch.object(task_qa, "runtime_allowed", AsyncMock()),
        patch.object(task_qa, "pinned_cli", return_value=SimpleNamespace(run="codex")),
        patch.object(task_qa, "SessionOrder", MagicMock()),
        patch.object(
            task_qa, "claim_credential_use", AsyncMock(return_value="sec-ref")
        ),
        patch.object(task_qa, "agent_secret", side_effect=lambda *args: args[-1]),
        patch.object(task_qa, "cloud_run_recorder", recorder or MagicMock()),
        patch("temporalio.activity.cancellation_details", return_value=details),
        pytest.raises((asyncio.CancelledError, ApplicationError)) as caught,
    ):
        await activities.launch(session_id, 2)

    jobs.cancel.assert_awaited_once_with(EXECUTION)
    return caught.value


async def test_a_chat_launches_on_what_replaced_the_sign_in_it_claimed() -> None:
    """A sign-in replaced between the claim and the vault read is claimed again, and
    the container is handed the new secret and the ref it hands a refresh back to."""
    store = MagicMock(get=AsyncMock(side_effect=[SecretNotFound("sec-ref"), "new"]))
    secrets = MagicMock(ensure_secret=AsyncMock(return_value="v1"))
    with patch(
        "ge_api.services.credentials.claim_credential_use",
        AsyncMock(return_value="new-ref"),
    ):
        await _cancelled_after_run(None, store=store, secrets=secrets)

    assert [call.args for call in store.get.await_args_list] == [
        ("sec-ref",),
        ("new-ref",),
    ]
    handed = json.loads(secrets.ensure_secret.await_args.args[1])
    assert (handed["credential"], handed["source_ref"]) == ("new", "new-ref")


@pytest.mark.parametrize("organization", [UUID(int=40), None])
async def test_a_chat_meters_under_the_organization_it_was_admitted_to(
    organization: UUID | None,
) -> None:
    """The recorder files the generation under the organization the launch gate stored
    on the session; an older row's is left to `attempt_organization`."""
    recorder = MagicMock()
    await _cancelled_after_run(None, organization=organization, recorder=recorder)

    assert recorder.call_args.kwargs["organization_id"] == (
        str(organization) if organization else None
    )


@LAUNCH_CANCELS
async def test_a_drain_after_the_run_starts_fails_the_generation_saying_why(
    details, failure_type, message
) -> None:
    """STA-457: a cancel while the handle is saved stops the execution; one the workflow
    asked for stays a cancel, any other fails the generation naming its reason."""
    raised = await _cancelled_after_run(details)

    if failure_type == STARTED_CANCELLED:
        assert type(raised) is asyncio.CancelledError
    else:
        assert isinstance(raised, ApplicationError)
        assert (raised.message, raised.non_retryable) == (message, True)


@pytest.mark.parametrize(
    ("details", "message"),
    [
        (
            ActivityCancellationDetails(worker_shutdown=True),
            "launch cancelled (worker shutdown)",
        ),
        (None, "launch cancelled (no reason given)"),
    ],
    ids=["drain", "no-details"],
)
async def test_a_drain_whose_stop_fails_still_names_its_reason(
    details, message
) -> None:
    """STA-457 review: when stopping the execution fails too, the generation still names
    the drain, then the stop's error, as plugin runs and trace conversions do."""
    raised = await _cancelled_after_run(details, CloudRunJobError("Cloud Run 503"))

    assert isinstance(raised, ApplicationError)
    assert (raised.message, raised.non_retryable) == (
        f"{message}; cancellation failed: Cloud Run 503",
        True,
    )


@pytest.mark.parametrize(
    ("details", "write", "message"),
    [
        (None, ConnectionError("database down"), "database down"),
        (
            ActivityCancellationDetails(worker_shutdown=True),
            None,
            "launch cancelled (worker shutdown)",
        ),
    ],
    ids=["write-error", "drain"],
)
async def test_a_launch_whose_handle_write_and_stop_fail_hands_finish_its_handle(
    details, write, message
) -> None:
    """STA-457 review: the error carries the execution handle, as in trace conversions,
    so finish stops the execution without needing its attempt-key lookup."""
    raised = await _cancelled_after_run(
        details, CloudRunJobError("Cloud Run 503"), write
    )

    assert isinstance(raised, ApplicationError)
    assert (raised.message, raised.details, raised.non_retryable) == (
        f"{message}; cancellation failed: Cloud Run 503",
        (EXECUTION,),
        True,
    )


@pytest.mark.parametrize(
    ("details", "message"),
    [
        (ActivityCancellationDetails(cancel_requested=True), None),
        (
            ActivityCancellationDetails(worker_shutdown=True),
            "database down; cancellation failed: launch cancelled (worker shutdown)",
        ),
    ],
    ids=["requested", "drain"],
)
async def test_a_cancel_raised_by_the_stop_stays_a_cancel_only_when_asked(
    details, message
) -> None:
    """STA-457 review: a cancel the stop raises after a failed handle write stays a
    cancel if the workflow asked for it; a drain fails the generation saying why."""
    raised = await _cancelled_after_run(
        details, asyncio.CancelledError(), ConnectionError("database down")
    )

    if message is None:
        assert type(raised) is asyncio.CancelledError
    else:
        assert isinstance(raised, ApplicationError)
        assert (raised.message, raised.details) == (message, (EXECUTION,))
