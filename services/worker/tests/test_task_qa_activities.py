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


@pytest.mark.parametrize(
    ("revoked", "run_stops", "session_stops"),
    [(LAUNCHER, True, False), (ADMIN, True, True), ("credential", True, True)],
)
async def test_lost_access_marks_exactly_the_rows_their_polls_would_stop(
    sessions, store, revoked, run_stops, session_stops
) -> None:
    """The shared reconcile marks access lost outside the writer's deployment."""
    analysis_id, session_id, service = await _running_pair(sessions, store)
    assert await service.mark_revoked_runs() == ([], [])

    await _revoke(sessions, revoked)

    runs, conversations = await service.mark_revoked_runs()
    assert runs == ([analysis_id] if run_stops else [])
    assert conversations == ([session_id] if session_stops else [])
    async with sessions() as db:
        analysis = await db.get(Analysis, analysis_id)
        row = await db.get(TaskQaSession, session_id)
        assert (analysis.look_at is not None) is run_stops
        assert (row.look_at is not None) is session_stops
    assert await service.mark_revoked_runs() == (
        ([analysis_id] if revoked == "credential" else []),
        [],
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


@pytest.mark.parametrize(
    ("write", "run_marked", "chat_marked"),
    [
        ("tombstone-launcher", True, False),
        ("tombstone-admin", True, True),
        # The revoke cancels the run, which marks it; only the chat needs the new mark.
        ("revoke-credential", True, True),
        ("switch-off", False, True),
        ("demote-admin", False, True),
    ],
)
async def test_the_write_that_loses_access_marks_the_rows_its_polls_would_stop(
    sessions, store, write, run_marked, chat_marked
) -> None:
    """Each write that revokes access sets `look_at` in its own transaction, so a wake
    reaches the poll without a sweep, on the same rows the sweep would pick."""
    analysis_id, session_id, _service = await _running_pair(sessions, store)

    await _lose_access(sessions, store, write)

    async with sessions() as db:
        analysis = await db.get(Analysis, analysis_id)
        row = await db.get(TaskQaSession, session_id)
        assert (analysis.look_at is not None) is run_marked
        assert (row.look_at is not None) is chat_marked


@pytest.mark.parametrize(
    "write", ["tombstone-admin", "revoke-credential", "probe-rejection"]
)
async def test_a_dispatcher_pass_wakes_the_rows_a_write_marked(
    sessions, store, monkeypatch, write
) -> None:
    """A mark is a plain look: one `wake_due` pass signals each workflow it names and
    clears the look, with no sweep in between."""
    analysis_id, session_id, _service = await _running_pair(sessions, store)
    if write == "probe-rejection":
        await _probe_rejects_chat_credential(sessions, store, monkeypatch, session_id)
    else:
        await _lose_access(sessions, store, write)
    signalled: list[str] = []

    def handle(workflow_id: str) -> Any:
        """A workflow handle that records the id it was asked to wake."""

        async def signal(name: str) -> None:
            """Record one wake."""
            signalled.append(workflow_id)

        return SimpleNamespace(signal=signal)

    activities: Any = JobActivities.__new__(JobActivities)
    activities._service = SimpleNamespace(sessionmaker=sessions, deployment="qa-test")
    activities._client = SimpleNamespace(get_workflow_handle=handle)

    await activities.wake_due()

    async with sessions() as db:
        analysis = await db.get(Analysis, analysis_id)
        row = await db.get(TaskQaSession, session_id)
        assert analysis.look_at is None and row.look_at is None
        generation = row.generation
    assert sorted(signalled) == sorted(
        [f"plugin-run/{analysis_id}", f"task-qa/{session_id}/{generation}"]
    )


@pytest.mark.parametrize(
    ("write", "paid"),
    [
        ("revoke-credential", "primary"),
        ("probe-rejection", "primary"),
        ("revoke-credential", "later-role"),
        ("probe-rejection", "later-role"),
    ],
)
async def test_a_plugin_only_credential_revoke_wakes_the_running_plugin(
    sessions, store, monkeypatch, write, paid
) -> None:
    """A plugin-only revoke wakes a run paid directly or by a later role pick."""
    from ge_api.db.background import drain_beside
    from ge_api.db.session import set_dispatcher_waker

    analysis_id, session_id, _service = await _running_pair(sessions, store)
    credential_id = None
    credential_user = ADMIN
    if paid == "later-role":
        async with sessions() as db, db.begin():
            db.add(User(user_id=PAYER, role=Role.DEV, is_active=True))
            await db.flush()
            credential = await register_credential(
                db,
                store,
                user_id=PAYER,
                provider=CredentialProvider.ANTHROPIC,
                kind=CredentialKind.API_KEY,
                secret=PAYER_KEYS["run-role"][1],
                salt=SALT,
            )
            credential_id = credential.credential_id
            credential_user = PAYER
            await _as_alert_triage_run(db, analysis_id, credential)
    async with sessions() as db, db.begin():
        chat = await db.get(TaskQaSession, session_id)
        chat.status, chat.execution = "starting", None
    async with sessions() as db, db.begin():
        await db.execute(
            sa.update(TaskQaSession)
            .where(TaskQaSession.session_id == session_id)
            .values(look_at=None)
        )

    asked: list[bool] = []

    async def waker() -> None:
        """Record the dispatch pass requested after the credential write."""
        asked.append(True)

    set_dispatcher_waker(waker)
    engine = sessions.kw["bind"].sync_engine

    def suppress_analysis_trigger(connection: Any) -> None:
        """Keep the status trigger from standing in for the credential's event mark."""
        connection.execute(
            sa.text("SELECT set_config('ge.look_owner', :owner, true)"),
            {"owner": str(analysis_id)},
        )

    sa.event.listen(engine, "begin", suppress_analysis_trigger)
    try:
        if write == "probe-rejection":
            await _probe_rejects_chat_credential(
                sessions,
                store,
                monkeypatch,
                session_id,
                credential_id=credential_id,
            )
        elif credential_id is not None:
            async with sessions() as db, db.begin():
                await db.execute(
                    sa.text("SELECT set_config('ge.look_owner', :owner, true)"),
                    {"owner": str(analysis_id)},
                )
                await revoke_credential(
                    db, credential_id=credential_id, user_id=credential_user
                )
        else:
            await _lose_access(sessions, store, write)
        await drain_beside()
    finally:
        sa.event.remove(engine, "begin", suppress_analysis_trigger)
        set_dispatcher_waker(None)

    signalled: list[str] = []

    def handle(workflow_id: str) -> Any:
        """Return a workflow handle that records the due pass signal."""

        async def signal(name: str) -> None:
            """Record the exact workflow that received the wake."""
            assert name == "wake"
            signalled.append(workflow_id)

        return SimpleNamespace(signal=signal)

    activities: Any = JobActivities.__new__(JobActivities)
    activities._service = SimpleNamespace(sessionmaker=sessions, deployment="qa-test")
    activities._client = SimpleNamespace(get_workflow_handle=handle)
    async with sessions() as db:
        analysis = await db.get(Analysis, analysis_id)
        assert analysis.status == "cancelled"
        assert analysis.look_at is not None
        assert (await db.get(TaskQaSession, session_id)).look_at is None
    await activities.wake_due()

    async with sessions() as db:
        analysis = await db.get(Analysis, analysis_id)
        chat = await db.get(TaskQaSession, session_id)
        assert analysis.status == "cancelled"
        assert analysis.look_at is None
        assert chat.look_at is None
    assert asked == [True]
    assert signalled == [f"plugin-run/{analysis_id}"]


async def test_a_tombstone_whose_marks_fail_is_not_written(
    sessions, store, monkeypatch
) -> None:
    """The marks are written in the tombstone's transaction: both commit or neither."""
    await _running_pair(sessions, store)
    monkeypatch.setattr(
        identity_lifecycle,
        "mark_access_looks",
        AsyncMock(side_effect=RuntimeError("no mark")),
    )

    with pytest.raises(RuntimeError, match="no mark"):
        await _tombstone(sessions, ADMIN)

    async with sessions() as db:
        assert await db.scalar(sa.select(sa.func.count(IdentityDeletion.subject))) == 0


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


@pytest.mark.parametrize("paid", ["run-role", "chat"])
async def test_a_tombstone_marks_what_the_deleted_account_only_pays_for(
    sessions, store, paid
) -> None:
    """An account that neither submitted nor owns a row still stops it by paying for it:
    through a later role's pick on a run, or through the credential of a chat."""
    analysis_id, session_id, _service = await _running_pair(sessions, store)
    provider, secret = PAYER_KEYS[paid]
    async with sessions() as db, db.begin():
        db.add(User(user_id=PAYER, role=Role.DEV, is_active=True))
        await db.flush()
        credential = await register_credential(
            db,
            store,
            user_id=PAYER,
            provider=provider,
            kind=CredentialKind.API_KEY,
            secret=secret,
            salt=SALT,
        )
        if paid == "run-role":
            await _as_alert_triage_run(db, analysis_id, credential)
        else:
            row = await db.get(TaskQaSession, session_id)
            row.credential_id = credential.credential_id
            await db.execute(
                sa.delete(PluginRunGatewayRoute).where(
                    PluginRunGatewayRoute.run_id == session_id
                )
            )
            db.add(_route_row(session_id, credential, FakeGateway()))
    async with sessions() as db, db.begin():
        for model in (Analysis, TaskQaSession):
            await db.execute(sa.update(model).values(look_at=None))

    await _tombstone(sessions, PAYER)

    async with sessions() as db:
        analysis = await db.get(Analysis, analysis_id)
        row = await db.get(TaskQaSession, session_id)
        assert (analysis.look_at is not None) is (paid == "run-role")
        assert (row.look_at is not None) is (paid == "chat")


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


async def test_a_probe_rejection_marks_the_chats_spending_the_credential(
    sessions, store, monkeypatch
) -> None:
    """The preflight probe revokes on its own connection, and a chat on that credential
    stops at its next look, so the same write marks it."""
    _, session_id, _service = await _running_pair(sessions, store)

    revoked_at, look_at = await _probe_rejects_chat_credential(
        sessions, store, monkeypatch, session_id
    )

    assert revoked_at is not None
    assert look_at is not None


async def test_a_locked_chat_row_does_not_cost_the_revocation_its_commit(
    sessions, store, monkeypatch
) -> None:
    """The mark sits in a savepoint of the revocation's transaction: a chat row another
    transaction holds locked stays unmarked, and the revocation still commits."""
    _, session_id, _service = await _running_pair(sessions, store)

    async with sessions() as holder, holder.begin():
        await holder.execute(
            sa.select(TaskQaSession.session_id)
            .where(TaskQaSession.session_id == session_id)
            .with_for_update()
        )
        revoked_at, look_at = await _probe_rejects_chat_credential(
            sessions, store, monkeypatch, session_id
        )

    assert revoked_at is not None
    assert look_at is None


async def test_a_caller_owned_probe_rejection_marks_the_chats_in_its_transaction(
    sessions, store, monkeypatch
) -> None:
    """With no engine to commit on, the revocation stays in the caller's transaction
    and the marks go with it."""
    _, session_id, _service = await _running_pair(sessions, store)
    _provider_rejects(monkeypatch)

    async with (
        sessions.kw["bind"].connect() as connection,
        AsyncSession(bind=connection, expire_on_commit=False) as db,
    ):
        row = await db.get(TaskQaSession, session_id)
        credential = await db.get(UserCredential, row.credential_id)
        with pytest.raises(CredentialUnusable, match="was rejected by"):
            await preflight_probe(
                db,
                store,
                user_id=credential.user_id,
                credential_ids=[credential.credential_id],
            )
        await db.refresh(row)
        assert row.look_at is not None


@pytest.mark.parametrize(
    "write", ["tombstone-admin", "switch-off", "demote-admin", "probe-rejection"]
)
async def test_a_write_that_marks_a_chat_asks_for_a_dispatcher_pass(
    sessions, store, monkeypatch, write
) -> None:
    """A mark is acted on at once only when its commit asks for a dispatcher pass, and
    nothing else in these writes does."""
    from ge_api.db.background import drain_beside
    from ge_api.db.session import set_dispatcher_waker

    _, session_id, _service = await _running_pair(sessions, store)
    asked: list[int] = []

    async def waker() -> None:
        """Record one dispatcher pass."""
        asked.append(1)

    set_dispatcher_waker(waker)
    try:
        if write == "probe-rejection":
            await _probe_rejects_chat_credential(
                sessions, store, monkeypatch, session_id
            )
        else:
            await _lose_access(sessions, store, write)
        await drain_beside()
    finally:
        set_dispatcher_waker(None)

    assert asked == [1]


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


@pytest.mark.parametrize("payer", ["direct", "later-role"])
@pytest.mark.parametrize("execution", [EXECUTION, None], ids=["launched", "unlaunched"])
async def test_a_revoke_cancels_another_stacks_queued_run(
    sessions, store, execution, payer
) -> None:
    """A revocation never narrows by stack; the status trigger marks the cancelled row,
    since `live_runs` marks only the writer's stack."""
    analysis_id, _session_id, _service = await _running_pair(sessions, store)
    async with sessions() as db, db.begin():
        revoked = await _paying_credential(db, store, analysis_id, payer)
        await db.execute(
            sa.update(Analysis).values(deployment="another-stack", execution=execution)
        )
    async with sessions() as db, db.begin():
        await db.execute(sa.update(Analysis).values(look_at=None))

    async with sessions() as db, db.begin():
        await revoke_credential(db, credential_id=revoked, user_id=ADMIN)

    async with sessions() as db:
        analysis = await db.get(Analysis, analysis_id)
        assert (analysis.status, analysis.ended_at is not None) == ("cancelled", True)
        assert analysis.look_at is not None


@pytest.mark.parametrize("payer", ["direct", "later-role"])
async def test_the_reconcile_cancels_the_queued_runs_a_revoke_matches(
    sessions, store, payer
) -> None:
    """With the revoke's own cancel never run, the reconcile finds a revoked key's run
    however it spends it, as the revoke does."""
    analysis_id, _session_id, service = await _running_pair(sessions, store)
    async with sessions() as db, db.begin():
        revoked = await _paying_credential(db, store, analysis_id, payer)
        await db.execute(
            sa.update(UserCredential)
            .where(UserCredential.credential_id == revoked)
            .values(revoked_at=datetime.now(UTC))
        )

    runs, _conversations = await service.mark_revoked_runs()

    assert runs == [analysis_id]
    async with sessions() as db:
        assert (await db.get(Analysis, analysis_id)).status == "cancelled"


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


async def test_a_held_run_row_costs_the_revocation_neither_its_commit_nor_a_wait(
    sessions, store, monkeypatch
) -> None:
    """The revocation commits before a run row is touched; only the row another
    transaction holds stays queued, and the free one is cancelled."""
    held_id, session_id, _service = await _running_pair(sessions, store)
    free_id = await _another_run(sessions, held_id)

    async with sessions() as holder, holder.begin():
        await holder.get(Analysis, held_id, with_for_update=True)
        # A hang guard: a revocation that waited for the held row would never return.
        async with asyncio.timeout(30):
            revoked_at, look_at = await _probe_rejects_chat_credential(
                sessions, store, monkeypatch, session_id
            )

    assert revoked_at is not None and look_at is not None
    async with sessions() as db:
        held = await db.get(Analysis, held_id)
        free = await db.get(Analysis, free_id)
        assert (held.status, free.status) == ("queued", "cancelled")


async def test_the_shared_reconcile_stops_a_launched_run_the_revoke_skipped(
    sessions, store, monkeypatch
) -> None:
    """A launched run held during the revocation stays queued until the owner's
    reconcile cancels and wakes it."""
    analysis_id, session_id, service = await _running_pair(sessions, store)
    async with sessions() as holder, holder.begin():
        await holder.get(Analysis, analysis_id, with_for_update=True)
        await _probe_rejects_chat_credential(sessions, store, monkeypatch, session_id)
    async with sessions() as db:
        analysis = await db.get(Analysis, analysis_id)
        assert (analysis.status, analysis.look_at) == ("queued", None)

    signalled = await _shared_reconcile(service)

    async with sessions() as db:
        analysis = await db.get(Analysis, analysis_id)
        assert analysis.status == "cancelled"
    assert f"plugin-run/{analysis_id}" in signalled


async def test_a_failed_run_cut_never_undoes_the_revocation(
    sessions, store, monkeypatch
) -> None:
    """The runs are cut in a second transaction: its failure leaves the committed
    revocation, the refusal and the chat's dispatcher pass."""
    from ge_api.db.background import drain_beside
    from ge_api.db.session import set_dispatcher_waker

    analysis_id, session_id, _service = await _running_pair(sessions, store)
    lost = sa.exc.OperationalError("UPDATE analyses", {}, Exception("connection lost"))
    cut = AsyncMock(side_effect=lost)
    monkeypatch.setattr(credentials_module, "mark_access_looks", cut)
    asked: list[int] = []

    async def wake() -> None:
        """Count one asked dispatcher pass."""
        asked.append(1)

    set_dispatcher_waker(wake)
    try:
        revoked_at, look_at = await _probe_rejects_chat_credential(
            sessions, store, monkeypatch, session_id
        )
        await drain_beside()
    finally:
        set_dispatcher_waker(None)

    cut.assert_awaited_once()
    assert revoked_at is not None and look_at is not None
    assert asked == [1]
    async with sessions() as db:
        analysis = await db.get(Analysis, analysis_id)
        assert analysis.status == "queued"


async def test_a_child_row_write_does_not_make_the_revoke_skip_its_run(
    sessions, store, monkeypatch
) -> None:
    """A child row insert holds only a key share on its run, which blocks no status
    change, so the revocation still cancels the run."""
    analysis_id, session_id, _service = await _running_pair(sessions, store)

    async with sessions() as holder, holder.begin():
        await holder.execute(
            sa.select(Analysis.analysis_id)
            .where(Analysis.analysis_id == analysis_id)
            .with_for_update(read=True, key_share=True)
        )
        await _probe_rejects_chat_credential(sessions, store, monkeypatch, session_id)

    async with sessions() as db:
        analysis = await db.get(Analysis, analysis_id)
        assert analysis.status == "cancelled"


@pytest.mark.parametrize("write", ["revoke-credential", "probe-rejection"])
async def test_the_shared_reconcile_wakes_another_stacks_revoked_rows(
    sessions, store, monkeypatch, write
) -> None:
    """A writer cancels a foreign run and signals no foreign workflow; the owner's
    reconcile wakes its launched run and its chat."""
    analysis_id, session_id, service = await _running_pair(sessions, store)
    async with sessions() as db, db.begin():
        for model in (Analysis, TaskQaSession):
            await db.execute(sa.update(model).values(deployment="another-stack"))
            await db.execute(sa.update(model).values(look_at=None))

    if write == "probe-rejection":
        await _probe_rejects_chat_credential(sessions, store, monkeypatch, session_id)
    else:
        await _lose_access(sessions, store, write)

    async with sessions() as db:
        analysis = await db.get(Analysis, analysis_id)
        row = await db.get(TaskQaSession, session_id)
        assert analysis.status == "cancelled" and analysis.look_at is not None
        assert row.look_at is None

    service._services.settings.deployment = "another-stack"
    signalled = await _shared_reconcile(service)

    async with sessions() as db:
        analysis = await db.get(Analysis, analysis_id)
        chat = await db.get(TaskQaSession, session_id)
        assert analysis.status == "cancelled"
        assert analysis.look_at is None and chat.look_at is None
        generation = chat.generation
    assert sorted(signalled) == sorted(
        [f"plugin-run/{analysis_id}", f"task-qa/{session_id}/{generation}"]
    )


@pytest.mark.parametrize("write", ["revoke-credential", "probe-rejection"])
async def test_the_owners_dispatcher_pass_wakes_a_foreign_run_a_revoke_cancels(
    sessions, store, monkeypatch, write
) -> None:
    """The status trigger gives a cancelled foreign run its look, so the owner's next
    dispatcher pass wakes it; its unmarked chat waits for the reconcile."""
    from test_look_at import _Client

    from ge_worker.activities import JobActivities

    analysis_id, session_id, service = await _running_pair(sessions, store)
    async with sessions() as db, db.begin():
        for model in (Analysis, TaskQaSession):
            await db.execute(sa.update(model).values(deployment="another-stack"))
            await db.execute(sa.update(model).values(look_at=None))

    if write == "probe-rejection":
        await _probe_rejects_chat_credential(sessions, store, monkeypatch, session_id)
    else:
        await _lose_access(sessions, store, write)

    service._services.settings.deployment = "another-stack"
    client = _Client()
    await JobActivities(service, client, None, host_queue=None).wake_due()  # type: ignore[arg-type]

    assert client.signals == [f"plugin-run/{analysis_id}"]


async def test_the_cloud_run_listing_holds_no_database_transaction(
    sessions, store
) -> None:
    """The listing pages a network API, so no session stays open across it."""
    analysis_id, session_id, service = await _running_pair(sessions, store)
    open_sessions = 0

    @contextlib.asynccontextmanager
    async def counted() -> AsyncIterator[Any]:
        """A session that counts itself while it is open."""
        nonlocal open_sessions
        open_sessions += 1
        try:
            async with sessions() as db:
                yield db
        finally:
            open_sessions -= 1

    async def executions(wanted: set[str]) -> dict[str, Any]:
        """Stand in for the listing, which no longer finds either execution."""
        assert open_sessions == 0
        return {}

    service._sessionmaker = counted
    service._settings = SimpleNamespace(run_events_subscription=None)
    service.cloud_run_jobs = SimpleNamespace(executions=executions)

    assert set(await service.mark_cloud_run_looks()) == {analysis_id, session_id}
    async with sessions() as db:
        assert (await db.get(Analysis, analysis_id)).look_at is not None
        assert (await db.get(TaskQaSession, session_id)).look_at is not None


@pytest.mark.parametrize(
    "filed",
    [
        {
            "status": "ready",
            "manifest_digest": "sha256:" + "a" * 64,
            "file_count": 1,
            "unpacked_bytes": 1,
        },
        {"status": "failed", "error": "the run exited 1"},
    ],
    ids=["ready", "failed"],
)
async def test_a_report_filed_while_recovery_reads_keeps_its_run_finished(
    sessions, store, monkeypatch, filed: dict[str, Any]
) -> None:
    """A report filed between recovery's read and its cancel stays filed."""
    analysis_id, _session_id, service = await _running_pair(sessions, store)
    await _revoke(sessions, "credential")

    async def report_lands(_session: Any, _row: Any) -> bool:
        """File the report after recovery has read the run, before it writes."""
        async with sessions() as db, db.begin():
            await db.execute(
                sa.update(Analysis)
                .where(Analysis.analysis_id == analysis_id)
                .values(ended_at=sa.func.now(), **filed)
            )
        return False

    monkeypatch.setattr(service_module, "session_revoked", report_lands)
    await service.mark_revoked_runs()

    async with sessions() as db:
        analysis = await db.get(Analysis, analysis_id)
        assert analysis is not None and analysis.status == filed["status"]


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


async def test_generation_order_keeps_capability_out_of_cloud_run_env(
    sessions, store, tmp_path
):
    """Only the generation's Secret Manager reader receives its credential and token."""
    session_id = await seed_conversation(sessions, store)
    jobs, secrets = FakeJobs(), FakeSecrets()
    activities = TaskQaActivities(
        _deps(sessions, store, tmp_path, jobs, secrets),
        None,
        "test",
        "qa-test",
        "https://api.example.test",
        sessions,
    )
    execution = await activities.launch(str(session_id), 1)
    env, timeout = jobs.runs[0]
    order = SessionOrder.model_validate_json(env[SESSION_ORDER_ENV])
    private = json.loads(secrets.versions[f"ge-task-qa-{session_id}-1"][0])
    assert private["capability"] not in env[SESSION_ORDER_ENV]
    assert private["credential"] not in env[SESSION_ORDER_ENV]
    assert order.session_id == session_id and timeout == 7200
    async with sessions() as db, db.begin():
        row = await db.get(TaskQaSession, session_id)
        row.generation, row.status = 2, "starting"
        row.token_hash = "new-lease"
    await activities.finish(str(session_id), 1, execution, "old runtime failed")
    async with sessions() as db:
        row = await db.get(TaskQaSession, session_id)
        assert row.token_hash == "new-lease" and row.status == "starting"
    assert secrets.deleted == [f"ge-task-qa-{session_id}-1"]


async def test_a_launch_records_that_the_conversation_used_its_key(
    sessions, store, tmp_path
):
    """Settings shows when a key last ran, so a conversation counts as a use."""
    session_id = await seed_conversation(sessions, store)
    activities = TaskQaActivities(
        _deps(sessions, store, tmp_path, FakeJobs(), FakeSecrets()),
        None,
        "test",
        "qa-test",
        "https://api.example.test",
        sessions,
    )
    await activities.launch(str(session_id), 1)
    async with sessions() as db:
        row = await db.get(TaskQaSession, session_id)
        credential = await db.get(UserCredential, row.credential_id)
    assert credential.last_used_at is not None


async def test_a_conversation_launch_overlapping_a_revoke_waits_and_starts_nothing(
    sessions, store, tmp_path, monkeypatch
):
    """As a plugin run: a sign-in whose stamp is not due is not read while a revoke is
    in flight, and the launch is refused once it commits."""
    session_id = await seed_conversation(
        sessions,
        store,
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        secret=_codex_auth("rt-seeded"),
    )
    async with sessions() as db, db.begin():
        row = await db.get(TaskQaSession, session_id)
        credential_id = row.credential_id
        await db.execute(
            sa.update(UserCredential)
            .where(UserCredential.credential_id == credential_id)
            .values(last_used_at=datetime.now(UTC) - timedelta(seconds=30))
        )
    jobs, secrets = FakeJobs(), FakeSecrets()
    activities = TaskQaActivities(
        _deps(sessions, store, tmp_path, jobs, secrets),
        None,
        "test",
        "qa-test",
        "https://api.example.test",
        sessions,
    )

    launching = await launch_during_revoke(
        task_qa_module,
        monkeypatch,
        sessions,
        store,
        credential_id,
        lambda: activities.launch(str(session_id), 1),
    )

    with pytest.raises(CredentialUnusable):
        await launching
    assert (jobs.runs, secrets.versions) == ([], {})


async def test_a_conversation_launch_reads_the_secret_an_edit_replaced(
    sessions, store, tmp_path, monkeypatch
):
    """As a plugin run: an edit committed between the launch's transactions, its old
    blob deleted, does not fail the launch; the session gets the new ref's secret."""
    session_id = await seed_conversation(
        sessions,
        store,
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        secret=_codex_auth("rt-seeded"),
    )
    async with sessions() as db:
        row = await db.get_one(TaskQaSession, session_id)
        credential = await db.get_one(UserCredential, row.credential_id)
        credential_id, old_ref = credential.credential_id, credential.secret_ref
    jobs, secrets = FakeJobs(), FakeSecrets()
    activities = TaskQaActivities(
        _deps(sessions, store, tmp_path, jobs, secrets),
        None,
        "test",
        "qa-test",
        "https://api.example.test",
        sessions,
    )

    await launch_after_edit(
        task_qa_module,
        monkeypatch,
        sessions,
        store,
        credential_id,
        edited_auth("rt-edited"),
        lambda: activities.launch(str(session_id), 1),
    )

    async with sessions() as db:
        new_ref = (await db.get_one(UserCredential, credential_id)).secret_ref
    private = json.loads(secrets.versions[f"ge-task-qa-{session_id}-1"][0])
    assert new_ref != old_ref and private["source_ref"] == new_ref
    assert json.loads(private["credential"])["tokens"]["account_id"] == "acct-2"


async def test_a_conversation_launch_refuses_a_due_sign_in_an_edit_replaced(
    sessions, store, tmp_path, monkeypatch
):
    """As a plugin run: an edit committed between the launch's transactions swaps in a
    sign-in with minutes left; the launch is refused and starts nothing."""
    session_id = await seed_conversation(
        sessions,
        store,
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        secret=_codex_auth("rt-seeded"),
    )
    async with sessions() as db:
        row = await db.get_one(TaskQaSession, session_id)
        credential_id = row.credential_id
    expiring = json.loads(edited_auth("rt-edited"))
    expiring["tokens"]["access_token"] = _jwt(
        int(datetime.now(UTC).timestamp()) + 1_800
    )
    jobs, secrets = FakeJobs(), FakeSecrets()
    activities = TaskQaActivities(
        _deps(sessions, store, tmp_path, jobs, secrets),
        None,
        "test",
        "qa-test",
        "https://api.example.test",
        sessions,
    )

    with pytest.raises(CredentialUnusable, match="start it again"):
        await launch_after_edit(
            task_qa_module,
            monkeypatch,
            sessions,
            store,
            credential_id,
            json.dumps(expiring),
            lambda: activities.launch(str(session_id), 1),
        )

    assert (jobs.runs, secrets.versions) == ([], {})


async def test_launch_names_only_a_second_plugin_and_meters_it(
    sessions, store, tmp_path, monkeypatch
):
    """Task QA's order suits a job on the previous image; others name their plugin."""
    session_id = await seed_conversation(sessions, store)
    metered = []
    recorder = task_qa_module.cloud_run_recorder

    def spy(_sessions, **fields):
        """Capture how this generation's compute is reported."""
        metered.append(fields["feature"])
        return recorder(_sessions, **fields)

    monkeypatch.setattr(task_qa_module, "cloud_run_recorder", spy)

    async def launched(plugin):
        """Launch one generation of the conversation under *plugin*."""
        async with sessions() as db, db.begin():
            row = await db.get(TaskQaSession, session_id)
            row.plugin, row.status = plugin, "starting"
            settings = await db.get(PluginSettings, "task-qa")
            if await db.get(PluginSettings, plugin) is None:
                db.add(
                    PluginSettings(
                        plugin=plugin,
                        launch=settings.launch,
                        agent=settings.agent,
                        model=settings.model,
                        credential_id=settings.credential_id,
                    )
                )
        jobs = FakeJobs()
        activities = TaskQaActivities(
            _deps(sessions, store, tmp_path, jobs, FakeSecrets()),
            None,
            "test",
            "qa-test",
            "https://api.example.test",
            sessions,
        )
        await activities.launch(str(session_id), 1)
        return json.loads(jobs.runs[0][0][SESSION_ORDER_ENV])

    assert "plugin" not in await launched("task-qa")
    assert (await launched("chat-demo"))["plugin"] == "chat-demo"
    assert metered == ["task_qa", "chat_demo"]


async def test_failed_runtime_marks_active_turn_and_keeps_history(
    sessions, store, tmp_path
):
    """Failure is explicit rather than leaving the UI streaming indefinitely."""
    session_id = await seed_conversation(sessions, store)
    jobs, secrets = FakeJobs(), FakeSecrets()
    activities = TaskQaActivities(
        _deps(sessions, store, tmp_path, jobs, secrets),
        None,
        "test",
        "qa-test",
        "https://api.example.test",
        sessions,
    )
    await activities.finish(str(session_id), 1, "", "runtime unavailable")
    async with sessions() as db:
        row = await db.get(TaskQaSession, session_id)
        assert row.status == "failed" and row.error == "runtime unavailable"
        assert row.token_hash is None


async def test_other_deployment_cannot_launch_conversation(sessions, store, tmp_path):
    """A worker never claims another stack's private session."""
    session_id = await seed_conversation(sessions, store)
    jobs, secrets = FakeJobs(), FakeSecrets()
    activities = TaskQaActivities(
        _deps(sessions, store, tmp_path, jobs, secrets),
        None,
        "test",
        "other-stack",
        "https://api.example.test",
        sessions,
    )
    assert await activities.launch(str(session_id), 1) == ""
    assert jobs.runs == []


async def test_finish_recovers_execution_after_lost_launch_response(
    sessions, store, tmp_path
):
    """A failed activity response still leaves a durable execution to cancel."""
    session_id = await seed_conversation(sessions, store)
    jobs, secrets = FakeJobs(), FakeSecrets()
    activities = TaskQaActivities(
        _deps(sessions, store, tmp_path, jobs, secrets),
        None,
        "test",
        "qa-test",
        "https://api.example.test",
        sessions,
    )
    execution = await activities.launch(str(session_id), 1)
    await activities.finish(str(session_id), 1, "", "launch response lost")
    assert execution in jobs.cancelled


async def test_dispatch_retries_same_generation_and_recovers_missing_config(
    sessions, store, tmp_path, monkeypatch
):
    """Reconciliation reuses workflow IDs and isolates deployment and missing config."""
    from unittest.mock import AsyncMock

    from ge_worker import task_qa

    session_id = await seed_conversation(sessions, store)
    async with sessions() as db, db.begin():
        row = await db.get(TaskQaSession, session_id)
        row.status, row.generation = "queued", 0
    client = AsyncMock()
    monkeypatch.setattr(task_qa.activity, "heartbeat", lambda: None)
    activities = TaskQaActivities(
        _deps(sessions, store, tmp_path, FakeJobs(), FakeSecrets()),
        client,
        "test",
        "qa-test",
        "https://api.example.test",
        sessions,
    )
    assert await activities.dispatch() == 1
    assert await activities.dispatch() == 1
    calls = client.start_workflow.call_args_list
    assert calls[0].kwargs["id"] == calls[1].kwargs["id"] == f"task-qa/{session_id}/1"
    activities.deployment = "other-stack"
    assert await activities.dispatch() == 0
    activities.deployment, activities.api_url = "qa-test", ""
    assert await activities.dispatch() == 0
    async with sessions() as db:
        row = await db.get(TaskQaSession, session_id)
        assert row.status == "failed" and "GE_WORKER_TASK_QA_API_URL" in row.error


async def test_poll_revocation_and_rotation_cleanup(
    sessions, store, tmp_path, monkeypatch
):
    """Revocation cancels compute, and a rotation failure still deletes its secret."""
    from unittest.mock import AsyncMock

    import sqlalchemy as sa

    from ge_api.db.tables.task_qa import TaskQaEvent

    session_id = await seed_conversation(sessions, store)
    jobs, secrets = FakeJobs(), FakeSecrets()
    activities = TaskQaActivities(
        _deps(sessions, store, tmp_path, jobs, secrets),
        None,
        "test",
        "qa-test",
        "https://api.example.test",
        sessions,
    )
    execution = await activities.launch(str(session_id), 1)
    await activities.poll(str(session_id), 1, execution)
    assert jobs.cancelled == []
    async with sessions() as db, db.begin():
        settings = await db.get(PluginSettings, "task-qa")
        settings.launch = "off"
    await activities.poll(str(session_id), 1, execution)
    assert jobs.cancelled == [execution]
    monkeypatch.setattr(
        activities, "publish_rotation", AsyncMock(side_effect=RuntimeError("offline"))
    )
    await activities.finish(str(session_id), 1, execution, "revoked")
    assert secrets.deleted == [f"ge-task-qa-{session_id}-1"]
    async with sessions() as db:
        turn = await db.scalar(
            sa.select(TaskQaTurn).where(TaskQaTurn.session_id == session_id)
        )
        event = await db.scalar(
            sa.select(TaskQaEvent).where(TaskQaEvent.turn_id == turn.turn_id)
        )
        assert turn.status == "failed" and event.kind == "failed"
        assert event.payload == {"error": "revoked"}


async def test_slow_evidence_read_does_not_block_stop(sessions, store, monkeypatch):
    """Stop acquires the session while storage waits, and the late result is refused."""
    import asyncio
    import hashlib
    from types import SimpleNamespace

    import pytest
    import sqlalchemy as sa
    from fastapi import HTTPException

    from ge_api.routers import task_qa as routes
    from ge_api.services.task_qa import broker_session
    from ge_api.task_qa_schemas import QaToolCall

    session_id = await seed_conversation(sessions, store)
    async with sessions() as db, db.begin():
        row = await db.get(TaskQaSession, session_id)
        row.status = "running"
        row.token_hash = hashlib.sha256(b"token").hexdigest()
        turn = await db.scalar(
            sa.select(TaskQaTurn).where(TaskQaTurn.session_id == session_id)
        )
        turn.status = "running"
        turn_id = turn.turn_id
    entered, release = asyncio.Event(), asyncio.Event()

    async def slow_read(self, name, arguments):
        """Pause where the real tool awaits remote retained artifacts."""
        entered.set()
        await release.wait()
        return {"text": "late evidence"}

    async def read_tool():
        """Give the request its own transaction, as the API dependency does."""
        async with sessions() as db, db.begin():
            return await routes.runtime_tool(
                session_id,
                1,
                QaToolCall(turn_id=turn_id, name="context", arguments={}),
                db,
                SimpleNamespace(storage=None),
                None,
                None,
                "token",
            )

    async def stop():
        """Take the same session lock used by the user-facing interrupt endpoint."""
        async with sessions() as db, db.begin():
            await broker_session(db, session_id, 1, "token")
            turn = await db.get(TaskQaTurn, turn_id)
            turn.interrupt_requested = True

    monkeypatch.setattr(routes.QaTools, "call", slow_read)
    monkeypatch.setattr(routes, "run_reads", lambda *args: None)
    pending = asyncio.create_task(read_tool())
    try:
        await asyncio.wait_for(entered.wait(), 2)
        await asyncio.wait_for(stop(), 2)
        release.set()
        with pytest.raises(HTTPException, match="no longer active"):
            await pending
    finally:
        release.set()
        pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)


