"""Command wake durability, authorization and quiet-stream database boundaries."""

import asyncio
import importlib.util
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_task_qa_api import ADMIN, message, runtime
from test_task_qa_api import qa as qa  # noqa: F401

from ge_api.db.tables import PluginSettings, Task, User, UserCredential
from ge_api.db.tables.task_qa import TaskQaSession, TaskQaTurn
from ge_api.services import task_qa_commands as commands
from ge_api.services.task_qa import append_event
from ge_api.services.task_share_invalidation import TaskShareAuthorizationListener
from ge_api.services.trial_stream_auth_cache import TrialStreamAuthorizationCache
from ge_api.testing import as_user
from ge_core.ports.identity import Role


def test_command_migration_follows_display_revision():
    """The single schema head contains the display and QA command revisions."""
    path = Path("services/api/migrations/versions/20261105_task_qa_commands.py")
    spec = importlib.util.spec_from_file_location("task_qa_command_migration", path)
    assert spec is not None and spec.loader is not None
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    display_path = Path(
        "services/api/migrations/versions/20261105_display_queue_wakes.py"
    )
    display_spec = importlib.util.spec_from_file_location(
        "display_wake_migration", display_path
    )
    assert display_spec is not None and display_spec.loader is not None
    display = importlib.util.module_from_spec(display_spec)
    display_spec.loader.exec_module(display)
    config = Config("services/api/alembic.ini")
    config.set_main_option("script_location", "services/api/migrations")
    scripts = ScriptDirectory.from_config(config)
    heads = scripts.get_heads()
    assert len(heads) == 1
    lineage = [
        revision.revision for revision in scripts.iterate_revisions(heads[0], "base")
    ]
    assert lineage.index(migration.revision) < lineage.index(display.revision)
    assert migration.down_revision == display.revision


