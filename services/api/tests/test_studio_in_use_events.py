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


async def test_studio_wake_migration_round_trips(engine):
    """Downgrade and upgrade remove and restore every Studio wake trigger."""
    path = (
        Path(__file__).resolve().parents[3]
        / "services/api/migrations/versions/20261106_studio_in_use_wakes.py"
    )
    spec = importlib.util.spec_from_file_location("studio_wake_migration", path)
    assert spec is not None and spec.loader is not None
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)

    def round_trip(connection):
        """Exercise the migration against the real schema in one transaction."""
        query = sa.text(
            "SELECT c.relname, t.tgname FROM pg_trigger t "
            "JOIN pg_class c ON c.oid = t.tgrelid "
            "WHERE NOT t.tgisinternal AND t.tgname IN "
            "('studio_in_use_write', 'studio_in_use_update')"
        )
        expected = {
            (table, trigger)
            for table in ("job_submissions", "job_gateway_routes", "endpoint_models")
            for trigger in ("studio_in_use_write", "studio_in_use_update")
        }
        stage_trigger = sa.text(
            "SELECT pg_get_triggerdef(t.oid) FROM pg_trigger t "
            "JOIN pg_class c ON c.oid = t.tgrelid "
            "WHERE c.relname = 'job_submissions' "
            "AND t.tgname = 'live_job_stage_update' AND NOT t.tgisinternal"
        )
        stage_function = sa.text(
            "SELECT pg_get_functiondef(to_regprocedure('live_job_stage()'))"
        )
        with Operations.context(MigrationContext.configure(connection)):
            trigger_before = connection.scalar(stage_trigger)
            function_before = connection.scalar(stage_function)
            assert trigger_before and function_before
            assert set(connection.execute(query).all()) == expected
            migration.downgrade()
            assert not connection.execute(query).all()
            assert connection.scalar(
                sa.text("SELECT to_regprocedure('studio_in_use_dependency()') IS NULL")
            )
            assert connection.scalar(
                sa.text("SELECT to_regprocedure('studio_in_use_model()') IS NULL")
            )
            assert connection.scalar(stage_trigger) == trigger_before
            assert connection.scalar(stage_function) == function_before
            migration.upgrade()
            assert set(connection.execute(query).all()) == expected
            assert connection.scalar(stage_trigger) == trigger_before
            assert connection.scalar(stage_function) == function_before

    async with engine.connect() as connection:
        transaction = await connection.begin()
        try:
            await connection.run_sync(round_trip)
        finally:
            await transaction.rollback()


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


async def test_stage_and_studio_notifications_remain_distinct(isolated_engine):
    """Status wakes Studio; stage-field changes retain their own job notice."""
    # Review finding shown invalid: the alias leaves this body, written for `engine`,
    # unchanged, as test_terminal_commit_racing_alias_refresh_cannot_lose_wake does.
    engine = isolated_engine
    factory = async_sessionmaker(engine, expire_on_commit=False)
    user, job_id = f"studio-stage-{uuid4()}", uuid4()
    async with factory.begin() as session:
        session.add(User(user_id=user, role=Role.CONTRIBUTOR))
        await session.flush()
        session.add(
            JobSubmission(
                job_id=job_id,
                kind="harbor_run",
                status=RunStatus.PENDING,
                submitted_by=user,
                harbor_job_config={},
            )
        )
    async with _heard(engine) as heard, factory() as session:

        async def commit_and_receive():
            """Collect the commit's notifications through a trailing marker."""
            marker = str(uuid4())
            await session.execute(sa.select(sa.func.pg_notify(LIVE_CHANNEL, marker)))
            await session.commit()
            messages = []
            while (subject := await asyncio.wait_for(heard.get(), 5)) != marker:
                messages.append(subject)
            return messages

        await session.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id == job_id)
            .values(status=RunStatus.RUNNING)
        )
        messages = await commit_and_receive()
        assert "studio-in-use:jobs" in messages
        assert f"job_stage:{job_id}" not in messages
        await session.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id == job_id)
            .values(wait_reason="capacity")
        )
        messages = await commit_and_receive()
        assert f"job_stage:{job_id}" in messages
        assert "studio-in-use:jobs" not in messages