async def test_expired_codex_signin_refreshes_before_conversation_launch(
    sessions, store, tmp_path, monkeypatch
) -> None:
    """A conversation refreshes an expired access token before handing it to the CLI."""
    from ge_core.credentials import oauth_refresh

    now = int(datetime.now(UTC).timestamp())
    original = json.loads(_codex_auth("rt-old"))
    original["tokens"]["access_token"] = _jwt(now - 3600)
    session_id = await seed_conversation(
        sessions,
        store,
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        secret=json.dumps(original),
    )

    async def exchange(url, **kwargs):
        """Return a fresh access token from the synthetic provider."""
        return {
            "access_token": _jwt(now + 86400),
            "refresh_token": "rt-new",
            "id_token": "id-new",
        }

    monkeypatch.setattr(oauth_refresh, "_exchange", exchange)
    jobs, secrets = FakeJobs(), FakeSecrets()
    activities = TaskQaActivities(
        _deps(sessions, store, tmp_path, jobs, secrets),
        None,
        "test",
        "qa-test",
        "https://api.example.test",
        sessions,
    )
    await activities.launch(str(session_id), 1)

    private = json.loads(secrets.versions[f"ge-task-qa-{session_id}-1"][0])
    assert json.loads(private["credential"])["tokens"]["access_token"] == _jwt(
        now + 86400
    )
    assert len(jobs.runs) == 1


