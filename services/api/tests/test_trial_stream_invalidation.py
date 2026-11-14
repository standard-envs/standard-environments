from __future__ import annotations

import asyncio
import sys
from contextlib import AsyncExitStack, suppress
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker

import ge_api.main as main_module
import ge_api.services.task_share_invalidation as invalidation_module
from ge_api.db.tables import (
    Contributor,
    JobSubmission,
    Task,
    TaskShare,
    User,
    ValidityGateRun,
)
from ge_api.main import create_app, lifespan
from ge_api.routers import trials as trials_router
from ge_api.services.authoring import create_or_resume_draft
from ge_api.services.bundles import ingest_bundle
from ge_api.services.task_share_invalidation import (
    TASK_SHARE_INVALIDATION_APPLICATION,
    TaskShareAuthorizationListener,
)
from ge_api.services.trial_stream import TrialStreamWakes
from ge_api.services.visibility import revoke_share
from ge_api.settings import ApiSettings
from ge_api.testing import as_user, write_bundle
from ge_core.adapters.factory import build_services
from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.live_trajectory import (
    LiveStreamMeta,
    LiveStreamState,
    make_stream_ref,
    write_meta,
)
from ge_core.models.task import GateRung, TaskVisibility
from ge_core.models.user import ContributorStatus
from ge_core.ports.identity import Principal, Role
from ge_core.ports.runner import RunStatus

CONTRIBUTOR = Principal(user_id="dev-contributor", role=Role.CONTRIBUTOR)


class _FakeListenerConnection:
    def __init__(self) -> None:
        self.closed = False
        self.termination_listeners = set()

    async def add_listener(self, *_args) -> None:
        return None

    async def remove_listener(self, *_args) -> None:
        return None

    def add_termination_listener(self, callback) -> None:
        self.termination_listeners.add(callback)

    def remove_termination_listener(self, callback) -> None:
        self.termination_listeners.remove(callback)

    def is_closed(self) -> bool:
        return self.closed

    async def close(self) -> None:
        self.terminate()

    def terminate(self) -> None:
        if self.closed:
            return
        self.closed = True
        for callback in tuple(self.termination_listeners):
            callback(self)


async def _wait_until(predicate) -> None:
    for _ in range(100):
        if predicate():
            return
        await asyncio.sleep(0)
    raise AssertionError("condition was not reached")


async def test_listener_reconnects_after_connection_termination(monkeypatch) -> None:
    first = _FakeListenerConnection()
    replacement = _FakeListenerConnection()
    second_replacement = _FakeListenerConnection()
    outcomes = [
        first,
        ConnectionError("postgres unavailable"),
        replacement,
        second_replacement,
    ]
    calls = 0

    async def connect(*_args, **_kwargs):
        nonlocal calls
        outcome = outcomes[calls]
        calls += 1
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(invalidation_module.asyncpg, "connect", connect)
    monkeypatch.setattr(invalidation_module, "TASK_SHARE_RECONNECT_DELAYS", (0,))
    listener = TaskShareAuthorizationListener("postgresql+asyncpg://ge:ge@localhost/ge")

    await listener.start()
    first.terminate()
    await _wait_until(lambda: listener._connection is replacement)

    assert calls == 3
    assert sum(not connection.closed for connection in (first, replacement)) == 1
    replacement.terminate()
    await _wait_until(lambda: listener._connection is second_replacement)

    assert calls == 4
    assert (
        sum(
            not connection.closed
            for connection in (first, replacement, second_replacement)
        )
        == 1
    )
    await listener.close()
    assert second_replacement.closed
    assert listener._supervisor_task is None


