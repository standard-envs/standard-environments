from __future__ import annotations

import asyncio
import logging

import pytest

import ge_api.services.task_share_invalidation as invalidation_module
from ge_api.services.task_share_invalidation import (
    TaskShareAuthorizationListener,
)
from ge_core.ports.identity import Principal, Role

CONTRIBUTOR = Principal(user_id="dev-contributor", role=Role.CONTRIBUTOR)


class _FakeListenerConnection:
    def __init__(
        self,
        *,
        add_error: BaseException | None = None,
        close_error: BaseException | None = None,
    ) -> None:
        """Configure the fake listener connection's scripted errors and state."""
        self.closed = False
        self.termination_listeners = set()
        self.add_error = add_error
        self.close_error = close_error
        self.close_calls = 0
        self.terminate_calls = 0

    async def add_listener(self, *_args) -> None:
        """Raise `add_error` when configured, else accept the subscription."""
        if self.add_error is not None:
            raise self.add_error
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
        """Count the close attempt, raising `close_error` or terminating."""
        self.close_calls += 1
        if self.close_error is not None:
            raise self.close_error
        self.terminate()

    def terminate(self) -> None:
        """Count the termination, mark closed, and notify listeners once."""
        self.terminate_calls += 1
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


async def test_connect_returns_false_and_terminates_when_close_raises(
    monkeypatch, caplog
) -> None:
    """Cleanup close() failure after add_listener error logs WARNING and returns
    False."""
    conn = _FakeListenerConnection(
        add_error=RuntimeError("subscribe failed"),
        close_error=ConnectionError("unexpected connection_lost() call"),
    )

    async def fake_connect_one(*_args, **_kwargs) -> _FakeListenerConnection:
        """Return the scripted fake listener connection for _connect."""
        return conn

    monkeypatch.setattr(invalidation_module, "connect_one", fake_connect_one)
    caplog.set_level(logging.WARNING, logger=invalidation_module.logger.name)
    listener = TaskShareAuthorizationListener(
        "postgresql+asyncpg://ge:ge@localhost/ge",
        channels={"ge_live_changes": lambda *_args: None},
    )

    assert not await listener._connect()
    assert listener._connection is None
    assert conn.close_calls == 1
    assert conn.terminate_calls == 1
    assert conn.closed
    warnings = [r for r in caplog.records if r.levelname == "WARNING"]
    assert warnings[0].getMessage() == (
        "PostgreSQL listener could not close its connection during connect cleanup: "
        "ConnectionError: unexpected connection_lost() call"
    )
    assert warnings[0].exc_info is None
    assert warnings[1].getMessage() == (
        "PostgreSQL notification listener unavailable; retrying connection"
    )


async def test_connect_preserves_cancel_and_terminates_when_close_raises(
    monkeypatch, caplog
) -> None:
    """Cleanup close() failure during cancelled _connect() still raises
    CancelledError."""
    conn = _FakeListenerConnection(
        add_error=asyncio.CancelledError(),
        close_error=ConnectionError("unexpected connection_lost() call"),
    )

    async def fake_connect_one(*_args, **_kwargs) -> _FakeListenerConnection:
        """Return the scripted fake listener connection for _connect."""
        return conn

    monkeypatch.setattr(invalidation_module, "connect_one", fake_connect_one)
    caplog.set_level(logging.WARNING, logger=invalidation_module.logger.name)
    listener = TaskShareAuthorizationListener(
        "postgresql+asyncpg://ge:ge@localhost/ge",
        channels={"ge_live_changes": lambda *_args: None},
    )

    with pytest.raises(asyncio.CancelledError):
        await listener._connect()

    assert listener._connection is None
    assert conn.close_calls == 1
    assert conn.terminate_calls == 1
    assert conn.closed
    warnings = [r for r in caplog.records if r.levelname == "WARNING"]
    assert [r.getMessage() for r in warnings] == [
        "PostgreSQL listener could not close its connection during connect cancel: "
        "ConnectionError: unexpected connection_lost() call"
    ]
    assert warnings[0].exc_info is None


async def test_connect_terminates_and_reraises_when_close_cancelled(
    monkeypatch,
) -> None:
    """Cancelling cleanup close() inside _connect() terminates and re-raises."""
    conn = _FakeListenerConnection(
        add_error=RuntimeError("subscribe failed"),
        close_error=asyncio.CancelledError(),
    )

    async def fake_connect_one(*_args, **_kwargs) -> _FakeListenerConnection:
        """Return the scripted fake listener connection for _connect."""
        return conn

    monkeypatch.setattr(invalidation_module, "connect_one", fake_connect_one)
    listener = TaskShareAuthorizationListener(
        "postgresql+asyncpg://ge:ge@localhost/ge",
        channels={"ge_live_changes": lambda *_args: None},
    )

    with pytest.raises(asyncio.CancelledError):
        await listener._connect()

    assert listener._connection is None
    assert conn.close_calls == 1
    assert conn.terminate_calls == 1
    assert conn.closed