@pytest.mark.parametrize("failure", ["OAuthRefreshRefused", "OAuthRefreshUnavailable"])
async def test_conversation_does_not_launch_when_expired_signin_refresh_fails(
    sessions, store, tmp_path, monkeypatch, failure
) -> None:
    """A failed refresh publishes no generation secret and starts no job."""
    from ge_core.credentials import oauth_refresh

    original = json.loads(_codex_auth("rt-old"))
    original["tokens"]["access_token"] = _jwt(int(datetime.now(UTC).timestamp()) - 3600)
    session_id = await seed_conversation(
        sessions,
        store,
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        secret=json.dumps(original),
    )

    async def exchange(url, **kwargs):
        """Simulate the provider refusing or failing the token exchange."""
        raise getattr(oauth_refresh, failure)("synthetic provider failure")

    monkeypatch.setattr(oauth_refresh, "_exchange", exchange)
    jobs, secrets = FakeJobs(), FakeSecrets()
    activities = TaskQaActivities(
        _deps(sessions, store, tmp_path, jobs, secrets),
        None,
        "test",
        "qa-test",
        "https://api.example.test",
        sessions,
    )
    with pytest.raises(getattr(oauth_refresh, failure)):
        await activities.launch(str(session_id), 1)
    assert (jobs.runs, secrets.versions) == ([], {})