async def test_listener_close_stops_reconnect_attempts(monkeypatch) -> None:
    first = _FakeListenerConnection()
    calls = 0

    async def connect(*_args, **_kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            return first
        raise ConnectionError("postgres unavailable")

    monkeypatch.setattr(invalidation_module.asyncpg, "connect", connect)
    monkeypatch.setattr(invalidation_module, "TASK_SHARE_RECONNECT_DELAYS", (0,))
    listener = TaskShareAuthorizationListener("postgresql+asyncpg://ge:ge@localhost/ge")

    await listener.start()
    first.terminate()
    await _wait_until(lambda: calls >= 2)
    await listener.close()
    calls_after_close = calls
    await asyncio.sleep(0)
    await asyncio.sleep(0)

    assert calls == calls_after_close
    assert listener._connection is None
    assert listener._supervisor_task is None


async def test_committed_revoke_on_replica_a_closes_replica_b_stream_immediately(
    isolated_engine, tmp_path: Path, monkeypatch
) -> None:
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    storage = LocalFileStorage(tmp_path / "blobs")
    services = replace(build_services(), storage=storage)
    trial_dir: Path

    async with factory() as session:
        session.add_all(
            [
                User(
                    user_id="dev-contributor",
                    role=Role.CONTRIBUTOR,
                    display_name="Dev Contributor",
                ),
                User(
                    user_id="dev-reviewer",
                    role=Role.CONTRIBUTOR,
                    display_name="Dev Reviewer",
                ),
            ]
        )
        await session.flush()
        session.add(
            Contributor(
                user_id="dev-contributor",
                handle="dev-contributor",
                status=ContributorStatus.ACTIVE,
            )
        )
        await session.flush()
        task = (
            await ingest_bundle(
                session,
                storage,
                CONTRIBUTOR,
                write_bundle(tmp_path / "bundle", name="stream/shared"),
                layered=True,
            )
        ).task
        task.visibility = TaskVisibility.COLLABORATIVE
        session.add(
            TaskShare(
                task_id=task.task_id,
                user_id="dev-reviewer",
                can_edit=True,
                granted_by="dev-contributor",
            )
        )
        draft = await create_or_resume_draft(
            session, storage, CONTRIBUTOR, task.task_id
        )
        job_id = uuid4()
        trial_dir = tmp_path / "jobs" / str(job_id) / "nop__live"
        trial_dir.mkdir(parents=True)
        stream_ref = make_stream_ref(job_id, trial_dir.name)
        session.add(
            JobSubmission(
                job_id=job_id,
                task_id=None,
                env=[],
                credentials=[],
                submitted_by="dev-reviewer",
                status=RunStatus.RUNNING,
                environment="docker",
                harbor_job_config={},
                output_dir=str(trial_dir.parent),
                external_ref="two-replica",
            )
        )
        await session.flush()
        session.add(
            ValidityGateRun(
                job_id=job_id,
                task_id=None,
                draft_revision_id=draft.current_revision_id,
                digest=draft.harbor_digest,
                rung=GateRung.NOP,
                oracle_authorized=False,
                quality_estimated_usd=0.0,
            )
        )
        write_meta(
            trial_dir,
            LiveStreamMeta(
                stream_ref=stream_ref,
                trial_name=trial_dir.name,
                agent_name="nop",
                model_name="none",
                state=LiveStreamState.RUNNING,
                last_step_id=0,
                trial_id=None,
            ),
        )
        await session.commit()

    database_url = isolated_engine.url.render_as_string(hide_password=False)
    settings = ApiSettings(database_url=database_url)

    async def no_dispose() -> None:
        return None

    monkeypatch.setattr(main_module, "get_sessionmaker", lambda *_args: factory)
    monkeypatch.setattr(
        main_module, "build_services", lambda *_args, **_kwargs: services
    )
    monkeypatch.setattr(main_module, "dispose_engine", no_dispose)

    replica_a = create_app(settings)
    replica_b = create_app(settings)
    stream_request: asyncio.Task[httpx.Response] | None = None
    async with AsyncExitStack() as stack:
        await stack.enter_async_context(lifespan(replica_a))
        await stack.enter_async_context(lifespan(replica_b))
        async with isolated_engine.connect() as connection:
            listener_connections = await connection.scalar(
                sa.text(
                    "SELECT count(*) FROM pg_stat_activity "
                    "WHERE datname = current_database() AND application_name = :name"
                ),
                {"name": TASK_SHARE_INVALIDATION_APPLICATION},
            )
        assert listener_connections == 2
        client_a = await stack.enter_async_context(
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=replica_a),
                base_url="http://replica-a",
            )
        )
        client_b = await stack.enter_async_context(
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=replica_b),
                base_url="http://replica-b",
            )
        )
        stream_request = asyncio.create_task(
            client_b.get(
                f"/trials/{stream_ref}/stream", headers=as_user("dev-reviewer")
            )
        )
        await asyncio.sleep(0.1)
        assert not stream_request.done()

        async with factory() as rollback_session:
            rollback_task = await rollback_session.get(Task, task.task_id)
            assert rollback_task is not None
            assert await revoke_share(
                rollback_session,
                rollback_task,
                CONTRIBUTOR,
                "dev-reviewer",
            )
            await rollback_session.rollback()
        await asyncio.sleep(0.3)
        assert not stream_request.done()

        revoke = await client_a.delete(
            f"/tasks/{task.task_id}/shares/dev-reviewer",
            headers=as_user("dev-contributor"),
        )
        assert revoke.status_code == 204, revoke.text
        response = await asyncio.wait_for(asyncio.shield(stream_request), timeout=1)

        assert response.status_code == 200
        assert '"state":"running"' in response.text
        assert "event: complete" not in response.text

    if stream_request is not None and not stream_request.done():
        running = LiveStreamMeta.model_validate_json(
            (trial_dir / "meta.json").read_text()
        )
        write_meta(
            trial_dir,
            running.model_copy(update={"state": LiveStreamState.COMPLETE}),
        )
        with suppress(asyncio.CancelledError, TimeoutError):
            await stream_request

    assert replica_a.state.trial_stream_authorization_listener.closed
    assert replica_b.state.trial_stream_authorization_listener.closed
    async with isolated_engine.connect() as connection:
        listener_connections = await connection.scalar(
            sa.text(
                "SELECT count(*) FROM pg_stat_activity "
                "WHERE datname = current_database() AND application_name = :name"
            ),
            {"name": TASK_SHARE_INVALIDATION_APPLICATION},
        )
    assert listener_connections == 0


