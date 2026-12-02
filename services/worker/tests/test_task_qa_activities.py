"""Conversation generations are isolated from other workers and container leases."""

import asyncio
import contextlib
import dataclasses
import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from test_cli_model_listing import SALT, _codex_auth, _jwt
from test_plugin_run_activities import (
    ADMIN,
    LAUNCHER,
    FakeGateway,
    FakeJobs,
    FakeSecrets,
    _deps,
    _route,
    _route_row,
    _seed,
    edited_auth,
    launch_after_edit,
    launch_during_revoke,
)
from test_plugin_run_activities import sessions as sessions
from test_plugin_run_activities import store as store

from ge_api.analysis_targets import AnalysisTarget, PluginLaunch
from ge_api.db.tables import (
    Analysis,
    AnalysisEvent,
    AnalysisRolePick,
    PluginRunGatewayRoute,
    PluginSettings,
    User,
    UserCredential,
)
from ge_api.db.tables.identity import Identity, IdentityDeletion
from ge_api.db.tables.task_qa import TaskQaSession, TaskQaTurn
from ge_api.services import credentials as credentials_module
from ge_api.services import identity_lifecycle
from ge_api.services.credentials import (
    CredentialUnusable,
    preflight_probe,
    register_credential,
    revoke_credential,
)
from ge_api.services.identity import DatabasePrincipalRepository
from ge_api.services.identity_lifecycle import DeletionEvent, IdentityLifecycle
from ge_api.services.plugin_runs import PluginPick, save_settings
from ge_api.services.user_roles import set_role
from ge_core.credentials.live_probe import ProbeResult, ProbeVerdict
from ge_core.models.credential import CredentialKind, CredentialProvider
from ge_core.models.model_shapes import login_deployment_alias
from ge_core.models.user import Role
from ge_core.plugin_session import SESSION_ORDER_ENV, SessionOrder
from ge_core.run_plugins import DEFAULT_ROLE, plugins_root
from ge_core.run_plugins import plugin as run_plugin
from ge_worker import service as service_module
from ge_worker import task_qa as task_qa_module
from ge_worker.activities import JOBS, PLUGIN_RUNS, TASK_QA, JobActivities
from ge_worker.service import JobService
from ge_worker.task_qa import TaskQaActivities


async def seed_conversation(sessions, store, **credential):
    """Reuse real credential registration, with a separate conversational setting."""
    analysis_id = await _seed(sessions, store, **credential)
    async with sessions() as db, db.begin():
        analysis = await db.get(Analysis, analysis_id)
        routed = credential.get("routed")
        keyed = credential.get("kind", CredentialKind.API_KEY) is CredentialKind.API_KEY
        db.add(
            PluginSettings(
                plugin="task-qa",
                launch="admins",
                agent="codex",
                model="gpt-6-luna",
                credential_id=analysis.credential_id,
            )
        )
        row = TaskQaSession(
            owner_id=ADMIN,
            plugin_version="0.1.0",
            agent="codex",
            model="gpt-6-luna",
            credential_id=analysis.credential_id,
            status="starting",
            generation=1,
            deployment="qa-test",
            context={},
        )
        db.add(row)
        await db.flush()
        if keyed if routed is None else routed:
            stored = await db.get(UserCredential, analysis.credential_id)
            db.add(_route_row(row.session_id, stored, FakeGateway()))
        db.add(
            TaskQaTurn(
                session_id=row.session_id,
                request_id=uuid4(),
                message="Inspect the task",
                context={},
                context_revision=1,
            )
        )
        return row.session_id


EXECUTION = (
    "projects/general-envs-poc-20260824/locations/us-east1/jobs/ge-plugin-run"
    "/executions/ge-plugin-run-8kjlc"
)


