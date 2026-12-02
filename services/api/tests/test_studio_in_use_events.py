"""Studio waits observe committed endpoint-use changes without polling."""

from __future__ import annotations

import asyncio
import importlib.util
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy.ext.asyncio import async_sessionmaker

from ge_api.db.tables import (
    EndpointModel,
    JobGatewayRoute,
    JobSubmission,
    ModelEndpoint,
    User,
)
from ge_api.services.worker_wakes import LIVE_CHANNEL
from ge_core.models.self_hosted import EndpointAccess, EndpointStatus, ServerKind
from ge_core.ports.identity import Role
from ge_core.ports.runner import RunStatus




@asynccontextmanager
async def _heard(engine):
    """Collect committed live subjects until the listening connection closes."""
    async with engine.connect() as connection:
        raw = (await connection.get_raw_connection()).driver_connection
        queue = asyncio.Queue()

        def receive(_connection, _pid, _channel, payload):
            """Keep each delivered subject."""
            queue.put_nowait(payload)

        await raw.add_listener(LIVE_CHANNEL, receive)
        yield queue


@asynccontextmanager
async def _wait_listener(engine, monkeypatch):
    """Deliver committed private notices to real Studio waiters for this scenario."""
    from ge_api.services import studio_control as control
    from ge_api.services.task_share_invalidation import TaskShareAuthorizationListener
    from ge_api.services.worker_wakes import WorkerWakes

    wakes = WorkerWakes()
    listener = TaskShareAuthorizationListener(
        engine.url.render_as_string(hide_password=False),
        channels={LIVE_CHANNEL: wakes.receive},
        on_reconnect=(wakes.resync,),
        on_disconnect=(wakes.disconnect,),
    )
    await listener.start()
    assert listener.connected
    wakes.resync()
    monkeypatch.setattr(control, "worker_wakes", wakes)
    try:
        yield
    finally:
        await listener.close()
        wakes.disconnect()


async def _sent_messages(session, heard):
    """Commit the writes and collect notifications through a trailing marker."""
    marker = str(uuid4())
    await session.flush()
    await session.execute(sa.select(sa.func.pg_notify(LIVE_CHANNEL, marker)))
    await session.commit()
    messages = []
    while (subject := await asyncio.wait_for(heard.get(), 5)) != marker:
        messages.append(subject)
    return [message for message in messages if message.startswith("studio-in-use:")]


async def _sent(session, heard):
    """Return the distinct Studio subjects delivered before the marker."""
    return set(await _sent_messages(session, heard))






async def test_wait_subscribes_before_read_and_ignores_other_endpoints(monkeypatch):
    """A waiter reads once while idle and rereads only its own subject."""
    from ge_api.services import studio_control as control
    from ge_api.services.worker_wakes import WorkerWakes

    endpoint, unrelated = uuid4(), uuid4()
    wakes = WorkerWakes()
    wakes.resync()
    monkeypatch.setattr(control, "worker_wakes", wakes, raising=False)
    read = asyncio.Event()
    calls = 0
    closed = True

    class Session:
        """Count the session lifetime around each authoritative read."""

        async def __aenter__(self):
            """Mark the session open."""
            nonlocal closed
            closed = False
            return self

        async def __aexit__(self, *_args):
            """Mark it closed before the waiter can sleep."""
            nonlocal closed
            closed = True

    async def busy(_session, _endpoint):
        """Return busy once and assert registration precedes the snapshot."""
        nonlocal calls
        assert wakes._waiters[f"studio-in-use:{endpoint}"]
        calls += 1
        read.set()
        return calls == 1

    monkeypatch.setattr(control, "_endpoint_in_use", busy)
    task = asyncio.create_task(control._wait_for_endpoint(Session, endpoint))
    try:
        await asyncio.wait_for(read.wait(), 1)
        await asyncio.sleep(0)
        assert closed
        wakes.receive(None, 0, LIVE_CHANNEL, f"studio-in-use:{unrelated}")
        await asyncio.sleep(0.05)
        assert calls == 1 and not task.done()
        wakes.receive(None, 0, LIVE_CHANNEL, f"studio-in-use:{endpoint}")
        await asyncio.wait_for(task, 1)
        assert calls == 2 and closed
        assert not wakes._waiters
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_wait_reads_an_event_delivered_during_the_snapshot(monkeypatch):
    """A notification racing the read cannot be cleared before the wait."""
    from ge_api.services import studio_control as control
    from ge_api.services.worker_wakes import WorkerWakes

    endpoint = uuid4()
    wakes = WorkerWakes()
    wakes.resync()
    monkeypatch.setattr(control, "worker_wakes", wakes, raising=False)
    calls = 0

    class Session:
        """Supply the async session context used by the wait."""

        async def __aenter__(self):
            """Enter the read context."""
            return self

        async def __aexit__(self, *_args):
            """Close the read context."""

    async def busy(_session, _endpoint):
        """Commit a change while the first snapshot is in flight."""
        nonlocal calls
        calls += 1
        if calls == 1:
            wakes.receive(None, 0, LIVE_CHANNEL, f"studio-in-use:{endpoint}")
            return True
        return False

    monkeypatch.setattr(control, "_endpoint_in_use", busy)
    await asyncio.wait_for(control._wait_for_endpoint(Session, endpoint), 1)
    assert calls == 2