@pytest.fixture
async def replica(isolated_engine, tmp_path, monkeypatch):
    """One API replica over the isolated database with its real LISTEN connection, an
    owner and an admin committed, and a watcher that never reports a file change."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    services = replace(build_services(), storage=LocalFileStorage(tmp_path / "blobs"))
    settings = ApiSettings(
        database_url=isolated_engine.url.render_as_string(hide_password=False)
    )

    async def no_dispose() -> None:
        """Leave the shared test engine open when the app shuts down."""
        return None

    monkeypatch.setattr(main_module, "get_sessionmaker", lambda *_args: factory)
    monkeypatch.setattr(
        main_module, "build_services", lambda *_args, **_kwargs: services
    )
    monkeypatch.setattr(main_module, "dispose_engine", no_dispose)

    async def deaf_watcher(*_args, stop_event, **_kwargs):
        """No file ever changes: only a committed hint can wake the stream."""
        await stop_event.wait()
        yield set()

    monkeypatch.setattr(trials_router, "awatch", deaf_watcher)
    async with factory() as session:
        session.add_all(
            [
                User(user_id="dev-owner", role=Role.CONTRIBUTOR, display_name="Owner"),
                User(user_id="dev-admin", role=Role.ADMIN, display_name="Admin"),
            ]
        )
        await session.commit()
    app = create_app(settings)
    async with lifespan(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://replica"
        ) as client:
            yield SimpleNamespace(
                app=app, client=client, factory=factory, root=tmp_path
            )


async def _owner_job(replica) -> tuple[str, Path]:
    """A running docker job of the owner with one live trial; its stream reference."""
    job_id = uuid4()
    trial_dir = replica.root / "jobs" / str(job_id) / "nop__live"
    trial_dir.mkdir(parents=True)
    trial_dir.parent.chmod(0o700)
    stream_ref = make_stream_ref(job_id, trial_dir.name)
    async with replica.factory() as session:
        session.add(
            JobSubmission(
                job_id=job_id,
                task_id=None,
                env=[],
                credentials=[],
                submitted_by="dev-owner",
                status=RunStatus.RUNNING,
                environment="docker",
                harbor_job_config={},
                output_dir=str(trial_dir.parent),
                external_ref="hints",
            )
        )
        await session.commit()
    write_meta(
        trial_dir,
        LiveStreamMeta(
            stream_ref=stream_ref,
            trial_name=trial_dir.name,
            agent_name="nop",
            model_name="none",
            state=LiveStreamState.RUNNING,
            last_step_id=0,
            trial_id=None,
        ),
    )
    return stream_ref, trial_dir


def _watch_scoping(monkeypatch) -> asyncio.Event:
    """Set once an open stream has scoped its hints, so a test acts only after."""
    scoped = asyncio.Event()
    original = TrialStreamWakes.identify

    def identify(self, subjects):
        """Scope the stream's hints, then say it is scoped."""
        original(self, subjects)
        scoped.set()

    monkeypatch.setattr(TrialStreamWakes, "identify", identify)
    return scoped