async def test_refreshed_signin_is_published_from_generation_envelope(
    sessions, store, tmp_path
):
    """OAuth refresh publication retains the original credential source fence."""
    from test_cli_model_listing import _codex_auth

    from ge_api.db.tables import UserCredential
    from ge_core.models.credential import CredentialKind

    session_id = await seed_conversation(
        sessions,
        store,
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        secret=_codex_auth("rt-seeded"),
    )
    jobs, secrets = FakeJobs(), FakeSecrets()
    activities = TaskQaActivities(
        _deps(sessions, store, tmp_path, jobs, secrets),
        None,
        "test",
        "qa-test",
        "https://api.example.test",
        sessions,
    )
    await activities.launch(str(session_id), 1)
    versions = secrets.versions[f"ge-task-qa-{session_id}-1"]
    handed = json.loads(versions[0])
    versions.append(
        json.dumps({**handed, "credential": _codex_auth("rt-refreshed")}).encode()
    )
    await activities.publish_rotation(str(session_id), 1)
    async with sessions() as db:
        row = await db.get(TaskQaSession, session_id)
        credential = await db.get(UserCredential, row.credential_id)
        assert credential.secret_ref != handed["source_ref"]
        assert (
            json.loads(await store.get(credential.secret_ref))["tokens"][
                "refresh_token"
            ]
            == "rt-refreshed"
        )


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