@pytest.fixture
async def session(isolated_engine):
    """Use real commits so PostgreSQL NOTIFY crosses an actual transaction boundary."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    async with factory() as db:
        yield db


@pytest.fixture
async def active(client, session, qa, api_app, isolated_engine):  # noqa: F811
    """A committed active turn and its current generation capability."""
    api_app.state.sessionmaker = async_sessionmaker(
        isolated_engine, expire_on_commit=False
    )
    row, _ = qa
    turn, _ = await message(client, row)
    path, headers = await runtime(session, row)
    assert (await client.post(path + "/next", headers=headers)).status_code == 200
    await session.commit()
    return UUID(row["session_id"]), UUID(turn["turn_id"]), headers


@pytest.fixture
async def frames(session, active, isolated_engine):
    """Use real authorization snapshots and track open database sessions."""
    session_id, _, headers = active
    state = {"opened": 0, "reads": 0}
    snapshots = async_sessionmaker(isolated_engine, expire_on_commit=False)

    @asynccontextmanager
    async def factory():
        """Track whether the generator retains its session across emitted frames."""
        state["opened"] += 1
        state["reads"] += 1
        try:
            async with snapshots() as db:
                yield db
        finally:
            state["opened"] -= 1

    request = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace()),
        is_disconnected=AsyncMock(return_value=False),
    )
    listener = TaskShareAuthorizationListener(
        isolated_engine.url.render_as_string(hide_password=False),
        TrialStreamAuthorizationCache(),
        channels={commands.COMMAND_CHANNEL: commands.command_wakes.receive},
    )
    await listener.start()
    iterator = commands.command_frames(
        request, factory, session_id, 1, headers["X-QA-Capability"]
    )
    try:
        yield iterator, state
    finally:
        await iterator.aclose()
        await listener.close()


async def test_keepalive_never_reads_or_holds_a_database_session(frames, monkeypatch):
    """Repeated wire keepalives keep the initial authoritative snapshot unchanged."""
    monkeypatch.setattr(commands, "KEEPALIVE_SECONDS", 0.001)
    iterator, state = frames
    ready = await anext(iterator)
    assert ready.startswith("event: ready\n") and '"command": "turn"' in ready
    assert state == {"opened": 0, "reads": 1}
    for _ in range(3):
        assert await anext(iterator) == ": keepalive\n\n"
        assert state == {"opened": 0, "reads": 1}


async def test_running_stop_wakes_without_a_transcript_event(
    client, session, active, frames
):
    """Stop changes the command revision even though no transcript event is appended."""
    session_id, _, _ = active
    iterator, state = frames
    initial = await anext(iterator)
    sequence = await session.scalar(
        sa.select(TaskQaSession.next_sequence).where(
            TaskQaSession.session_id == session_id
        )
    )
    response = await client.post(
        f"/task-qa/sessions/{session_id}/interrupt", headers=as_user(ADMIN)
    )
    assert response.status_code == 200
    await session.commit()
    update = await asyncio.wait_for(anext(iterator), 1)
    assert '"command": "interrupt"' in update and initial != update
    assert (
        await session.scalar(
            sa.select(TaskQaSession.next_sequence).where(
                TaskQaSession.session_id == session_id
            )
        )
        == sequence
    )
    assert state["opened"] == 0


async def test_a_new_turn_wakes_an_idle_running_session(
    client, session, qa, isolated_engine
):
    """A committed turn insert wakes the already-subscribed idle runtime."""
    row, _ = qa
    session_id = UUID(row["session_id"])
    path, headers = await runtime(session, row)
    assert (await client.post(path + "/next", headers=headers)).json() == {
        "command": "idle"
    }
    await session.commit()
    listener = TaskShareAuthorizationListener(
        isolated_engine.url.render_as_string(hide_password=False),
        TrialStreamAuthorizationCache(),
        channels={commands.COMMAND_CHANNEL: commands.command_wakes.receive},
    )
    await listener.start()
    request = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace()),
        is_disconnected=AsyncMock(return_value=False),
    )
    iterator = commands.command_frames(
        request,
        async_sessionmaker(isolated_engine, expire_on_commit=False),
        session_id,
        1,
        headers["X-QA-Capability"],
    )
    try:
        assert '"command": "idle"' in await anext(iterator)
        turn, _ = await message(client, row)
        await session.commit()
        update = await asyncio.wait_for(anext(iterator), 1)
        assert '"command": "turn"' in update
        assert turn["turn_id"] in update
        assert (
            await session.get(TaskQaSession, session_id, populate_existing=True)
        ).status == "running"
    finally:
        await iterator.aclose()
        await listener.close()


@pytest.mark.parametrize(
    "change", ["role", "user", "credential", "settings", "evidence", "generation"]
)
async def test_quiet_stream_rechecks_every_revocation_source(
    session, active, frames, change
):
    """A committed authority change closes a quiet stream through existing gates."""
    session_id, _, _ = active
    iterator, _ = frames
    await anext(iterator)
    row = await session.get(TaskQaSession, session_id)
    revision = row.command_revision
    if change == "role":
        await session.execute(
            sa.update(User).where(User.user_id == ADMIN).values(role=Role.CONTRIBUTOR)
        )
    elif change == "user":
        await session.execute(
            sa.update(User).where(User.user_id == ADMIN).values(is_active=False)
        )
    elif change == "credential":
        await session.execute(
            sa.update(UserCredential)
            .where(UserCredential.credential_id == row.credential_id)
            .values(revoked_at=datetime.now(UTC))
        )
    elif change == "settings":
        await session.execute(
            sa.update(PluginSettings)
            .where(PluginSettings.plugin == row.plugin)
            .values(launch="off")
        )
    elif change == "evidence":
        await session.execute(
            sa.update(Task)
            .where(Task.task_id == UUID(row.context["task_ids"][0]))
            .values(digest="sha256:" + "a" * 64)
        )
    else:
        row.generation += 1
    await session.commit()
    current_revision = await session.scalar(
        sa.select(TaskQaSession.command_revision).where(
            TaskQaSession.session_id == session_id
        )
    )
    assert (
        (current_revision > revision)
        if change == "generation"
        else (current_revision == revision)
    )
    assert (
        await asyncio.wait_for(anext(iterator), 1) == "event: unavailable\ndata: {}\n\n"
    )


async def test_credential_expiry_is_a_deadline_without_a_revision_write(
    session, active, frames, monkeypatch
):
    """A controlled clock expires a quiet stream after its ready snapshot."""
    from ge_api.services import task_qa

    clock = SimpleNamespace(now=datetime.now(UTC))

    class Clock(datetime):
        """Advance stream expiry only after its authoritative ready snapshot."""

        @classmethod
        def now(cls, tz=None):
            """Share the controlled instant with stream and credential checks."""
            return clock.now

    real_health = task_qa.credential_health

    def health(credential):
        """Keep the real credential policy while controlling its observation time."""
        return real_health(credential, now=clock.now)

    session_id, _, _ = active
    row = await session.get(TaskQaSession, session_id)
    expiry = clock.now + timedelta(days=1)
    observer = uuid4()
    with commands.command_wakes.subscribe(observer) as updated:
        commands.command_wakes.identify(observer, {f"credential:{row.credential_id}"})
        await session.execute(
            sa.update(UserCredential)
            .where(UserCredential.credential_id == row.credential_id)
            .values(expires_at=expiry)
        )
        await session.commit()
        await asyncio.wait_for(updated.wait(), 1)
    monkeypatch.setattr(commands, "datetime", Clock)
    monkeypatch.setattr(task_qa, "credential_health", health)
    monkeypatch.setattr(commands, "KEEPALIVE_SECONDS", 0)
    iterator, state = frames
    assert (await anext(iterator)).startswith("event: ready")
    assert await anext(iterator) == ": keepalive\n\n"
    assert state["reads"] == 1
    clock.now = expiry + timedelta(seconds=1)
    assert await anext(iterator) == "event: unavailable\ndata: {}\n\n"
    assert state["reads"] == 2


async def test_reconnect_snapshot_catches_commands_without_relying_on_a_notice(
    session, active, frames
):
    """A new subscription sees durable Stop even when its notification was missed."""
    _, turn_id, _ = active
    await session.execute(
        sa.update(TaskQaTurn)
        .where(TaskQaTurn.turn_id == turn_id)
        .values(interrupt_requested=True)
    )
    await session.commit()
    iterator, _ = frames
    assert '"command": "interrupt"' in await anext(iterator)


@pytest.mark.parametrize("commit", [False, True])
async def test_only_committed_commands_notify_and_text_does_not(
    session, active, isolated_engine, commit
):
    """Postgres publishes Stop at commit; text ingestion never changes command state."""
    session_id, turn_id, _ = active
    wakes = commands.CommandWakes()
    listener = TaskShareAuthorizationListener(
        isolated_engine.url.render_as_string(hide_password=False),
        TrialStreamAuthorizationCache(),
        channels={commands.COMMAND_CHANNEL: wakes.receive},
    )
    await listener.start()
    try:
        with wakes.subscribe(session_id) as wake:
            row = await session.get(TaskQaSession, session_id, populate_existing=True)
            revision = row.command_revision
            await append_event(
                session, row, "text", {"text": "answer"}, turn_id=turn_id
            )
            await session.commit()
            assert (
                await session.scalar(
                    sa.select(TaskQaSession.command_revision).where(
                        TaskQaSession.session_id == session_id
                    )
                )
                == revision
            )
            assert not wake.is_set()
            await session.execute(
                sa.update(TaskQaTurn)
                .where(TaskQaTurn.turn_id == turn_id)
                .values(interrupt_requested=True)
            )
            assert not wake.is_set()
            await (session.commit() if commit else session.rollback())
            if commit:
                await asyncio.wait_for(wake.wait(), 1)
            else:
                with pytest.raises(TimeoutError):
                    await asyncio.wait_for(wake.wait(), 0.02)
    finally:
        await listener.close()


async def test_generation_terminal_time_survives_sparse_runtime_activity(
    session, active
):
    """Terminal timing follows state transitions despite sparse broker activity."""
    session_id, _, _ = active
    old = datetime.now(UTC) - timedelta(minutes=8)
    await session.execute(
        sa.update(TaskQaSession)
        .where(TaskQaSession.session_id == session_id)
        .values(heartbeat_at=old, status="failed")
    )
    await session.commit()
    row = await session.get(TaskQaSession, session_id, populate_existing=True)
    assert row.execution_ended_at > old + timedelta(minutes=7)
    assert row.heartbeat_at == old
    row.generation += 1
    row.status = "starting"
    await session.commit()
    await session.refresh(row)
    assert row.execution_ended_at is None


async def test_subscription_precedes_snapshot_and_reconnect_resync(monkeypatch):
    """A notice arriving during a snapshot survives and reconnect wakes every stream."""
    session_id = uuid4()
    reads = []

    @asynccontextmanager
    async def factory():
        """No database is needed to exercise the subscribe/read race."""
        yield None

    async def snapshot(*args):
        """Simulate a command committing immediately after the first read."""
        reads.append(True)
        assert session_id in commands.command_wakes.streams
        if len(reads) == 1:
            commands.command_wakes.receive(
                None, 0, commands.COMMAND_CHANNEL, str(session_id)
            )
        return {"revision": len(reads), "command": "idle"}, None

    monkeypatch.setattr(commands, "command_snapshot", snapshot)
    request = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace()),
        is_disconnected=AsyncMock(return_value=False),
    )
    iterator = commands.command_frames(request, factory, session_id, 1, "token")
    try:
        assert '"revision": 1' in await anext(iterator)
        assert '"revision": 2' in await anext(iterator)
        commands.command_wakes.resync()
        assert '"revision": 3' in await anext(iterator)
    finally:
        await iterator.aclose()


def test_auth_hints_scope_known_sessions_and_wake_unidentified_subscribers():
    """User, credential and plugin changes do not wake identified unrelated chats."""
    wakes = commands.CommandWakes()
    owner, other, pending = uuid4(), uuid4(), uuid4()
    with (
        wakes.subscribe(owner) as mine,
        wakes.subscribe(other) as unrelated,
        wakes.subscribe(pending) as unknown,
    ):
        wakes.identify(owner, {"user:owner", "credential:one", "plugin:qa"})
        wakes.identify(other, {"user:other", "credential:two", "plugin:builder"})
        for subject in ("user:owner", "credential:one", "plugin:qa"):
            wakes.receive(None, 0, commands.COMMAND_CHANNEL, subject)
            assert mine.is_set() and unknown.is_set() and not unrelated.is_set()
            mine.clear()
            unknown.clear()
        wakes.resync()
        assert mine.is_set() and unknown.is_set() and unrelated.is_set()


def test_conversation_streams_hear_hints_but_not_command_revisions():
    """A page stream wants access changes only; a runtime stream still hears both."""
    wakes = commands.CommandWakes()
    session_id = uuid4()
    with (
        wakes.subscribe(session_id) as runtime,
        wakes.subscribe(session_id, auth_only=True) as page,
    ):
        wakes.identify(session_id, {"user:owner"})
        wakes.receive(None, 0, commands.COMMAND_CHANNEL, str(session_id))
        assert runtime.is_set() and not page.is_set()
        runtime.clear()
        wakes.receive(None, 0, commands.COMMAND_CHANNEL, "user:owner")
        assert runtime.is_set() and page.is_set()
        runtime.clear()
        page.clear()
        wakes.resync()
        assert runtime.is_set() and page.is_set()
    assert wakes.streams == {} and wakes.subjects == {}


@pytest.mark.parametrize("timing", ["snapshot", "reconnect"])
async def test_revocation_during_subscription_or_listener_gap_is_not_lost(
    monkeypatch, timing
):
    """Auth hints and listener resync reread access even without a command revision."""
    from fastapi import HTTPException

    session_id = uuid4()
    reads = []

    @asynccontextmanager
    async def factory():
        """Model a fresh authorization transaction per wake."""
        yield None

    async def snapshot(*args):
        """Commit revocation just after the first snapshot read the prior authority."""
        reads.append(True)
        if len(reads) > 1:
            raise HTTPException(403, "Owner is inactive")
        if timing == "snapshot":
            commands.command_wakes.receive(
                None, 0, commands.COMMAND_CHANNEL, "user:owner"
            )
        commands.command_wakes.identify(session_id, {"user:owner"})
        return {"revision": 1, "command": "idle"}, None

    monkeypatch.setattr(commands, "command_snapshot", snapshot)
    request = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace()),
        is_disconnected=AsyncMock(return_value=False),
    )
    iterator = commands.command_frames(request, factory, session_id, 1, "capability")
    try:
        assert '"revision": 1' in await anext(iterator)
        if timing == "reconnect":
            commands.command_wakes.resync()
        assert await anext(iterator) == "event: unavailable\ndata: {}\n\n"
        assert len(reads) == 2
    finally:
        await iterator.aclose()


@pytest.mark.parametrize(
    "generation,capability", [(1, "wrong"), (2, "private-capability")]
)
async def test_get_events_rejects_a_foreign_capability_or_generation(
    client, active, generation, capability
):
    """GET command SSE keeps POST transcript ingestion's capability boundary."""
    session_id, _, _ = active
    response = await client.get(
        f"/task-qa/runtime/{session_id}/{generation}/events",
        headers={"X-QA-Capability": capability},
    )
    assert response.status_code == 401