def _watch_waiting(monkeypatch) -> asyncio.Event:
    """Set once an open stream waits for a wake, so a test acts on an idle stream."""
    waiting = asyncio.Event()
    original = TrialStreamWakes.until_woken

    async def until_woken(self, *also):
        """Say the stream is waiting, then wait as the stream would."""
        waiting.set()
        await original(self, *also)

    monkeypatch.setattr(TrialStreamWakes, "until_woken", until_woken)
    return waiting


def _count_authorizations(monkeypatch) -> list[int]:
    """One entry per `may_continue_trial_stream` the open streams make."""
    checks: list[int] = []
    original = trials_router.may_continue_trial_stream

    async def counted(*args):
        """Count one authorization check, then make it."""
        checks.append(len(checks) + 1)
        return await original(*args)

    monkeypatch.setattr(trials_router, "may_continue_trial_stream", counted)
    return checks


async def test_a_committed_privacy_change_ends_an_idle_ordinary_stream(
    replica, monkeypatch
) -> None:
    """The admin's stream of the owner's run is idle (no step, no file change); the run
    turning owner-only commits, its trigger's hint reaches the stream through the real
    LISTEN connection, and the stream closes with nothing between but that hint."""
    sleeps: list[float] = []
    original_sleep = asyncio.sleep

    async def spy(delay, *args):
        """Record every delay the trials router asks for."""
        if delay > 0 and "routers/trials.py" in sys._getframe(1).f_code.co_filename:
            sleeps.append(delay)
        return await original_sleep(delay, *args)

    monkeypatch.setattr(asyncio, "sleep", spy)
    scoped = _watch_scoping(monkeypatch)
    stream_ref, _ = await _owner_job(replica)
    request = asyncio.create_task(
        replica.client.get(f"/trials/{stream_ref}/stream", headers=as_user("dev-admin"))
    )
    await asyncio.wait_for(scoped.wait(), timeout=10)
    assert not request.done()

    async with replica.factory() as session:
        await session.execute(
            sa.update(JobSubmission).values(harbor_job_config={"owner_only": True})
        )
        await session.commit()
    response = await asyncio.wait_for(request, timeout=10)

    assert response.status_code == 200, response.text
    assert '"state":"running"' in response.text
    assert "event: complete" not in response.text
    assert sleeps == []


async def test_listener_loss_reauthorizes_once_then_closes_and_refuses_new_streams(
    replica, monkeypatch
) -> None:
    """With LISTEN down a revocation could not reach an idle stream, so it checks once
    more and closes, and a new stream is refused before any read (503, retried with
    backoff by the browser) until the listener is back."""
    monkeypatch.setattr(invalidation_module, "TASK_SHARE_RECONNECT_DELAYS", (60,))
    checks = _count_authorizations(monkeypatch)
    waiting = _watch_waiting(monkeypatch)
    stream_ref, _ = await _owner_job(replica)
    request = asyncio.create_task(
        replica.client.get(f"/trials/{stream_ref}/stream", headers=as_user("dev-admin"))
    )
    await asyncio.wait_for(waiting.wait(), timeout=10)
    listener = replica.app.state.trial_stream_authorization_listener
    assert listener.connected

    await listener._connection.close()
    response = await asyncio.wait_for(request, timeout=10)

    assert response.status_code == 200, response.text
    assert checks == [1, 2], "one check at connect, one more on the loss"
    refused = await replica.client.get(
        f"/trials/{stream_ref}/stream", headers=as_user("dev-admin")
    )
    assert refused.status_code == 503, refused.text
    assert checks == [1, 2], "the refused stream read nothing"