async def test_stop_racing_with_launch_cancels_the_returned_execution(
    sessions, store, tmp_path, monkeypatch
):
    """An execution returned after Stop is cancelled instead of stored as active."""
    session_id = await seed_conversation(sessions, store)
    jobs, secrets = FakeJobs(), FakeSecrets()
    activities = TaskQaActivities(
        _deps(sessions, store, tmp_path, jobs, secrets),
        None,
        "test",
        "qa-test",
        "https://api.example.test",
        sessions,
    )
    run = jobs.run

    async def stop_during_run(env, *, timeout_seconds, record):
        """Commit the API's stopped-startup state while Cloud Run is launching."""
        execution = await run(env, timeout_seconds=timeout_seconds, record=record)
        async with sessions() as db, db.begin():
            row = await db.get(TaskQaSession, session_id)
            row.status, row.token_hash = "idle", None
        return execution

    monkeypatch.setattr(jobs, "run", stop_during_run)
    assert await activities.launch(str(session_id), 1) == ""
    assert len(jobs.cancelled) == 1
    async with sessions() as db:
        row = await db.get(TaskQaSession, session_id)
        assert row.status == "idle" and row.execution is None
    await activities.finish(str(session_id), 1, "", "")
    assert secrets.deleted == [f"ge-task-qa-{session_id}-1"]


