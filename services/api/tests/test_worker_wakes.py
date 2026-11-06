"""Workers read committed state on subscription and events, never on idle timers."""

from __future__ import annotations

import asyncio
import importlib.util
import sys
from contextlib import suppress
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_migrations import _alembic_config
from test_trial_stream_invalidation import _FakeListenerConnection

import ge_api.services.task_share_invalidation as invalidation_module
from ge_api.db.tables import User
from ge_api.services.image_compose import ComposeCancelled, _run
from ge_api.services.task_share_invalidation import TaskShareAuthorizationListener
from ge_api.services.trial_stream_auth_cache import TrialStreamAuthorizationCache
from ge_api.services.worker_wakes import (
    LIVE_CHANNEL,
    WorkerWakes,
    WorkerWakesUnavailable,
)
from ge_api.testing import temporary_migrated_database
from ge_core.ports.identity import Role


def test_worker_wake_migration_follows_user_runs_revision() -> None:
    """The worker trigger migration follows the committed user-runs revision."""
    path = Path("services/api/migrations/versions/20261105_worker_user_wakes.py")
    spec = importlib.util.spec_from_file_location("worker_wake_migration", path)
    assert spec is not None and spec.loader is not None
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    assert migration.revision == "6b8e2a41c9f0"
    assert migration.down_revision == "8494e917aa03"


def test_worker_wake_upgrade_preserves_docs_and_user_runs(database_url: str) -> None:
    """Install the user wake without changing docs or run-list triggers."""
    with temporary_migrated_database(
        database_url, purpose="worker-wake-upgrade"
    ) as url:
        config = _alembic_config(url)
        engine = sa.create_engine(url.replace("+asyncpg", "+psycopg"))
        trigger = sa.text(
            "SELECT EXISTS (SELECT 1 FROM pg_trigger t "
            "JOIN pg_class c ON c.oid = t.tgrelid "
            "WHERE c.relname = 'users' AND t.tgname = 'live_change_update' "
            "AND NOT t.tgisinternal)"
        )
        run_triggers = sa.text(
            "SELECT count(*) FROM pg_trigger "
            "WHERE tgname IN ('live_user_runs_write', 'live_user_runs_update') "
            "AND NOT tgisinternal"
        )
        try:
            command.downgrade(config, "8494e917aa03")
            with engine.connect() as connection:
                before = {
                    column["name"]
                    for column in sa.inspect(connection).get_columns("doc_proposals")
                }
                assert {"decided_by", "decided_by_name", "decided_at"} <= before
                assert not connection.scalar(trigger)
                assert connection.scalar(run_triggers) == 4
            command.upgrade(config, "6b8e2a41c9f0")
            with engine.connect() as connection:
                after = {
                    column["name"]
                    for column in sa.inspect(connection).get_columns("doc_proposals")
                }
                assert after == before
                assert connection.scalar(trigger)
                assert connection.scalar(run_triggers) == 4
        finally:
            engine.dispose()


async def test_idle_child_reads_once_then_cancels_on_subject_change() -> None:
    """An unchanged child costs no reads after its snapshot; one notice cancels it."""
    wakes = WorkerWakes()
    wakes.resync()
    read = asyncio.Event()
    requested = False
    reads = 0

    async def ready() -> bool:
        """Count state reads and expose the initial snapshot to the test."""
        nonlocal reads
        reads += 1
        read.set()
        return requested

    async def wait_cancelled() -> None:
        """Wait for the specific job's committed cancellation."""
        await wakes.wait_until(["job:one"], ready)

    running = asyncio.create_task(
        _run(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            timeout=5,
            wait_cancelled=wait_cancelled,
        )
    )
    try:
        await asyncio.wait_for(read.wait(), timeout=2)
        await asyncio.sleep(0.35)
        assert reads == 1
        assert len(wakes._waiters["job:one"]) == 1
        waiting = next(iter(wakes._waiters["job:one"]))
        assert not waiting.is_set()
        wakes.receive(None, 0, LIVE_CHANNEL, "job:other")
        assert not waiting.is_set(), "unrelated notice woke the job waiter"
        await asyncio.sleep(0)
        assert reads == 1
        requested = True
        wakes.receive(None, 0, LIVE_CHANNEL, "job:one")
        with pytest.raises(ComposeCancelled):
            await asyncio.wait_for(running, timeout=2)
        assert reads == 2
        assert not wakes._waiters
    finally:
        running.cancel()
        with suppress(asyncio.CancelledError, ComposeCancelled):
            await running