async def test_job_and_route_writes_wake_the_shared_subject(isolated_engine):
    """Job and route commits wake all waiters; model writes name endpoints."""
    engine = isolated_engine
    factory = async_sessionmaker(engine, expire_on_commit=False)
    user = f"studio-events-{uuid4()}"
    first, other, job_id = uuid4(), uuid4(), uuid4()
    alias = f"sh-{uuid4().hex[:8]}-first"
    async with factory.begin() as session:
        session.add(User(user_id=user, role=Role.CONTRIBUTOR))
        await session.flush()
        for endpoint_id in (first, other):
            session.add(
                ModelEndpoint(
                    endpoint_id=endpoint_id,
                    user_id=user,
                    label=str(endpoint_id),
                    access=EndpointAccess.PUBLIC_URL,
                    public_url="https://studio.example.com",
                    status=EndpointStatus.CONNECTED,
                    server_kind=ServerKind.UNSLOTH_STUDIO,
                )
            )
        await session.flush()
        session.add(
            EndpointModel(
                endpoint_id=first,
                model_id="test/model",
                display_name="test",
                gateway_alias=alias,
                seen_at=datetime.now(UTC),
            )
        )
        session.add(
            JobSubmission(
                job_id=job_id,
                status=RunStatus.RUNNING,
                submitted_by=user,
                harbor_job_config={},
            )
        )
    async with _heard(engine) as heard, factory() as session:
        session.add(
            JobGatewayRoute(
                job_id=job_id,
                gateway_id="https://gateway.example",
                key_alias=str(job_id),
                model=alias,
                secret_ref=f"secret://gateway/{job_id}",
            )
        )
        assert await _sent(session, heard) == {"studio-in-use:jobs"}
        other_alias = f"sh-{uuid4().hex[:8]}-other"
        session.add(
            EndpointModel(
                endpoint_id=other,
                model_id="test/other",
                display_name="other",
                gateway_alias=other_alias,
                legacy_gateway_alias=alias,
                seen_at=datetime.now(UTC),
            )
        )
        assert await _sent(session, heard) == {f"studio-in-use:{other}"}
        await session.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id == job_id)
            .values(terminal_status=RunStatus.SUCCEEDED)
        )
        assert await _sent(session, heard) == {"studio-in-use:jobs"}
        await session.execute(
            sa.update(JobGatewayRoute)
            .where(JobGatewayRoute.job_id == job_id)
            .values(model=other_alias)
        )
        assert await _sent(session, heard) == {"studio-in-use:jobs"}
        await session.execute(
            sa.update(JobGatewayRoute)
            .where(JobGatewayRoute.job_id == job_id)
            .values(deployment_alias=alias, judge_model=other_alias)
        )
        assert await _sent(session, heard) == {"studio-in-use:jobs"}
        next_job = uuid4()
        session.add(
            JobSubmission(
                job_id=next_job,
                status=RunStatus.PENDING,
                submitted_by=user,
                harbor_job_config={},
            )
        )
        await session.flush()
        await session.execute(
            sa.update(JobGatewayRoute)
            .where(JobGatewayRoute.job_id == job_id)
            .values(job_id=next_job)
        )
        assert await _sent_messages(session, heard) == ["studio-in-use:jobs"]
        job_id = next_job
        await session.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id == job_id)
            .values(status=RunStatus.RUNNING)
        )
        assert await _sent(session, heard) == {"studio-in-use:jobs"}
        await session.execute(
            sa.update(EndpointModel)
            .where(EndpointModel.endpoint_id == other)
            .values(legacy_gateway_alias=None)
        )
        assert await _sent(session, heard) == {f"studio-in-use:{other}"}
        await session.execute(
            sa.update(EndpointModel)
            .where(EndpointModel.endpoint_id == first)
            .values(gateway_alias=f"sh-{uuid4().hex[:8]}-renamed")
        )
        assert await _sent(session, heard) == {f"studio-in-use:{first}"}
        await session.execute(
            sa.update(EndpointModel)
            .where(EndpointModel.endpoint_id == first)
            .values(endpoint_id=other)
        )
        assert await _sent(session, heard) == {
            f"studio-in-use:{first}",
            f"studio-in-use:{other}",
        }
        await session.execute(
            sa.update(JobGatewayRoute)
            .where(JobGatewayRoute.job_id == job_id)
            .values(model=alias)
        )
        await session.rollback()
        assert await _sent(session, heard) == set()
        await session.execute(
            sa.delete(JobGatewayRoute).where(JobGatewayRoute.job_id == job_id)
        )
        await session.execute(
            sa.delete(JobSubmission).where(JobSubmission.job_id == job_id)
        )
        assert await _sent_messages(session, heard) == ["studio-in-use:jobs"]
        await session.execute(
            sa.delete(ModelEndpoint).where(ModelEndpoint.endpoint_id == other)
        )
        assert await _sent(session, heard) == {f"studio-in-use:{other}"}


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
    job = control.StudioLoadJob("req", "alias", datetime.now(UTC))
    task = asyncio.create_task(control._wait_for_endpoint(Session, endpoint))
    try:
        await asyncio.wait_for(read.wait(), 1)
        await asyncio.sleep(0)
        assert closed and not hasattr(job, "phase")
        wakes.receive(None, 0, LIVE_CHANNEL, f"studio-in-use:{unrelated}")
        await asyncio.sleep(0.05)
        assert calls == 1 and not task.done()
        wakes.receive(None, 0, LIVE_CHANNEL, f"studio-in-use:{endpoint}")
        await asyncio.wait_for(task, 1)
        assert calls == 2 and not hasattr(job, "phase") and closed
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
    job = control.StudioLoadJob("req", "alias", datetime.now(UTC))
    await asyncio.wait_for(control._wait_for_endpoint(Session, endpoint), 1)
    assert calls == 2 and not hasattr(job, "phase")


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
    job = control.StudioLoadJob("req", "alias", datetime.now(UTC))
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
            assert calls == 2 and not hasattr(job, "phase")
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
    job = control.StudioLoadJob("req", "alias", datetime.now(UTC))
    task = asyncio.create_task(control._wait_for_endpoint(Session, uuid4()))
    try:
        await asyncio.wait_for(snapshot.wait(), 1)
        released = True
        await asyncio.wait_for(task, 1)
        assert decisions == [True, False] and not hasattr(job, "phase")
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_real_committed_release_wakes_only_the_affected_wait(
    isolated_engine, monkeypatch
):
    """An unrelated commit does not reread; the real release wakes the SQL wait."""
    from ge_api.services import studio_control as control
    from ge_api.services.task_share_invalidation import TaskShareAuthorizationListener
    from ge_api.services.worker_wakes import WorkerWakes

    engine = isolated_engine
    factory = async_sessionmaker(engine, expire_on_commit=False)
    user = f"studio-wait-{uuid4()}"
    endpoint, other, job_id = uuid4(), uuid4(), uuid4()
    alias = f"sh-{uuid4().hex[:8]}-wait"
    async with factory.begin() as session:
        session.add(User(user_id=user, role=Role.CONTRIBUTOR))
        await session.flush()
        for endpoint_id in (endpoint, other):
            session.add(
                ModelEndpoint(
                    endpoint_id=endpoint_id,
                    user_id=user,
                    label=str(endpoint_id),
                    access=EndpointAccess.PUBLIC_URL,
                    public_url="https://studio.example.com",
                    status=EndpointStatus.CONNECTED,
                    server_kind=ServerKind.UNSLOTH_STUDIO,
                )
            )
        await session.flush()
        session.add(
            EndpointModel(
                endpoint_id=endpoint,
                model_id="test/model",
                display_name="test",
                gateway_alias=alias,
                seen_at=datetime.now(UTC),
            )
        )
        session.add(
            JobSubmission(
                job_id=job_id,
                status=RunStatus.RUNNING,
                submitted_by=user,
                harbor_job_config={},
                gateway_route=JobGatewayRoute(
                    gateway_id="https://gateway.example",
                    key_alias=str(job_id),
                    model=alias,
                    secret_ref=f"secret://gateway/{job_id}",
                ),
            )
        )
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
    monkeypatch.setattr(control, "worker_wakes", wakes, raising=False)
    original = control._endpoint_in_use
    first_read = asyncio.Event()
    reads = []

    async def count(session, endpoint_id):
        """Record each real SQL predicate decision."""
        result = await original(session, endpoint_id)
        reads.append(result)
        first_read.set()
        return result

    monkeypatch.setattr(control, "_endpoint_in_use", count)
    job = control.StudioLoadJob("req", alias, datetime.now(UTC))
    wait = asyncio.create_task(control._wait_for_endpoint(factory, endpoint))
    try:
        await asyncio.wait_for(first_read.wait(), 2)
        with wakes.subscription([f"studio-in-use:{other}"]) as other_changed:
            async with factory.begin() as session:
                session.add(
                    EndpointModel(
                        endpoint_id=other,
                        model_id="test/other",
                        display_name="other",
                        gateway_alias=f"sh-{uuid4().hex[:8]}-other",
                        seen_at=datetime.now(UTC),
                    )
                )
            await asyncio.wait_for(other_changed.wait(), 2)
        assert reads == [True] and not wait.done()
        async with factory.begin() as session:
            await session.execute(
                sa.update(JobSubmission)
                .where(JobSubmission.job_id == job_id)
                .values(status=RunStatus.SUCCEEDED)
            )
        await asyncio.wait_for(wait, 2)
        assert reads == [True, False] and not hasattr(job, "phase")
    finally:
        wait.cancel()
        await asyncio.gather(wait, return_exceptions=True)
        await listener.close()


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
    job = control.StudioLoadJob("req", "alias", datetime.now(UTC))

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
    assert not hasattr(job, "phase") and not wakes._waiters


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