async def test_stop_after_launch_is_cancelled_by_poll(sessions, store, tmp_path):
    """Stop fences a starting container even after its execution was persisted."""
    from ge_core.adapters.cloud_run_jobs import ExecutionState

    session_id = await seed_conversation(sessions, store)
    jobs, secrets = FakeJobs(ExecutionState.RUNNING), FakeSecrets()
    activities = TaskQaActivities(
        _deps(sessions, store, tmp_path, jobs, secrets),
        None,
        "test",
        "qa-test",
        "https://api.example.test",
        sessions,
    )
    execution = await activities.launch(str(session_id), 1)
    async with sessions() as db, db.begin():
        row = await db.get(TaskQaSession, session_id)
        row.status, row.token_hash = "idle", None
    seen = await activities.poll(str(session_id), 1, execution)
    assert jobs.cancelled == [execution]
    assert seen.state is ExecutionState.CANCELLED
    assert await activities.launch(str(session_id), 1) == ""
    assert len(jobs.runs) == 1


async def test_claude_subscription_launch_skips_unsupported_refresh(
    sessions, store, tmp_path
):
    """Raw Anthropic tokens reach conversations without Codex refresh."""
    from ge_core.models.credential import CredentialKind, CredentialProvider

    token = "sk-ant-oat01-" + "A9x_Kd3" * 8
    session_id = await seed_conversation(
        sessions,
        store,
        provider=CredentialProvider.ANTHROPIC,
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        secret=token,
    )
    async with sessions() as db, db.begin():
        row = await db.get(TaskQaSession, session_id)
        settings = await db.get(PluginSettings, "task-qa")
        for picked in (row, settings):
            picked.agent = "claude-code"
            picked.model = "claude-sonnet-5-5"
    jobs, secrets = FakeJobs(), FakeSecrets()
    activities = TaskQaActivities(
        _deps(sessions, store, tmp_path, jobs, secrets),
        None,
        "test",
        "qa-test",
        "https://api.example.test",
        sessions,
    )
    await activities.launch(str(session_id), 1)
    order = SessionOrder.model_validate_json(jobs.runs[0][0][SESSION_ORDER_ENV])
    private = json.loads(secrets.versions[f"ge-task-qa-{session_id}-1"][0])
    assert private["credential"] == token
    assert order.cli == "claude-code" and order.credential.value == "signin"


