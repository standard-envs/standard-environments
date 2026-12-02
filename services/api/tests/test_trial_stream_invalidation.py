from __future__ import annotations

import asyncio

import ge_api.services.task_share_invalidation as invalidation_module
from ge_api.services.task_share_invalidation import (
    TaskShareAuthorizationListener,
)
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