async def test_terminal_commit_racing_alias_refresh_cannot_lose_wake(
    isolated_engine, monkeypatch
):
    """A terminal write invisible to a rename still wakes after its own commit."""
    from datetime import timedelta

    from ge_api.db.tables import StudioLoadJob
    from ge_api.services import endpoints
    from ge_api.services import studio_control as control
    from ge_api.services.task_share_invalidation import TaskShareAuthorizationListener
    from ge_api.services.worker_wakes import WorkerWakes
    from ge_core.models.self_hosted import gateway_alias

    engine = isolated_engine
    factory = async_sessionmaker(engine, expire_on_commit=False)
    endpoint, anchor_job, race_job = uuid4(), uuid4(), uuid4()
    user = f"studio-race-{uuid4()}"
    race_model, anchor_model = "test/race", "test/anchor"
    old_alias = gateway_alias(endpoint, race_model, "Q4")
    new_alias = gateway_alias(endpoint, race_model, "Q8")
    anchor_alias = gateway_alias(endpoint, anchor_model, "Q4")
    async with factory.begin() as session:
        session.add(User(user_id=user, role=Role.CONTRIBUTOR))
        await session.flush()
        session.add(
            ModelEndpoint(
                endpoint_id=endpoint,
                user_id=user,
                label="race",
                access=EndpointAccess.PUBLIC_URL,
                public_url="https://studio.example.com",
                status=EndpointStatus.CONNECTED,
                server_kind=ServerKind.UNSLOTH_STUDIO,
                studio_load_expires_at=datetime.now(UTC) + timedelta(hours=1),
            )
        )
        await session.flush()
        session.add(
            StudioLoadJob(
                endpoint_id=endpoint,
                load_request_id="req-race-owner",
                gateway_alias=old_alias,
                model_id=race_model,
                started_at=datetime.now(UTC),
                state="loading",
            )
        )
        for model_id, alias in ((race_model, old_alias), (anchor_model, anchor_alias)):
            session.add(
                EndpointModel(
                    endpoint_id=endpoint,
                    model_id=model_id,
                    display_name=model_id,
                    gateway_alias=alias,
                    quantization="Q4",
                    seen_at=datetime.now(UTC),
                )
            )
        for job_id, alias in ((anchor_job, anchor_alias), (race_job, new_alias)):
            session.add(
                JobSubmission(
                    job_id=job_id,
                    status=RunStatus.RUNNING,
                    submitted_by=user,
                    harbor_job_config={},
                    gateway_route=JobGatewayRoute(
                        gateway_id="https://gateway.example",
                        key_alias=str(job_id),
                        model=alias,
                        secret_ref=f"secret://gateway/{job_id}",
                    ),
                )
            )
    wakes = WorkerWakes()
    marker = asyncio.Event()
    owner_events: list[str] = []

    def receive(connection, pid, channel, payload):
        """Observe the marker and route actual subjects to the waiter."""
        if payload == "studio-race-marker":
            marker.set()
        if payload.startswith("endpoints:"):
            owner_events.append(payload)
        wakes.receive(connection, pid, channel, payload)

    listener = TaskShareAuthorizationListener(
        engine.url.render_as_string(hide_password=False),
        channels={LIVE_CHANNEL: receive},
        on_reconnect=(wakes.resync,),
        on_disconnect=(wakes.disconnect,),
    )
    await listener.start()
    assert listener.connected
    wakes.resync()
    monkeypatch.setattr(control, "worker_wakes", wakes)
    original = control._endpoint_in_use
    decisions = asyncio.Queue()

    async def observed(session, endpoint_id):
        """Keep each real SQL decision in its commit order."""
        result = await original(session, endpoint_id)
        decisions.put_nowait(result)
        return result

    monkeypatch.setattr(control, "_endpoint_in_use", observed)
    job = control.StudioLoadJob("race", old_alias, datetime.now(UTC))
    assert not hasattr(job, "phase")
    waiter = asyncio.create_task(control._wait_for_endpoint(factory, endpoint))
    try:
        assert await asyncio.wait_for(decisions.get(), 2) is True
        async with factory() as terminal:
            # This trigger sees the old alias, so its transaction cannot map new_alias.
            await terminal.execute(
                sa.update(JobSubmission)
                .where(JobSubmission.job_id == race_job)
                .values(terminal_status=RunStatus.SUCCEEDED)
            )
            async with factory.begin() as refresh:
                row = await refresh.get(ModelEndpoint, endpoint)
                assert row is not None
                await endpoints._lock(refresh, row)
                model = next(item for item in row.models if item.model_id == race_model)
                names = {
                    name
                    for item in row.models
                    for name in endpoints._deployment_names(item)
                }
                held = await endpoints._aliases_held(refresh, names)
                taken = await endpoints._aliases_taken(refresh, endpoint)
                assert old_alias not in held and anchor_alias in held
                model.quantization = "Q8"
                assert (
                    endpoints._realias(model, taken, held, build_changed=True)
                    is not None
                )
                assert model.gateway_alias == new_alias
                await refresh.flush()
            assert await asyncio.wait_for(decisions.get(), 2) is True
            async with factory.begin() as anchor:
                await anchor.execute(
                    sa.update(JobSubmission)
                    .where(JobSubmission.job_id == anchor_job)
                    .values(terminal_status=RunStatus.SUCCEEDED)
                )
            assert await asyncio.wait_for(decisions.get(), 2) is True
            async with factory.begin() as barrier:
                await barrier.execute(
                    sa.select(sa.func.pg_notify(LIVE_CHANNEL, "studio-race-marker"))
                )
            await asyncio.wait_for(marker.wait(), 2)
            owner_events.clear()
            marker.clear()
            await terminal.commit()
        await asyncio.wait_for(asyncio.shield(waiter), 2)
        # The marker follows both the source commit and the waiter's owner wake.
        async with factory.begin() as writer:
            await writer.execute(
                sa.select(sa.func.pg_notify(LIVE_CHANNEL, "studio-race-marker"))
            )
        await asyncio.wait_for(marker.wait(), 2)
        assert owner_events == [f"endpoints:{user}"]
        async with factory() as reader:
            assert await original(reader, endpoint) is False
    finally:
        waiter.cancel()
        await asyncio.gather(waiter, return_exceptions=True)
        await listener.close()