async def test_get_events_streams_ready_for_an_authorized_runtime(api_app, active):
    """The FastAPI route sends an authorized ready frame and streaming headers."""
    session_id, turn_id, headers = active
    path = f"/task-qa/runtime/{session_id}/1/events"
    disconnect = asyncio.Event()
    messages = []
    received_request = False

    async def receive():
        """Disconnect immediately after the first response body."""
        nonlocal received_request
        if not received_request:
            received_request = True
            return {"type": "http.request", "body": b"", "more_body": False}
        await disconnect.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        """Capture the HTTP response without buffering the ongoing stream."""
        messages.append(message)
        if message["type"] == "http.response.body" and message.get("body"):
            disconnect.set()

    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": [
            (key.lower().encode(), value.encode()) for key, value in headers.items()
        ],
        "client": ("127.0.0.1", 12345),
        "server": ("testserver", 80),
        "root_path": "",
    }
    await asyncio.wait_for(api_app(scope, receive, send), timeout=5)

    start = next(
        message for message in messages if message["type"] == "http.response.start"
    )
    response_headers = dict(start["headers"])
    assert start["status"] == 200
    assert response_headers[b"content-type"].startswith(b"text/event-stream")
    assert response_headers[b"cache-control"] == b"private, no-store"
    assert response_headers[b"x-accel-buffering"] == b"no"
    body = b"".join(message.get("body", b"") for message in messages)
    assert body.startswith(b"event: ready\n")
    assert b'"command": "turn"' in body
    assert str(turn_id).encode() in body