async def test_notice_during_snapshot_is_read_without_another_notice() -> None:
    """A commit during the first read remains pending until the next read."""
    wakes = WorkerWakes()
    wakes.resync()
    calls = 0

    async def ready() -> bool:
        """Publish the change while the first snapshot is in flight."""
        nonlocal calls
        calls += 1
        if calls == 1:
            wakes.receive(None, 0, LIVE_CHANNEL, "job:one")
            return False
        return True

    await asyncio.wait_for(wakes.wait_until(["job:one"], ready), timeout=1)
    assert calls == 2


async def test_reconnect_reads_every_subscribed_subject() -> None:
    """Resubscription catches a committed change whose notice was lost."""
    wakes = WorkerWakes()
    wakes.resync()
    snapshots = asyncio.Event()
    calls = 0
    changed = False

    async def ready() -> bool:
        """Release the test after both operations have read their snapshot."""
        nonlocal calls
        calls += 1
        if calls == 2:
            snapshots.set()
        return changed

    waits = [
        asyncio.create_task(wakes.wait_until([subject], ready))
        for subject in ("job:one", "job:two")
    ]
    try:
        await asyncio.wait_for(snapshots.wait(), timeout=1)
        changed = True
        wakes.disconnect()
        wakes.resync()
        await asyncio.wait_for(asyncio.gather(*waits), timeout=1)
        assert calls == 4
    finally:
        for wait in waits:
            wait.cancel()
        await asyncio.gather(*waits, return_exceptions=True)


@pytest.mark.parametrize("initially_connected", [False, True])
async def test_unavailable_listener_interrupts_instead_of_polling(
    initially_connected,
) -> None:
    """Listener loss releases the operation to its durable retry boundary."""
    wakes = WorkerWakes()
    snapshot = asyncio.Event()

    async def ready() -> bool:
        """Signal the initial snapshot without satisfying the wait."""
        snapshot.set()
        return False

    if initially_connected:
        wakes.resync()
    wait = asyncio.create_task(wakes.wait_until(["job:one"], ready))
    if initially_connected:
        await asyncio.wait_for(snapshot.wait(), timeout=1)
        wakes.disconnect()
    with pytest.raises(WorkerWakesUnavailable):
        await asyncio.wait_for(wait, timeout=1)
    assert not wakes._waiters


async def test_committed_suspension_wakes_after_releasing_read_session(
    isolated_engine,
) -> None:
    """Owner suspension arrives through PostgreSQL, with no read session held idle."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as seed:
        seed.add(User(user_id="wake-owner", role=Role.CONTRIBUTOR))
        await seed.commit()
    wakes = WorkerWakes()
    listener = TaskShareAuthorizationListener(
        isolated_engine.url.render_as_string(hide_password=False),
        TrialStreamAuthorizationCache(),
        channels={LIVE_CHANNEL: wakes.receive},
        on_reconnect=(wakes.resync,),
        on_disconnect=(wakes.disconnect,),
    )
    snapshot = asyncio.Event()
    sessions = []

    async def suspended() -> bool:
        """Read the durable flag and close the transaction before awaiting a notice."""
        async with factory() as session:
            sessions.append(session)
            active = await session.scalar(
                sa.select(User.is_active).where(User.user_id == "wake-owner")
            )
        snapshot.set()
        return active is False

    await listener.start()
    assert listener.connected
    wakes.resync()
    wait = asyncio.create_task(wakes.wait_until(["user:wake-owner"], suspended))
    try:
        await asyncio.wait_for(snapshot.wait(), timeout=2)
        assert all(not session.in_transaction() for session in sessions)
        async with factory() as writer:
            await writer.execute(
                sa.update(User)
                .where(User.user_id == "wake-owner")
                .values(is_active=False)
            )
            await writer.commit()
        await asyncio.wait_for(wait, timeout=2)
        assert len(sessions) == 2
        assert all(not session.in_transaction() for session in sessions)
    finally:
        wait.cancel()
        await asyncio.gather(wait, return_exceptions=True)
        await listener.close()


async def test_orderly_listener_close_interrupts_subscribed_worker_wait(
    monkeypatch,
) -> None:
    """Closing the real listener wakes waiters before removing its connection."""

    class CloseObservedConnection(_FakeListenerConnection):
        """Assert close cannot rely on a termination callback."""

        async def close(self) -> None:
            """Close after the listener has removed its termination callback."""
            assert not self.termination_listeners
            await super().close()

    connection = CloseObservedConnection()

    async def connect(*_args, **_kwargs):
        """Supply the listener's dedicated fake connection."""
        return connection

    monkeypatch.setattr(invalidation_module, "connect_one", connect)
    wakes = WorkerWakes()
    listener = TaskShareAuthorizationListener(
        "unused",
        TrialStreamAuthorizationCache(),
        channels={LIVE_CHANNEL: wakes.receive},
        on_reconnect=(wakes.resync,),
        on_disconnect=(wakes.disconnect,),
    )
    snapshot = asyncio.Event()

    async def ready() -> bool:
        """Signal the completed read after the waiter is registered."""
        snapshot.set()
        return False

    await listener.start()
    wakes.resync()
    running = asyncio.create_task(wakes.wait_until(["job:one"], ready))
    try:
        await asyncio.wait_for(snapshot.wait(), 2)
        assert wakes._waiters["job:one"]
        await listener.close()
        assert connection.closed
        with pytest.raises(WorkerWakesUnavailable):
            await asyncio.wait_for(running, 2)
        assert not wakes._waiters
    finally:
        running.cancel()
        await asyncio.gather(running, return_exceptions=True)
        if not listener.closed:
            await listener.close()