async def test_waiting_for_trials_wakes_the_page_once_at_start_and_once_at_end(
    isolated_engine,
    tmp_path,
    monkeypatch,
):
    """Committed use changes wake an owner's open page at both wait edges."""
    from datetime import timedelta

    from sqlalchemy.orm import selectinload
    from test_studio_control_api import FakeResolver, FakeServer

    from ge_api.db.tables import StudioLoadJob
    from ge_api.routers.studio_control import _progress_status
    from ge_api.services import studio_control as control
    from ge_core.adapters.local_secrets import LocalFileSecretStore
    from ge_core.config import Settings

    fixed_now = datetime.now(UTC)

    class Clock:
        """Keep the progress reader's clock fixed throughout commit-driven rereads."""

        @staticmethod
        def now(_timezone):
            """Return the same time before and after every use transition."""
            return fixed_now

    monkeypatch.setattr(control, "datetime", Clock)
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    owner, stranger = f"wait-owner-{uuid4()}", f"wait-stranger-{uuid4()}"
    endpoint, other, job_id = uuid4(), uuid4(), uuid4()
    alias = f"sh-{uuid4().hex[:8]}-wait"
    async with factory.begin() as seed:
        seed.add_all(
            [
                User(user_id=owner, role=Role.CONTRIBUTOR),
                User(user_id=stranger, role=Role.CONTRIBUTOR),
            ]
        )
        await seed.flush()
        for endpoint_id, user in ((endpoint, owner), (other, stranger)):
            seed.add(
                ModelEndpoint(
                    endpoint_id=endpoint_id,
                    user_id=user,
                    label="wait-page",
                    access=EndpointAccess.PUBLIC_URL,
                    public_url="https://studio.example.com",
                    status=EndpointStatus.CONNECTED,
                    server_kind=ServerKind.UNSLOTH_STUDIO,
                    studio_load_expires_at=(
                        fixed_now + timedelta(hours=1)
                        if endpoint_id == endpoint
                        else None
                    ),
                )
            )
        await seed.flush()
        seed.add(
            EndpointModel(
                endpoint_id=endpoint,
                model_id="test/wait",
                display_name="Wait",
                gateway_alias=alias,
                seen_at=fixed_now,
                loaded=False,
            )
        )
        seed.add(
            StudioLoadJob(
                endpoint_id=endpoint,
                load_request_id="req-wait-page",
                gateway_alias=alias,
                model_id="test/wait",
                started_at=fixed_now,
                state="loading",
            )
        )
        seed.add(
            JobSubmission(
                job_id=job_id,
                status=RunStatus.RUNNING,
                submitted_by=owner,
                harbor_job_config={},
                gateway_route=JobGatewayRoute(
                    gateway_id="https://gateway.example",
                    key_alias=str(job_id),
                    model=alias,
                    secret_ref=f"secret://gateway/{job_id}",
                ),
            )
        )
    server = FakeServer({("GET", "/v1/load-progress"): (200, {"phase": None})})
    resolver = FakeResolver({"studio.example.com": ("1.1.1.1",)})
    settings, store = (
        Settings(_env_file=None),
        LocalFileSecretStore(tmp_path / "secrets"),
    )
    waiting = "waiting for running trials before applying settings"
    woken: list[str | None] = []

    async def read_page():
        """Read the same progress data the open Servers form displays."""
        async with factory() as reader:
            current = await reader.scalar(
                sa.select(ModelEndpoint)
                .where(ModelEndpoint.endpoint_id == endpoint)
                .options(
                    selectinload(ModelEndpoint.models), selectinload(ModelEndpoint.slot)
                )
            )
            view = await control.progress(
                reader, store, settings, resolver, server, current, alias
            )
            return _progress_status(view)

    decisions = asyncio.Queue()
    waiter = None
    original_in_use = control._endpoint_in_use

    async def observe_use(reader, endpoint_id):
        """Record the real waiter's reads without counting independent page reads."""
        result = await original_in_use(reader, endpoint_id)
        if asyncio.current_task() is waiter:
            decisions.put_nowait(result)
        return result

    monkeypatch.setattr(control, "_endpoint_in_use", observe_use)
    async with (
        _wait_listener(isolated_engine, monkeypatch),
        _heard(isolated_engine) as heard,
        factory() as writer,
    ):

        async def next_page_wake():
            """Reread the page only after the real waiter's owner notice arrives."""
            while True:
                subject = await asyncio.wait_for(heard.get(), 5)
                if subject.startswith("endpoints:"):
                    assert subject == f"endpoints:{owner}"
                    woken.append((await read_page()).phase)
                    return

        async def commit_and_reread():
            """Drain notices through a commit marker, retaining owner-scoped rereads."""
            marker = f"page-marker:{uuid4()}"
            await writer.execute(sa.select(sa.func.pg_notify(LIVE_CHANNEL, marker)))
            await writer.commit()
            subjects = []
            while (subject := await asyncio.wait_for(heard.get(), 5)) != marker:
                subjects.append(subject)
                if subject.startswith("endpoints:"):
                    assert subject == f"endpoints:{owner}"
                    woken.append((await read_page()).phase)
            return subjects

        waiter = asyncio.create_task(control._wait_for_endpoint(factory, endpoint))
        try:
            assert await asyncio.wait_for(decisions.get(), 5) is True
            await next_page_wake()
            assert woken == [waiting]
            await writer.execute(
                sa.update(JobGatewayRoute)
                .where(JobGatewayRoute.job_id == job_id)
                .values(deployment_alias=alias)
            )
            held_subjects = await commit_and_reread()
            assert "studio-in-use:jobs" in held_subjects
            assert await asyncio.wait_for(decisions.get(), 5) is True
            assert woken == [waiting]
            change = sa.update(JobSubmission).where(JobSubmission.job_id == job_id)
            await writer.execute(change.values(status=RunStatus.SUCCEEDED))
            await writer.rollback()
            assert not any(
                s.startswith("endpoints:") for s in await commit_and_reread()
            )
            assert (await read_page()).phase == waiting
            await writer.execute(change.values(status=RunStatus.SUCCEEDED))
            ended_subjects = await commit_and_reread()
            assert "studio-in-use:jobs" in ended_subjects
            assert await asyncio.wait_for(decisions.get(), 5) is False
            await asyncio.wait_for(waiter, 5)
            if len(woken) == 1:
                await next_page_wake()
            await commit_and_reread()
            assert woken == [waiting, None]
            assert Clock.now(UTC) == fixed_now
            assert (await read_page()).state == "loading"
            row = await writer.get(StudioLoadJob, endpoint)
            assert row.state == "loading" and row.error is None
            assert "phase" not in StudioLoadJob.__table__.columns
        finally:
            waiter.cancel()
            await asyncio.gather(waiter, return_exceptions=True)