async def test_auth_source_write_does_not_wait_for_a_locked_chat_row(
    isolated_engine, session, active
):
    """Revocation commits while another transaction locks the conversation."""
    session_id, _, _ = active
    revision = await session.scalar(
        sa.select(TaskQaSession.command_revision).where(
            TaskQaSession.session_id == session_id
        )
    )
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as locked, locked.begin():
        await asyncio.wait_for(
            locked.scalar(
                sa.select(TaskQaSession)
                .where(TaskQaSession.session_id == session_id)
                .with_for_update()
            ),
            1,
        )
        async with factory() as auth, auth.begin():
            await asyncio.wait_for(
                auth.execute(
                    sa.update(User).where(User.user_id == ADMIN).values(is_active=False)
                ),
                1,
            )
    assert (
        await session.scalar(
            sa.select(TaskQaSession.command_revision).where(
                TaskQaSession.session_id == session_id
            )
        )
        == revision
    )


async def test_listener_unavailable_refuses_a_new_stream_before_database_access():
    """Unavailable LISTEN refuses reconnects before any database access."""
    from ge_api.routers.task_qa import runtime_commands

    def factory():
        """Fail if the route tries to read before checking listener availability."""
        raise AssertionError("A reconnect attempted a database read")

    state = SimpleNamespace(
        sessionmaker=factory,
        trial_stream_authorization_listener=SimpleNamespace(connected=False),
    )
    request = SimpleNamespace(app=SimpleNamespace(state=state))
    response = await runtime_commands(uuid4(), 1, request, "capability")
    assert response.status_code == 503
    assert response.headers["content-type"].startswith("text/plain")


