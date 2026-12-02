from __future__ import annotations

import asyncio
from dataclasses import replace
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker

import ge_api.main as main_module
import ge_api.services.task_share_invalidation as invalidation_module
from ge_api.db.tables import (
    User,
)
from ge_api.main import create_app, lifespan
from ge_api.routers import trials as trials_router
from ge_api.services.task_share_invalidation import (
    TaskShareAuthorizationListener,
)
from ge_api.settings import ApiSettings
from ge_core.adapters.factory import build_services
from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.ports.identity import Principal, Role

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
