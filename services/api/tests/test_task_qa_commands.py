"""Command wake durability, authorization and quiet-stream database boundaries."""

import importlib.util
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory

from ge_api.services import task_qa_commands as commands


def test_command_migration_follows_display_revision():
    """The single schema head contains the display and QA command revisions."""
    path = (
        Path(__file__).resolve().parents[3]
        / "services/api/migrations/versions/20261105_task_qa_commands.py"
    )
    spec = importlib.util.spec_from_file_location("task_qa_command_migration", path)
    assert spec is not None and spec.loader is not None
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    display_path = (
        Path(__file__).resolve().parents[3]
        / "services/api/migrations/versions/20261105_display_queue_wakes.py"
    )
    display_spec = importlib.util.spec_from_file_location(
        "display_wake_migration", display_path
    )
    assert display_spec is not None and display_spec.loader is not None
    display = importlib.util.module_from_spec(display_spec)
    display_spec.loader.exec_module(display)
    root = Path(__file__).resolve().parents[3]
    config = Config(str(root / "services/api/alembic.ini"))
    config.set_main_option("script_location", str(root / "services/api/migrations"))
    scripts = ScriptDirectory.from_config(config)
    heads = scripts.get_heads()
    assert len(heads) == 1
    lineage = [
        revision.revision for revision in scripts.iterate_revisions(heads[0], "base")
    ]
    assert lineage.index(migration.revision) < lineage.index(display.revision)
    assert migration.down_revision == display.revision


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


async def test_command_frames_sends_reconnect_and_closes_on_server_shutdown(
    monkeypatch,
):
    """Runtime command stream exits cleanly when server shutdown begins."""
    import asyncio

    session_id = uuid4()
    shutdown = asyncio.Event()
    request = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(stream_shutdown=shutdown)),
        is_disconnected=AsyncMock(return_value=False),
    )

    @asynccontextmanager
    async def factory():
        """Supply an unused mock session."""
        yield None

    async def snapshot(*args):
        """Return an idle command snapshot."""
        return {"revision": 1, "command": "idle"}, None

    monkeypatch.setattr(commands, "command_snapshot", snapshot)
    iterator = commands.command_frames(request, factory, session_id, 1, "capability")
    try:
        assert '"command": "idle"' in await asyncio.wait_for(anext(iterator), 0.5)
        pending = asyncio.create_task(anext(iterator))
        await asyncio.sleep(0)
        assert not pending.done()
        shutdown.set()
        assert await asyncio.wait_for(pending, 0.5) == "event: reconnect\ndata: {}\n\n"
        with pytest.raises(StopAsyncIteration):
            await asyncio.wait_for(anext(iterator), 0.5)
    finally:
        await iterator.aclose()


async def test_task_qa_session_stream_closes_on_server_shutdown(monkeypatch):
    """Task QA transcript stream exits cleanly when server shutdown begins."""
    import asyncio

    from ge_api.routers import task_qa_sessions as sessions_router
    from ge_core.ports.identity import Principal, Role

    session_id = uuid4()
    shutdown = asyncio.Event()

    class _FakeDb:
        """Minimal session returning no pending events."""

        async def scalars(self, _stmt):
            """Return an empty event list."""
            return []

    @asynccontextmanager
    async def factory():
        """Supply a fake database session."""
        yield _FakeDb()

    principal = Principal(user_id="owner", role=Role.ADMIN)
    monkeypatch.setattr(
        sessions_router.DatabasePrincipalRepository,
        "read_principal",
        AsyncMock(return_value=principal),
    )
    monkeypatch.setattr(
        sessions_router,
        "session_for",
        AsyncMock(return_value=SimpleNamespace(benchmark_id=None)),
    )
    monkeypatch.setattr(sessions_router, "command_listener_available", lambda _r: True)
    request = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(sessionmaker=factory, stream_shutdown=shutdown)
        ),
        headers={},
        is_disconnected=AsyncMock(return_value=False),
    )
    response = await sessions_router.stream(
        session_id, request, principal, after=0, last_event_id=None
    )
    iterator = aiter(response.body_iterator)
    try:
        assert await asyncio.wait_for(anext(iterator), 0.5) == ": heartbeat\n\n"
        pending = asyncio.create_task(anext(iterator))
        await asyncio.sleep(0)
        assert not pending.done()
        shutdown.set()
        with pytest.raises(StopAsyncIteration):
            await asyncio.wait_for(pending, 0.5)
    finally:
        await iterator.aclose()