async def test_a_metering_failure_still_deletes_the_generation_secret(
    sessions, store, tmp_path, monkeypatch
):
    """Security review: closing the usage record never stands between a finished
    generation and its secret's deletion."""
    import ge_worker.task_qa as task_qa

    session_id = await seed_conversation(sessions, store)
    jobs, secrets = FakeJobs(), FakeSecrets()
    activities = TaskQaActivities(
        _deps(sessions, store, tmp_path, jobs, secrets),
        None,
        "test",
        "qa-test",
        "https://api.example.test",
        sessions,
    )
    await activities.launch(str(session_id), 1)

    async def broken(*_args, **_kwargs):
        """A close whose usage books are down."""
        raise RuntimeError("usage books unavailable")

    monkeypatch.setattr(task_qa, "close_cloud_run", broken)
    with pytest.raises(RuntimeError, match="usage books"):
        await activities.finish(str(session_id), 1, "", "")
    assert f"ge-task-qa-{session_id}-1" in secrets.deleted


async def test_a_cancelled_generation_closes_only_once_its_execution_stopped(
    sessions, store, tmp_path
):
    """PR 1048 review: like plugin-run finish, a cancel still stopping is retried, so
    the close carries Cloud Run's own completion time, not the moment of the cancel."""
    from datetime import UTC, datetime

    import sqlalchemy as sa

    from ge_api.db.tables import ComputeUsageAttempt, ComputeUsageClose
    from ge_core.adapters.cloud_run_jobs import ExecutionState

    class SlowStop(FakeJobs):
        """An execution that keeps running for a while after its cancel is accepted."""

        async def cancel(self, name: str) -> None:
            """Accept the cancel; the execution stops later."""
            self.cancelled.append(name)

    session_id = await seed_conversation(sessions, store)
    jobs, secrets = SlowStop(), FakeSecrets()
    activities = TaskQaActivities(
        _deps(sessions, store, tmp_path, jobs, secrets),
        None,
        "test",
        "qa-test",
        "https://api.example.test",
        sessions,
    )
    execution = await activities.launch(str(session_id), 1)
    key = f"task_qa:{session_id}:1"

    async def close():
        """The generation's close, if written."""
        async with sessions() as db:
            return await db.scalar(
                sa.select(ComputeUsageClose)
                .join(ComputeUsageAttempt)
                .where(ComputeUsageAttempt.attempt_key == key)
            )

    with pytest.raises(RuntimeError, match="still stopping"):
        await activities.finish(str(session_id), 1, execution, "workflow cancelled")
    assert await close() is None
    assert f"ge-task-qa-{session_id}-1" not in secrets.deleted

    stopped = datetime(2026, 10, 18, 12, 0, 40, tzinfo=UTC)
    jobs.state, jobs.completion_time = ExecutionState.CANCELLED, stopped
    jobs.start_time = datetime(2026, 10, 18, 12, tzinfo=UTC)
    await activities.finish(str(session_id), 1, execution, "workflow cancelled")
    assert (await close()).ended_at == stopped
    assert f"ge-task-qa-{session_id}-1" in secrets.deleted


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


async def test_a_failed_route_release_still_deletes_the_generation_secret(
    sessions, store, tmp_path
) -> None:
    """A database error releasing the route never leaves the generation's secret,
    which holds its key, behind."""
    session_id = await seed_conversation(sessions, store)
    async with sessions() as db:
        analysis_id = await db.scalar(sa.select(Analysis.analysis_id))
    gateway, secrets = FakeGateway(), FakeSecrets()
    await _route(sessions, analysis_id, gateway, run_id=session_id)
    deps = dataclasses.replace(
        _deps(sessions, store, tmp_path, FakeJobs(), secrets),
        gateway=gateway,
        byok_enabled=True,
    )
    activities = TaskQaActivities(
        deps, None, "test", "qa-test", "https://api.example.test", sessions
    )
    launched = await activities.launch(str(session_id), 1)

    async def broken(_session_id: str, _generation: int) -> None:
        """Stand in for a release whose database call fails."""
        raise RuntimeError("database unavailable")

    activities._release_gateway = broken  # type: ignore[method-assign]
    with pytest.raises(RuntimeError, match="database unavailable"):
        await activities.finish(str(session_id), 1, launched, "")

    assert f"ge-task-qa-{session_id}-1" in secrets.deleted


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


async def test_a_generations_release_holds_one_connection(
    sessions, store, tmp_path
) -> None:
    """The finish's route release runs in the session that holds the conversation's
    lock, so concurrent finishes never wait on the pool for a second connection."""
    session_id = await seed_conversation(sessions, store)
    async with sessions() as db:
        analysis_id = await db.scalar(sa.select(Analysis.analysis_id))
    gateway = FakeGateway()
    await _route(sessions, analysis_id, gateway, run_id=session_id)
    deps = dataclasses.replace(
        _deps(sessions, store, tmp_path, FakeJobs(), FakeSecrets()),
        gateway=gateway,
        byok_enabled=True,
    )
    activities = TaskQaActivities(
        deps, None, "test", "qa-test", "https://api.example.test", sessions
    )
    await activities.launch(str(session_id), 1)
    peak = _PeakSessions(sessions)
    activities.deps = dataclasses.replace(deps, sessions=peak)

    await activities._release_gateway(str(session_id), 1)

    assert peak.peak == 1 and len(gateway.released) == 1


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