async def test_listener_disconnect_reauthorizes_once_then_closes(monkeypatch):
    """A quiet stream cannot remain open after losing its source of revocation hints."""
    session_id, reads = uuid4(), []
    listener = SimpleNamespace(connected=True)
    request = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(trial_stream_authorization_listener=listener)
        ),
        is_disconnected=AsyncMock(return_value=False),
    )

    @asynccontextmanager
    async def factory():
        """Track each real authorization transaction boundary."""
        reads.append(True)
        yield None

    async def snapshot(*args):
        """The owner remains authorized while the listener connection fails."""
        return {"revision": 1, "command": "idle"}, None

    monkeypatch.setattr(commands, "command_snapshot", snapshot)
    iterator = commands.command_frames(request, factory, session_id, 1, "capability")
    try:
        assert '"command": "idle"' in await anext(iterator)
        listener.connected = False
        commands.command_wakes.resync()
        assert await anext(iterator) == "event: reconnect\ndata: {}\n\n"
        with pytest.raises(StopAsyncIteration):
            await anext(iterator)
        assert len(reads) == 2
    finally:
        await iterator.aclose()


@pytest.mark.parametrize("source", ["job", "analysis"])
async def test_unrelated_status_changes_do_not_reread_a_quiet_chat(
    session, active, frames, source
):
    """Committed busy-system status traffic wakes subscribers to that source only."""
    from ge_api.analysis_targets import AnalysisStatus, AnalysisTarget
    from ge_api.db.tables import Analysis, JobSubmission
    from ge_core.ports.runner import RunStatus

    source_id = uuid4()
    if source == "job":
        session.add(
            JobSubmission(
                job_id=source_id,
                submitted_by=ADMIN,
                status=RunStatus.PENDING,
                harbor_job_config={"n_attempts": 1, "agents": [{"name": "nop"}]},
            )
        )
    else:
        session.add(
            Analysis(
                analysis_id=source_id,
                submitted_by=ADMIN,
                target_kind=AnalysisTarget.JOBS,
                status=AnalysisStatus.QUEUED,
                producer="fixture",
            )
        )
    await session.commit()
    iterator, state = frames
    await anext(iterator)
    pending = asyncio.create_task(anext(iterator))
    other_session = uuid4()
    try:
        with commands.command_wakes.subscribe(other_session) as interested:
            commands.command_wakes.identify(other_session, {f"{source}:{source_id}"})
            if source == "job":
                await session.execute(
                    sa.update(JobSubmission)
                    .where(JobSubmission.job_id == source_id)
                    .values(status=RunStatus.RUNNING)
                )
            else:
                await session.execute(
                    sa.update(Analysis)
                    .where(Analysis.analysis_id == source_id)
                    .values(status=AnalysisStatus.FAILED)
                )
            await session.commit()
            await asyncio.wait_for(interested.wait(), 1)
            assert not pending.done()
            assert state == {"opened": 0, "reads": 1}
    finally:
        pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)