async def test_listener_disconnect_interrupts_active_child(monkeypatch) -> None:
    """A terminated LISTEN connection stops Docker so the activity can retry."""
    connection = _FakeListenerConnection()

    async def connect(*_args, **_kwargs):
        """Supply one connection without opening an external service."""
        return connection

    monkeypatch.setattr(invalidation_module, "connect_one", connect)
    wakes = WorkerWakes()
    listener = TaskShareAuthorizationListener(
        "unused",
        TrialStreamAuthorizationCache(),
        channels={LIVE_CHANNEL: wakes.receive},
        on_reconnect=(wakes.resync,),
        on_disconnect=(wakes.disconnect,),
    )
    snapshot = asyncio.Event()

    async def ready() -> bool:
        """Expose the initial read before the listener is terminated."""
        snapshot.set()
        return False

    async def wait_cancelled() -> None:
        """Wait for a change on the connection the test will terminate."""
        await wakes.wait_until(["job:one"], ready)

    await listener.start()
    assert listener.connected
    wakes.resync()
    running = asyncio.create_task(
        _run(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            timeout=5,
            wait_cancelled=wait_cancelled,
        )
    )
    try:
        await asyncio.wait_for(snapshot.wait(), timeout=2)
        connection.terminate()
        with pytest.raises(WorkerWakesUnavailable):
            await asyncio.wait_for(running, timeout=2)
        assert not listener.connected
        assert not wakes._waiters
    finally:
        running.cancel()
        await asyncio.gather(running, return_exceptions=True)
        await listener.close()


async def test_listener_reconnect_restores_waits_and_reads_gap_changes(
    monkeypatch,
) -> None:
    """A replacement LISTEN connection restores retries after a missed change."""
    first = _FakeListenerConnection()
    replacement = _FakeListenerConnection()
    reconnecting = asyncio.Event()
    allow_reconnect = asyncio.Event()
    reconnected = asyncio.Event()
    wakes = WorkerWakes()
    calls = 0

    async def connect(*_args, **_kwargs):
        """Hold the replacement connection until the disconnected change is made."""
        nonlocal calls
        calls += 1
        if calls == 1:
            return first
        reconnecting.set()
        await allow_reconnect.wait()
        return replacement

    def resync() -> None:
        """Expose completion of the listener's registered reconnect callback."""
        wakes.resync()
        reconnected.set()

    monkeypatch.setattr(invalidation_module, "connect_one", connect)
    monkeypatch.setattr(invalidation_module, "TASK_SHARE_RECONNECT_DELAYS", (0,))
    listener = TaskShareAuthorizationListener(
        "unused",
        TrialStreamAuthorizationCache(),
        channels={LIVE_CHANNEL: wakes.receive},
        on_reconnect=(resync,),
        on_disconnect=(wakes.disconnect,),
    )
    changed = False
    reads = 0

    async def ready() -> bool:
        """Read state changed during the gap without delivering a notification."""
        nonlocal reads
        reads += 1
        return changed

    try:
        await listener.start()
        wakes.resync()
        first.terminate()
        await asyncio.wait_for(reconnecting.wait(), timeout=1)
        with pytest.raises(WorkerWakesUnavailable):
            await wakes.wait_until(["job:one"], ready)
        assert reads == 0
        changed = True
        allow_reconnect.set()
        await asyncio.wait_for(reconnected.wait(), timeout=1)
        assert listener.connected
        await asyncio.wait_for(wakes.wait_until(["job:one"], ready), timeout=1)
        assert reads == 1
        assert calls == 2
        assert not wakes._waiters
    finally:
        await listener.close()
    with pytest.raises(WorkerWakesUnavailable):
        wakes.require_available()