# Review (module size): the release tests below share this module's
# `_launched_generation` and `FakeGateway` and extend the finish tests above them; no
# rule caps a test module's size, and a split would only move those imports.
async def test_a_refused_revoke_makes_the_release_step_raise_until_the_gateway_answers(
    sessions, store, tmp_path
) -> None:
    """Finish files the generation and drops its secret even when the gateway refuses
    the revoke; the step after it raises until the key is revoked, then revokes once."""

    class Flaky(FakeGateway):
        """A gateway that refuses revokes until told otherwise."""

        refuse = True

        async def release(self, route):  # noqa: ANN001, ANN202
            """Refuse while `refuse` holds."""
            if self.refuse:
                raise OSError("gateway unavailable")
            await super().release(route)

    gateway = Flaky()
    activities, session_id, launched = await _launched_generation(
        sessions, store, tmp_path, gateway
    )
    await activities.finish(str(session_id), 1, launched, "")

    with pytest.raises(RuntimeError, match="not revoked"):
        await activities.release_gateway(str(session_id), 1)
    gateway.refuse = False
    await activities.release_gateway(str(session_id), 1)
    await activities.release_gateway(str(session_id), 1)

    async with sessions() as db:
        route = await db.get(PluginRunGatewayRoute, (session_id, DEFAULT_ROLE))
    assert route is not None and route.released_at is not None
    assert len(gateway.released) == 1


@pytest.mark.parametrize(
    ("lost", "errors"),
    [(None, [0, 0, 0, 0, 0, 1, 1, 1]), (6, [0, 0, 0, 0, 0, 1, 1])],
)
async def test_a_key_live_at_the_release_steps_ceiling_logs_one_error(
    sessions, store, tmp_path, caplog, lost, errors
) -> None:
    """The sixth try (after waits of 2, 4, 8, 16 and 32 s) logs the one ERROR for a key
    the gateway keeps refusing; if that try is lost unlogged, the next one does."""
    import logging

    from retrying_activity import RetryingActivity

    class Unreachable(FakeGateway):
        """A gateway whose revoke always fails."""

        async def release(self, route):  # noqa: ANN001, ANN202
            """Fail the revoke."""
            raise OSError("gateway unavailable")

    activities, session_id, launched = await _launched_generation(
        sessions, store, tmp_path, Unreachable()
    )
    await activities.finish(str(session_id), 1, launched, "")
    retries, errors_after = RetryingActivity(), []
    caplog.clear()
    for attempt in (n for n in range(1, 9) if n != lost):
        with pytest.raises(RuntimeError, match="not revoked"):
            await retries.attempt(
                attempt, activities.release_gateway, str(session_id), 1
            )
        errors_after.append(sum(r.levelno == logging.ERROR for r in caplog.records))

    assert errors_after == errors
    error = next(r for r in caplog.records if r.levelno == logging.ERROR)
    assert "requires operator attention" in error.getMessage()
    assert str(session_id) in error.getMessage()


async def test_a_conversations_release_asks_for_the_cleanup_of_a_revoked_logins_entry(
    sessions, store, tmp_path, cleanup_asks
) -> None:
    """The generation that held a revoked login's entry last deletes none as its key is
    revoked and asks for a cleanup, as a plugin run does; the sweep removes it."""
    from ge_api.db.background import drain_beside
    from ge_api.services.gateway_login_models import sweep_stale_login_models

    gateway = FakeGateway()
    activities, session_id, launched = await _launched_generation(
        sessions, store, tmp_path, gateway
    )
    async with sessions() as db, db.begin():
        credential_id = await db.scalar(sa.select(Analysis.credential_id))
        credential = await db.get(UserCredential, credential_id)
        credential.revoked_at = datetime.now(UTC)
    cleanup_asks.clear()

    await activities.finish(str(session_id), 1, launched, "")
    await activities.release_gateway(str(session_id), 1)
    await drain_beside()
    assert cleanup_asks
    assert gateway.forgotten == []
    async with sessions() as db, db.begin():
        removed = await sweep_stale_login_models(db, gateway)

    assert (removed, gateway.forgotten) == (1, ["ge-own-test-gpt-6-luna"])


async def test_the_release_step_leaves_a_newer_generations_key_alone(
    sessions, store, tmp_path
) -> None:
    """A superseded generation's release step revokes nothing and raises nothing: the
    newer generation holds the key and revokes it at its own finish."""
    gateway = FakeGateway()
    activities, session_id, _ = await _launched_generation(
        sessions, store, tmp_path, gateway
    )
    async with sessions() as db, db.begin():
        row = await db.get(TaskQaSession, session_id)
        row.generation, row.status = 2, "starting"

    await activities.release_gateway(str(session_id), 1)

    assert gateway.released == []


async def test_the_release_step_leaves_another_stacks_conversation_alone(
    sessions, store, tmp_path
) -> None:
    """A conversation another stack owns keeps its key: this stack's step returns
    before it reads the route."""
    gateway = FakeGateway()
    activities, session_id, _ = await _launched_generation(
        sessions, store, tmp_path, gateway
    )
    async with sessions() as db, db.begin():
        row = await db.get(TaskQaSession, session_id)
        row.deployment = "another-stack"

    await activities.release_gateway(str(session_id), 1)

    assert gateway.released == []


async def test_a_generation_on_an_api_key_with_no_route_never_reaches_a_secret(
    sessions, store, tmp_path
):
    """A session created before routes were required has an API key and no route: its
    generation is refused, with no secret and no execution."""
    session_id = await seed_conversation(sessions, store, routed=False)
    jobs, secrets = FakeJobs(), FakeSecrets()
    activities = TaskQaActivities(
        _deps(sessions, store, tmp_path, jobs, secrets),
        None,
        "test",
        "qa-test",
        "https://api.example.test",
        sessions,
    )

    with pytest.raises(ValueError, match="only through the gateway"):
        await activities.launch(str(session_id), 1)

    assert (secrets.versions, jobs.runs) == ({}, [])


async def test_each_generation_runs_on_its_own_gateway_key_and_only_the_last_revokes(
    sessions, store, tmp_path
):
    """A gateway-routed conversation hands each generation a freshly minted key in
    its secret; a superseded generation's finish leaves the newer key alone."""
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
    activities = TaskQaActivities(
        deps, None, "test", "qa-test", "https://api.example.test", sessions
    )

    first = await activities.launch(str(session_id), 1)
    async with sessions() as db, db.begin():
        row = await db.get(TaskQaSession, session_id)
        row.generation, row.status = 2, "starting"
    second = await activities.launch(str(session_id), 2)
    handed = [
        json.loads(secrets.versions[f"ge-task-qa-{session_id}-{n}"][0])["credential"]
        for n in (1, 2)
    ]
    await activities.finish(str(session_id), 1, first, "")

    assert handed == ["sk-run-key", "sk-run-key"]
    orders = [
        SessionOrder.model_validate_json(env[SESSION_ORDER_ENV]) for env, _ in jobs.runs
    ]
    assert [order.gateway_base_url for order in orders] == [
        "https://gateway.example"
    ] * 2
    assert len(gateway.prepared) == 2 and gateway.released == []
    await activities.finish(str(session_id), 2, second, "")
    ((released,),) = [gateway.released]
    assert released.key_alias == f"ge-job-{session_id}"
    async with sessions() as db:
        route = await db.get(PluginRunGatewayRoute, (session_id, DEFAULT_ROLE))
    assert route is not None and route.released_at is not None