async def test_use_commit_wakes_a_load_created_after_its_update_statement(
    isolated_engine, tmp_path, monkeypatch
):
    """A use commit wakes a load whose page opened after the update statement ran."""
    from datetime import timedelta

    from sqlalchemy.orm import selectinload
    from test_studio_control_api import FakeResolver, FakeServer

    from ge_api.db.tables import StudioLoadJob
    from ge_api.routers.studio_control import _progress_status
    from ge_api.services import studio_control as control
    from ge_core.adapters.local_secrets import LocalFileSecretStore
    from ge_core.config import Settings

    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    owner = f"late-wait-owner-{uuid4()}"
    endpoint, job_id = uuid4(), uuid4()
    alias = f"sh-{uuid4().hex[:8]}-late-wait"
    async with factory.begin() as seed:
        seed.add(User(user_id=owner, role=Role.CONTRIBUTOR))
        await seed.flush()
        seed.add(
            ModelEndpoint(
                endpoint_id=endpoint,
                user_id=owner,
                label="late-wait-page",
                access=EndpointAccess.PUBLIC_URL,
                public_url="https://studio.example.com",
                status=EndpointStatus.CONNECTED,
                server_kind=ServerKind.UNSLOTH_STUDIO,
            )
        )
        await seed.flush()
        seed.add(
            EndpointModel(
                endpoint_id=endpoint,
                model_id="test/late-wait",
                display_name="Wait",
                gateway_alias=alias,
                seen_at=datetime.now(UTC),
                loaded=False,
            )
        )
        seed.add(
            JobSubmission(
                job_id=job_id,
                status=RunStatus.RUNNING,
                submitted_by=owner,
                harbor_job_config={},
                gateway_route=JobGatewayRoute(
                    gateway_id="https://gateway.example",
                    key_alias=str(job_id),
                    model=alias,
                    secret_ref=f"secret://gateway/{job_id}",
                ),
            )
        )
    server = FakeServer({("GET", "/v1/load-progress"): (200, {"phase": None})})
    resolver = FakeResolver({"studio.example.com": ("1.1.1.1",)})
    store = LocalFileSecretStore(tmp_path / "secrets")
    settings = Settings(_env_file=None)
    woken: list[str | None] = []
    waiting = "waiting for running trials before applying settings"

    async def read_page():
        """Read live wait text from the API's authoritative progress service."""
        async with factory() as reader:
            current = await reader.scalar(
                sa.select(ModelEndpoint)
                .where(ModelEndpoint.endpoint_id == endpoint)
                .options(
                    selectinload(ModelEndpoint.models), selectinload(ModelEndpoint.slot)
                )
            )
            view = await control.progress(
                reader, store, settings, resolver, server, current, alias
            )
            return _progress_status(view)

    # begin_load and worker admission share 0x474521, serializing new running jobs.
    # This witness retains the release race with a running job already present.
    async with (
        _wait_listener(isolated_engine, monkeypatch),
        _heard(isolated_engine) as heard,
        factory() as original,
    ):

        async def delivered_page_changes():
            """Reread only for owner notices committed before an ordered marker."""
            marker = f"late-page-marker:{uuid4()}"
            async with factory.begin() as barrier:
                await barrier.execute(
                    sa.select(sa.func.pg_notify(LIVE_CHANNEL, marker))
                )
            subjects = []
            while (subject := await asyncio.wait_for(heard.get(), 5)) != marker:
                subjects.append(subject)
                if subject == f"endpoints:{owner}":
                    woken.append((await read_page()).phase)
            return subjects

        await original.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id == job_id)
            .values(status=RunStatus.SUCCEEDED)
        )
        async with factory.begin() as reserve:
            current = await reserve.get(ModelEndpoint, endpoint)
            current.studio_load_expires_at = datetime.now(UTC) + timedelta(hours=1)
            reserve.add(
                StudioLoadJob(
                    endpoint_id=endpoint,
                    load_request_id="req-after-use-statement",
                    gateway_alias=alias,
                    model_id="test/late-wait",
                    started_at=datetime.now(UTC),
                    state="loading",
                )
            )
        initial = await delivered_page_changes()
        assert f"endpoints:{owner}" in initial
        assert woken == [waiting]
        assert (await read_page()).phase == waiting
        woken.clear()
        waiter = asyncio.create_task(control._wait_for_endpoint(factory, endpoint))
        try:
            while (
                subject := await asyncio.wait_for(heard.get(), 5)
            ) != f"endpoints:{owner}":
                assert not subject.startswith("endpoints:")
            assert (await read_page()).phase == waiting
            await delivered_page_changes()
            woken.clear()
            await original.commit()
            await asyncio.wait_for(waiter, 5)
            terminal = await delivered_page_changes()
            assert (await read_page()).phase is None
            assert woken == [None]
            assert {s for s in terminal if s.startswith("endpoints:")} == {
                f"endpoints:{owner}"
            }
        finally:
            waiter.cancel()
            await asyncio.gather(waiter, return_exceptions=True)