async def _running_pair(sessions, store) -> tuple[UUID, UUID, Any]:
    """One launched plugin run (for `LAUNCHER`, paid by `ADMIN`) and one running Task
    QA session (`ADMIN`'s), on one credential, and the service that sweeps them."""
    session_id = await seed_conversation(sessions, store)
    async with sessions() as db, db.begin():
        analysis = await db.scalar(sa.select(Analysis))
        analysis.deployment, analysis.execution = "qa-test", EXECUTION
        analysis_id = analysis.analysis_id
        row = await db.get(TaskQaSession, session_id)
        row.status, row.execution = "running", EXECUTION
    async with sessions() as db, db.begin():
        # The status write above is what the trigger marks; the waker clears it.
        await db.execute(sa.update(TaskQaSession).values(look_at=None))
    service: Any = JobService.__new__(JobService)
    service._sessionmaker = sessions
    service._services = SimpleNamespace(settings=SimpleNamespace(deployment="qa-test"))
    return analysis_id, session_id, service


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


async def _tombstone(sessions, user_id: str) -> None:
    """Drain the provider's deletion of *user_id*'s sign-in, as the webhook does."""
    subject = "user_" + user_id.replace("-", "")
    async with sessions() as db, db.begin():
        db.add(Identity(provider=PROVIDER, subject=subject, user_id=user_id))
    event = DeletionEvent.model_validate(
        {
            "id": "event_a",
            "event": "user.deleted",
            "created_at": "2026-09-05T00:00:00Z",
            "data": {"id": subject},
        }
    )
    await IdentityLifecycle(sessions, PROVIDER).drain(AsyncMock(return_value=[event]))


async def _lose_access(sessions, store, write: str) -> None:
    """Make the write that loses access, through the code that makes it."""
    if write.startswith("tombstone-"):
        await _tombstone(sessions, LAUNCHER if write.endswith("launcher") else ADMIN)
        return
    async with sessions() as db, db.begin():
        if write == "revoke-credential":
            credential_id = await db.scalar(sa.select(UserCredential.credential_id))
            await revoke_credential(db, credential_id=credential_id, user_id=ADMIN)
        elif write == "switch-off":
            principal = await DatabasePrincipalRepository.read_principal(db, ADMIN)
            assert principal is not None
            await save_settings(
                db,
                principal,
                "task-qa",
                launch=PluginLaunch.OFF,
                pick=PluginPick(None, None, None),
            )
        else:
            await set_role(db, ADMIN, Role.DEV)










PAYER = "plugin-payer"
#: A shipped plugin with roles after the first, whose launch writes a pick and a route.
MULTI_ROLE_PLUGIN, LATER_ROLE = "alert-triage", "executor"
#: The payer's key per case: `seed_conversation` seeds a codex chat, so OpenAI's.
PAYER_KEYS = {
    "run-role": (CredentialProvider.ANTHROPIC, "sk-ant-api03-" + "A9x_Kd3Qw8Ex2m" * 3),
    "chat": (CredentialProvider.OPENAI, "sk-proj-" + "Mn9Wv3K" * 7),
}
#: The model each provider's key serves a role, as the name and as the CLI is given it.
ROLE_MODELS = {
    CredentialProvider.OPENAI: ("openai/gpt-6-luna", "gpt-6-luna"),
    CredentialProvider.ANTHROPIC: ("anthropic/claude-sonnet-5-5", "claude-sonnet-5-5"),
}


def _role_rows(run_id, role, agent, key):  # noqa: ANN001, ANN202
    """A role's pick and gateway route on *key*, as admission writes them: the harness's
    Anthropic protocol over the key's own provider."""
    model, cli_model = ROLE_MODELS[key.provider]
    pick = AnalysisRolePick(
        analysis_id=run_id,
        role=role,
        agent=agent,
        model=model,
        picked_model=cli_model,
        credential_id=key.credential_id,
    )
    route = _route_row(run_id, key, FakeGateway(), role)
    route.provider, route.protocol = key.provider, "anthropic_compatible"
    route.model = route.upstream_model = model
    route.cli_model = cli_model
    route.deployment_alias = login_deployment_alias(key.credential_id, model)
    return pick, route