async def test_historical_evidence_keeps_its_targeted_revocation_subscription(
    session, active, frames
):
    """Clearing current evidence keeps historical authorization subscriptions."""
    session_id, _, _ = active
    row = await session.get(TaskQaSession, session_id)
    task_id = UUID(row.context["task_ids"][0])
    row.context = {}
    row.context_revision += 1
    await session.commit()
    iterator, _ = frames
    await anext(iterator)
    assert f"task:{task_id}" in commands.command_wakes.subjects[session_id]
    await session.execute(
        sa.update(Task)
        .where(Task.task_id == task_id)
        .values(digest="sha256:" + "b" * 64)
    )
    await session.commit()
    assert (
        await asyncio.wait_for(anext(iterator), 1) == "event: unavailable\ndata: {}\n\n"
    )


def test_subscription_subjects_include_frozen_jobs_and_loaded_source_references():
    """Authorized sources include their draft and overlay dependencies."""
    subjects = commands.context_subjects(
        [
            {
                "job_ids": ["direct"],
                "analysis_ids": ["report"],
                "trial_ids": ["trial"],
                "jobs_by_group": {"group": ["frozen"]},
                "group_snapshots": {"group": {"custom_benchmark_id": "benchmark"}},
                "task_sources": [
                    {
                        "task_id": "task",
                        "job_id": "executed",
                        "group_id": "source-group",
                        "draft_id": "draft",
                        "skill_overlay": {"overlay_id": "overlay"},
                    }
                ],
            }
        ]
    )
    assert {
        "job:direct",
        "analysis:report",
        "trial:trial",
        "group:group",
        "job:frozen",
        "benchmark:benchmark",
        "task:task",
        "job:executed",
        "group:source-group",
        "draft:draft",
        "overlay:overlay",
    } == subjects