async def test_studio_progress_drop_migration_round_trips(engine):
    """Downgrade restores the four progress columns, nullable, with the trigger that
    watched them; upgrade drops both and the lease column stays watched."""
    path = (
        Path(__file__).resolve().parents[3]
        / "services/api/migrations/versions/20261107_drop_studio_progress.py"
    )
    spec = importlib.util.spec_from_file_location("studio_progress_migration", path)
    assert spec is not None and spec.loader is not None
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    progress = {
        "studio_load_phase": ("text", "YES"),
        "studio_load_bytes_loaded": ("bigint", "YES"),
        "studio_load_bytes_total": ("bigint", "YES"),
        "studio_load_fraction": ("double precision", "YES"),
    }

    def round_trip(connection):
        """Exercise the migration against the real schema in one transaction."""
        columns = sa.text(
            "SELECT column_name, data_type, is_nullable "
            "FROM information_schema.columns "
            "WHERE table_name = 'model_endpoints' "
            "AND left(column_name, length('studio_load_')) = 'studio_load_'"
        )
        watched = sa.text(
            "SELECT lower(pg_get_triggerdef(t.oid)) FROM pg_trigger t "
            "JOIN pg_class c ON c.oid = t.tgrelid "
            "WHERE c.relname = 'model_endpoints' AND t.tgname = 'live_change_update' "
            "AND NOT t.tgisinternal"
        )
        with Operations.context(MigrationContext.configure(connection)):
            present = {row[0]: (row[1], row[2]) for row in connection.execute(columns)}
            assert set(present) == {"studio_load_expires_at"}
            trigger = connection.scalar(watched)
            assert "new.studio_load_expires_at" in trigger
            assert not any(f"new.{name}" in trigger for name in progress)
            migration.downgrade()
            restored = {row[0]: (row[1], row[2]) for row in connection.execute(columns)}
            assert {k: v for k, v in restored.items() if k in progress} == progress
            trigger = connection.scalar(watched)
            assert all(f"new.{name}" in trigger for name in progress)
            assert "new.studio_load_expires_at" in trigger
            migration.upgrade()
            present = {row[0]: (row[1], row[2]) for row in connection.execute(columns)}
            assert set(present) == {"studio_load_expires_at"}
            trigger = connection.scalar(watched)
            assert "new.studio_load_expires_at" in trigger
            assert not any(f"new.{name}" in trigger for name in progress)

    async with engine.connect() as connection:
        transaction = await connection.begin()
        try:
            await connection.run_sync(round_trip)
        finally:
            await transaction.rollback()