async def _as_alert_triage_run(db, analysis_id, executor_key) -> None:  # noqa: ANN001
    """Turn the seeded run into the alert-triage event run admission writes: a route per
    role, a pick per later role, and the executor on *executor_key*."""
    # Review finding shown invalid: the marks read only a pick's credential, but Tests
    # rule 3 has a fixture match admission's rows, and an unlaunchable run was raised.
    root = plugins_root()
    assert root is not None
    found = run_plugin(MULTI_ROLE_PLUGIN, root)
    roles = found.manifest.roles
    analysis = await db.get(Analysis, analysis_id)
    analysis.producer = f"{MULTI_ROLE_PLUGIN}@{found.version}"
    analysis.target_kind, analysis.public_inputs = AnalysisTarget.EVENT, False
    analysis.agent = roles[0].harnesses[0]
    db.add(
        AnalysisEvent(
            analysis_id=analysis_id,
            plugin=MULTI_ROLE_PLUGIN,
            event_key="m1",
            verdict={
                "gmail_message_id": "m1",
                "mailbox": "alerts@example.com",
                "sender": "hello@aikido.dev",
                "auth_result": "pass",
                "source": "aikido",
                "source_ref": "AIK-1",
                "subject": "New vulnerability",
                "received_at": "2026-11-21T12:00:00+00:00",
                "text": "A vulnerability was found.",
                "links": [],
                "sites": [],
            },
        )
    )
    first_key = await db.get(UserCredential, analysis.credential_id)
    await db.execute(
        sa.delete(PluginRunGatewayRoute).where(
            PluginRunGatewayRoute.run_id == analysis_id
        )
    )
    for index, spec in enumerate(roles):
        # Review finding shown invalid: a save writes one account's keys, but the run's
        # poll reads each later role's payer separately (`extra_role_payers`), and only
        # this mix makes the later-role branch of `run_parties` decide.
        key = executor_key if spec.name == LATER_ROLE else first_key
        pick, route = _role_rows(analysis_id, spec.name, spec.harnesses[0], key)
        db.add(route)
        if index:
            db.add(pick)




def _provider_rejects(monkeypatch) -> None:  # noqa: ANN001
    """Make the live probe report every credential's secret as rejected."""

    async def reject(provider, kind, secret, *, http):  # noqa: ANN001
        """The provider turns the credential's secret down."""
        return ProbeResult(ProbeVerdict.REJECTED, "401 authentication_error")

    monkeypatch.setattr(credentials_module, "probe_credential", reject)


async def _probe_rejects_chat_credential(
    sessions,
    store,
    monkeypatch,
    session_id: UUID,
    *,
    credential_id: UUID | None = None,
) -> tuple[datetime | None, datetime | None]:
    """Reject a credential at preflight, then read its revoke and the chat look."""
    _provider_rejects(monkeypatch)
    async with sessions() as db:
        row = await db.get(TaskQaSession, session_id)
        credential = await db.get(UserCredential, credential_id or row.credential_id)
        with pytest.raises(CredentialUnusable, match="was rejected by"):
            await preflight_probe(
                db,
                store,
                user_id=credential.user_id,
                credential_ids=[credential.credential_id],
            )
    async with sessions() as db:
        row = await db.get(TaskQaSession, session_id)
        credential = await db.get(UserCredential, credential_id or row.credential_id)
        return credential.revoked_at, row.look_at










@pytest.fixture(autouse=True)
def _this_stack(monkeypatch) -> None:  # noqa: ANN001
    """Name this module's stack `qa-test`, the deployment its rows are stamped with."""
    monkeypatch.setattr(
        "ge_api.db.base.get_settings", lambda: SimpleNamespace(deployment="qa-test")
    )


