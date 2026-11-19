"""Conversation generations are isolated from other workers and container leases."""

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
from test_cli_model_listing import _codex_auth, _jwt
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

from ge_api.db.tables import (
    Analysis,
    PluginRunGatewayRoute,
    PluginSettings,
    User,
    UserCredential,
)
from ge_api.db.tables.task_qa import TaskQaSession, TaskQaTurn
from ge_api.services.credentials import CredentialUnusable
from ge_core.models.credential import CredentialKind
from ge_core.plugin_session import SESSION_ORDER_ENV, SessionOrder
from ge_core.run_plugins import DEFAULT_ROLE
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
    [(LAUNCHER, True, False), (ADMIN, True, True), ("credential", False, True)],
)
async def test_lost_access_marks_exactly_the_rows_their_polls_would_stop(
    sessions, store, revoked, run_stops, session_stops
) -> None:
    """Revoking sends no event, and each poll is what stops the execution, so the sweep
    asks the polls' own question; a wake then runs that poll."""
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
    assert await service.mark_revoked_runs() == ([], [])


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


async def test_the_sweep_stops_lost_access_before_it_calls_batch() -> None:
    """A Batch outage cannot hold back a revocation or a local exit; each table gets
    its own wake."""
    run, conversation, local = uuid4(), uuid4(), uuid4()
    calls: list[Any] = []
    activities: Any = JobActivities.__new__(JobActivities)
    activities._service = SimpleNamespace(
        mark_revoked_runs=AsyncMock(return_value=([run], [conversation])),
        mark_exited_supervisors=AsyncMock(return_value=[local]),
        mark_batch_looks=AsyncMock(side_effect=ConnectionError("batch down")),
    )

    async def wake(ids: list[Any], table: Any = JOBS) -> int:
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


async def _seed_expiring_conversation(
    sessions, store, *, hours: float = 3.0
) -> tuple[UUID, UUID, datetime]:
    """Seed an `OAUTH_SUBSCRIPTION` Task QA session expiring in *hours*."""
    session_id = await seed_conversation(
        sessions,
        store,
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        secret=_codex_auth("rt-expiring"),
    )
    expires_at = datetime.now(UTC) + timedelta(hours=hours)
    async with sessions() as db, db.begin():
        row = await db.get_one(TaskQaSession, session_id)
        credential_id = row.credential_id
        assert credential_id is not None
        await db.execute(
            sa.update(UserCredential)
            .where(UserCredential.credential_id == credential_id)
            .values(expires_at=expires_at)
        )
    return session_id, credential_id, expires_at


def _timer_durations(events: Any) -> list[float]:
    """Seconds of every `TimerStarted` command recorded in *events*."""
    return [
        e.timer_started_event_attributes.start_to_fire_timeout.ToTimedelta().total_seconds()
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

    session_id, _, _ = await _seed_expiring_conversation(sessions, store, hours=3.0)
    jobs, secrets = FakeJobs(), FakeSecrets()
    first_poll = asyncio.Event()
    polls = 0

    async with await WorkflowEnvironment.start_time_skipping() as env:
        queue = f"task-qa-expiry-{uuid4()}"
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
    assert polls == 2
    assert secrets.deleted == [f"ge-task-qa-{session_id}-1"]
    async with sessions() as db:
        row = await db.get_one(TaskQaSession, session_id)
    assert row.execution is not None and set(jobs.cancelled) == {row.execution}
    assert row.status == "failed"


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
        _deps(sessions, store, tmp_path, jobs, secrets),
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


async def test_a_refreshed_credential_rearms_the_deadline_to_the_new_expiry(
    sessions, store, tmp_path
) -> None:
    """When background refresh extends `expires_at`, the first deadline's poll keeps the
    session running and re-arms one new deadline at the refreshed `expires_at`."""
    import asyncio

    from temporalio import activity
    from temporalio.testing import WorkflowEnvironment
    from temporalio.worker import UnsandboxedWorkflowRunner, Worker

    from ge_worker.workflows.task_qa import TaskQaWorkflow

    session_id, credential_id, first_expiry = await _seed_expiring_conversation(
        sessions, store, hours=3.0
    )
    refreshed_expiry = first_expiry + timedelta(hours=2)
    jobs, secrets = FakeJobs(), FakeSecrets()
    poll_events = [asyncio.Event(), asyncio.Event()]
    polls = 0

    async with await WorkflowEnvironment.start_time_skipping() as env:
        queue = f"task-qa-rearm-{uuid4()}"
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
            await asyncio.wait_for(poll_events[0].wait(), timeout=5)
            async with sessions() as db, db.begin():
                await db.execute(
                    sa.update(UserCredential)
                    .where(UserCredential.credential_id == credential_id)
                    .values(expires_at=refreshed_expiry)
                )
            await env.sleep(timedelta(hours=3, minutes=15))
            await asyncio.wait_for(poll_events[1].wait(), timeout=5)
            assert jobs.cancelled == []
            await asyncio.wait_for(handle.result(), timeout=5)
            events = (await handle.fetch_history()).events

    timers = _timer_durations(events)
    assert len(timers) == 2 and all(t > 3600 for t in timers)
    async with sessions() as db:
        row = await db.get_one(TaskQaSession, session_id)
    assert row.execution is not None and set(jobs.cancelled) == {row.execution}


import asyncio as _asyncio  # noqa: E402

from temporalio import workflow as _workflow  # noqa: E402

from ge_core.adapters.cloud_run_jobs import (  # noqa: E402
    ExecutionState as _ExecutionState,
)
from ge_worker.plugin_runs import Seen as _Seen  # noqa: E402
from ge_worker.workflows.retry import (  # noqa: E402
    ONE_ATTEMPT as _ONE_ATTEMPT,
)
from ge_worker.workflows.retry import (  # noqa: E402
    STEP_RETRY as _STEP_RETRY,
)
from ge_worker.workflows.task_qa import (  # noqa: E402
    RELEASE_GATEWAY as _RELEASE_GATEWAY,
)
from ge_worker.workflows.task_qa import (  # noqa: E402
    TIMERLESS_WAITS as _TIMERLESS_WAITS,
)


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
    poll_events = [asyncio.Event(), asyncio.Event()]
    polls = 0

    async with await WorkflowEnvironment.start_time_skipping() as env:
        queue = f"task-qa-adopt-{uuid4()}"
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
                    wake_expiring_sessions_beside(
                        sessions, "qa-test", job_activities.wake
                    )
                    await asyncio.wait_for(poll_events[1].wait(), timeout=5)
                    assert jobs.cancelled == []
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

    async def wake(ids: list[UUID], table: Any = JOBS) -> int:
        """Record the woken session IDs and signal completion."""
        woken_calls.append((ids, table))
        retried.set()
        return len(ids)

    try:
        wake_expiring_sessions_beside(flaky_sessions, "qa-test", wake)
        await asyncio.wait_for(retried.wait(), timeout=5)
    finally:
        await background.stop_beside()

    assert attempts >= 2
    assert woken_calls == [([session_id], TASK_QA)]
    async with sessions() as db:
        row = await db.get_one(TaskQaSession, session_id)
    assert row.look_at is not None