@pytest.mark.parametrize(
    "loss", ["initial", "disconnect", "reconnect", "cancel", "deadline"]
)
async def test_wait_listener_lifecycle_and_cleanup(monkeypatch, loss):
    """Loss, reconnect, cancellation and deadline end without leaking a waiter."""
    from ge_api.services import studio_control as control
    from ge_api.services.worker_wakes import WorkerWakes, WorkerWakesUnavailable
    from ge_core.adapters.studio_control import StudioControlError

    endpoint = uuid4()
    wakes = WorkerWakes()
    if loss != "initial":
        wakes.resync()
    monkeypatch.setattr(control, "worker_wakes", wakes, raising=False)
    if loss == "deadline":
        monkeypatch.setattr(control, "_SETTINGS_WAIT_SECONDS", 0.05)
    snapshot = asyncio.Event()
    calls = 0
    released = False

    class Session:
        """Supply a read session to the waiter."""

        async def __aenter__(self):
            """Enter the read context."""
            return self

        async def __aexit__(self, *_args):
            """Close the read context."""

    async def busy(_session, _endpoint):
        """Expose each snapshot and its current decision."""
        nonlocal calls
        calls += 1
        snapshot.set()
        return not released

    monkeypatch.setattr(control, "_endpoint_in_use", busy)
    task = asyncio.create_task(control._wait_for_endpoint(Session, endpoint))
    try:
        if loss != "initial":
            await asyncio.wait_for(snapshot.wait(), 1)
        if loss == "disconnect":
            wakes.disconnect()
        elif loss == "reconnect":
            wakes.disconnect()
            released = True
            wakes.resync()
            await asyncio.wait_for(task, 1)
            assert calls == 2
        elif loss == "cancel":
            task.cancel()
        if loss in ("initial", "disconnect"):
            with pytest.raises(WorkerWakesUnavailable):
                await asyncio.wait_for(task, 1)
        elif loss == "cancel":
            with pytest.raises(asyncio.CancelledError):
                await task
        elif loss == "deadline":
            with pytest.raises(
                StudioControlError, match="still serving running trials"
            ):
                await asyncio.wait_for(task, 1)
            assert calls == 2
        assert not wakes._waiters
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_deadline_rechecks_release_before_delayed_notification(monkeypatch):
    """A release before the deadline succeeds when its notice is delayed."""
    from ge_api.services import studio_control as control
    from ge_api.services.worker_wakes import WorkerWakes

    wakes = WorkerWakes()
    wakes.resync()
    monkeypatch.setattr(control, "worker_wakes", wakes)
    monkeypatch.setattr(control, "_SETTINGS_WAIT_SECONDS", 0.1)
    snapshot = asyncio.Event()
    decisions = []
    released = False

    class Session:
        """Supply a short session for each authoritative snapshot."""

        async def __aenter__(self):
            """Open the read context."""
            return self

        async def __aexit__(self, *_args):
            """Close the read context."""

    async def busy(_session, _endpoint):
        """Record current use, then expose the first snapshot to the test."""
        result = not released
        decisions.append(result)
        snapshot.set()
        return result

    monkeypatch.setattr(control, "_endpoint_in_use", busy)
    task = asyncio.create_task(control._wait_for_endpoint(Session, uuid4()))
    try:
        await asyncio.wait_for(snapshot.wait(), 1)
        released = True
        await asyncio.wait_for(task, 1)
        assert decisions == [True, False]
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)