def test_overlapping_snapshots_keep_every_retained_evidence_subscription():
    """A slower reconnect cannot remove another stream's historical source wake."""
    wakes, session_id = commands.CommandWakes(), uuid4()
    with wakes.subscribe(session_id) as older, wakes.subscribe(session_id) as newer:
        wakes.identify(session_id, {"user:owner", "task:historical", "job:current"})
        wakes.identify(session_id, {"user:owner", "task:historical"})
        wakes.receive(None, 0, commands.COMMAND_CHANNEL, "job:current")
        assert older.is_set() and newer.is_set()
    assert not wakes.subjects and not wakes.streams


async def test_identity_tombstone_wakes_only_the_affected_quiet_runtime(
    session, active, frames
):
    """A provider deletion reaches owner authorization without changing the user row."""
    from ge_api.db.tables import Identity, IdentityDeletion

    session_id, _, _ = active
    session.add(Identity(provider="oidc:review", subject="user_review", user_id=ADMIN))
    await session.commit()
    iterator, _ = frames
    await anext(iterator)
    unrelated = uuid4()
    with commands.command_wakes.subscribe(unrelated) as other:
        commands.command_wakes.identify(unrelated, {"user:another-owner"})
        session.add(
            IdentityDeletion(
                provider="oidc:review",
                subject="user_review",
                event_id="event_review",
                deleted_at=datetime.now(UTC),
            )
        )
        await session.commit()
        assert (
            await asyncio.wait_for(anext(iterator), 1)
            == "event: unavailable\ndata: {}\n\n"
        )
        assert not other.is_set()
    assert await session.scalar(sa.select(User.is_active).where(User.user_id == ADMIN))


async def test_identity_mapping_hints_target_initial_previous_and_new_users(
    isolated_engine,
):
    """Identity writes notify mapped accounts without a broadcast."""
    from ge_api.db.tables import Identity

    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as db, db.begin():
        db.add_all(
            User(user_id=user, role=Role.ADMIN)
            for user in ("mapped-a", "mapped-b", "unrelated")
        )
    wakes = commands.CommandWakes()
    listener = TaskShareAuthorizationListener(
        isolated_engine.url.render_as_string(hide_password=False),
        TrialStreamAuthorizationCache(),
        channels={commands.COMMAND_CHANNEL: wakes.receive},
    )
    await listener.start()
    ids = [uuid4() for _ in range(3)]
    try:
        with (
            wakes.subscribe(ids[0]) as first,
            wakes.subscribe(ids[1]) as second,
            wakes.subscribe(ids[2]) as unrelated,
        ):
            for session_id, user in zip(
                ids, ("mapped-a", "mapped-b", "unrelated"), strict=True
            ):
                wakes.identify(session_id, {f"user:{user}"})
            async with factory() as db, db.begin():
                db.add(
                    Identity(
                        provider="oidc:review",
                        subject="user_mapping",
                        user_id="mapped-a",
                    )
                )
            await asyncio.wait_for(first.wait(), 1)
            assert not second.is_set() and not unrelated.is_set()
            first.clear()
            async with factory() as db, db.begin():
                await db.execute(sa.update(Identity).values(user_id="mapped-b"))
            await asyncio.wait_for(asyncio.gather(first.wait(), second.wait()), 1)
            assert not unrelated.is_set()
            first.clear()
            second.clear()
            async with factory() as db, db.begin():
                await db.execute(sa.delete(Identity))
            await asyncio.wait_for(second.wait(), 1)
            assert not first.is_set() and not unrelated.is_set()
    finally:
        await listener.close()