async def _paying_credential(db, store, analysis_id: UUID, payer: str) -> UUID:  # noqa: ANN001
    """The run's own credential, or a second one a later role of the run spends."""
    if payer == "direct":
        return await db.scalar(sa.select(Analysis.credential_id))
    second = await register_credential(
        db,
        store,
        user_id=ADMIN,
        provider=CredentialProvider.OPENAI,
        kind=CredentialKind.API_KEY,
        label="later role",
        secret="sk-later-role-0123456789",
        salt="later-role",
    )
    db.add(
        AnalysisRolePick(
            analysis_id=analysis_id,
            role="second",
            agent="codex",
            model="openai/gpt-6-luna",
            picked_model="gpt-6-luna",
            credential_id=second.credential_id,
        )
    )
    return second.credential_id






async def _shared_reconcile(service: Any) -> list[str]:
    """Run the shared reconcile's local recovery once; return the workflows it woke."""
    service.mark_exited_supervisors = AsyncMock(return_value=[])
    service.held_heads = AsyncMock(return_value=[])
    signalled: list[str] = []

    def handle(workflow_id: str) -> Any:
        """Return a handle that records a workflow the reconcile wakes."""

        async def signal(name: str) -> None:
            """Record the exact wake delivered to the workflow."""
            assert name == "wake"
            signalled.append(workflow_id)

        return SimpleNamespace(signal=signal)

    activities: Any = JobActivities(
        service,
        SimpleNamespace(get_workflow_handle=handle),
        SimpleNamespace(control_task_queue="qa-control"),
        host_queue=None,
    )
    activities.wake_deleted_rows = AsyncMock(return_value=0)
    await activities.recover_local()
    return signalled


async def _another_run(sessions, analysis_id: UUID) -> UUID:
    """A second run like *analysis_id*, spending the same credential."""
    copy_id = uuid4()
    async with sessions() as db, db.begin():
        first = await db.get(Analysis, analysis_id)
        values = {
            attribute.key: getattr(first, attribute.key)
            for attribute in sa.inspect(Analysis).column_attrs
        }
        db.add(Analysis(**{**values, "analysis_id": copy_id}))
    return copy_id


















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
    """Empty launches and failed polls both execute durable generation cleanup."""
    from unittest.mock import AsyncMock

    from ge_core.adapters.cloud_run_jobs import ExecutionState
    from ge_worker.plugin_runs import Seen
    from ge_worker.workflows import task_qa

    for results, execution, error in [
        (["", None, None], "", ""),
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
    import asyncio
    from datetime import timedelta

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
    import asyncio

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




class _PeakSessions:
    """A session factory that records how many sessions were open at once."""

    def __init__(self, sessions) -> None:  # noqa: ANN001
        """Wrap *sessions*, starting with none open."""
        self._sessions, self.open, self.peak = sessions, 0, 0

    def __getattr__(self, name: str):  # noqa: ANN204
        """Pass anything else through to the wrapped factory."""
        return getattr(self._sessions, name)

    @contextlib.asynccontextmanager
    async def __call__(self):  # noqa: ANN204
        """Open a session, counting it while it stays open."""
        async with self._sessions() as db:
            self.open += 1
            self.peak = max(self.peak, self.open)
            try:
                yield db
            finally:
                self.open -= 1




async def _launched_generation(sessions, store, tmp_path, gateway):  # noqa: ANN001, ANN202
    """A conversation routed through *gateway* whose first generation has launched:
    its activities, the session id, and the execution the launch returned."""
    session_id = await seed_conversation(sessions, store)
    async with sessions() as db:
        analysis_id = await db.scalar(sa.select(Analysis.analysis_id))
    await _route(sessions, analysis_id, gateway, run_id=session_id)
    deps = dataclasses.replace(
        _deps(sessions, store, tmp_path, FakeJobs(), FakeSecrets()),
        gateway=gateway,
        byok_enabled=True,
    )
    activities = TaskQaActivities(
        deps, None, "test", "qa-test", "https://api.example.test", sessions
    )
    return activities, session_id, await activities.launch(str(session_id), 1)