async def test_api_live_delivery_keeps_private_subject_private(monkeypatch):
    """API delivery reaches both hubs without exposing the private subject to SSE."""
    from unittest.mock import Mock

    from ge_api import main
    from ge_api.services.live_changes import readable_subjects

    page = Mock()
    worker = Mock()
    monkeypatch.setattr(main.live_wakes, "receive", page)
    monkeypatch.setattr(main.worker_wakes, "receive", worker)
    subject = f"studio-in-use:{uuid4()}"
    main._receive_live_change(None, 1, LIVE_CHANNEL, subject)
    page.assert_called_once_with(None, 1, LIVE_CHANNEL, subject)
    worker.assert_called_once_with(None, 1, LIVE_CHANNEL, subject)
    assert (
        await readable_subjects(None, None, [subject, "studio-in-use:jobs"])
        == frozenset()
    )


async def test_idle_endpoint_returns_while_listener_is_unavailable(monkeypatch):
    """An idle endpoint can load even when its listener is unavailable."""
    from ge_api.services import studio_control as control
    from ge_api.services.worker_wakes import WorkerWakes

    wakes = WorkerWakes()
    monkeypatch.setattr(control, "worker_wakes", wakes)

    class Session:
        """Supply a read session for an idle endpoint."""

        async def __aenter__(self):
            """Open the read context."""
            return self

        async def __aexit__(self, *_args):
            """Close the read context."""

    async def idle(_session, _endpoint):
        """Report that no running trial uses the endpoint."""
        return False

    monkeypatch.setattr(control, "_endpoint_in_use", idle)
    await control._wait_for_endpoint(Session, uuid4())
    assert not wakes._waiters


async def test_shared_job_change_wakes_multiple_endpoint_waits(monkeypatch):
    """One shared job event wakes every waiting endpoint exactly once."""
    from collections import Counter

    from ge_api.services import studio_control as control
    from ge_api.services.worker_wakes import WorkerWakes

    wakes = WorkerWakes()
    wakes.resync()
    monkeypatch.setattr(control, "worker_wakes", wakes)
    endpoints = [uuid4() for _ in range(3)]
    reads = Counter()
    started = asyncio.Event()
    released = False

    class Session:
        """Supply a short session for each authoritative snapshot."""

        async def __aenter__(self):
            """Open the read context."""
            return self

        async def __aexit__(self, *_args):
            """Close the read context."""

    async def busy(_session, endpoint_id):
        """Count reads and release the test once each waiter has read."""
        reads[endpoint_id] += 1
        if sum(reads.values()) == len(endpoints):
            started.set()
        return not released

    monkeypatch.setattr(control, "_endpoint_in_use", busy)
    waits = [
        asyncio.create_task(control._wait_for_endpoint(Session, endpoint_id))
        for endpoint_id in endpoints
    ]
    try:
        await asyncio.wait_for(started.wait(), 1)
        assert reads == Counter({endpoint_id: 1 for endpoint_id in endpoints})
        released = True
        wakes.receive(None, 0, LIVE_CHANNEL, "studio-in-use:jobs")
        await asyncio.wait_for(asyncio.gather(*waits), 1)
        assert reads == Counter({endpoint_id: 2 for endpoint_id in endpoints})
        assert not wakes._waiters
    finally:
        for wait in waits:
            wait.cancel()
        await asyncio.gather(*waits, return_exceptions=True)








