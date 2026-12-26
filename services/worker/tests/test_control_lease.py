"""Exactly one process per deployment serves `control`, whatever host it is on;
the work-dir flock alone lets a second host start a second dispatcher."""

from __future__ import annotations

import asyncio
import logging

import pytest

from ge_worker import control_lease
from ge_worker.schema_gate import WorkerFailFast


def _ignore(_cause: WorkerFailFast) -> None:
    return None


class _FakeConnection:
    """Minimal asyncpg connection fake for lease close and cancellation tests."""

    def __init__(
        self,
        *,
        closed: bool = False,
        lock_result: object = True,
        unlock_error: BaseException | None = None,
        close_error: BaseException | None = None,
        lock_error: BaseException | None = None,
    ) -> None:
        """Configure the fake connection's initial state and scripted errors."""
        self.closed = closed
        self.lock_result = lock_result
        self.unlock_error = unlock_error
        self.close_error = close_error
        self.lock_error = lock_error
        self.executed: list[tuple[object, ...]] = []
        self.close_calls = 0
        self.terminate_calls = 0

    def is_closed(self) -> bool:
        """Return whether the fake connection has been closed or terminated."""
        return self.closed

    async def fetchval(self, *_args: object) -> object:
        """Return the configured lock result or raise `lock_error`."""
        if self.lock_error is not None:
            raise self.lock_error
        return self.lock_result

    async def execute(self, *args: object) -> str:
        """Record the executed statement or raise `unlock_error`."""
        self.executed.append(args)
        if self.unlock_error is not None:
            raise self.unlock_error
        return "OK"

    async def close(self) -> None:
        """Count the close attempt and raise `close_error` when configured."""
        self.close_calls += 1
        if self.close_error is not None:
            raise self.close_error
        self.closed = True

    def terminate(self) -> None:
        """Count the termination and mark the fake connection closed."""
        self.terminate_calls += 1
        self.closed = True


async def test_the_lease_connects_in_process_when_env_names_a_cloud_sql_instance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review (in-process Cloud SQL): the lease dialled the host-less runtime URL,
    so a worker configured from `.env` could not start."""
    from ge_worker import control_lease

    runtime_url = "postgresql+asyncpg://ge-dev-runtime%40proj.iam@/ge"
    seen: dict[str, object] = {}

    class _Held:
        async def fetchval(self, *_args: object) -> object:
            return True

        async def close(self) -> None:
            return None

    async def fake_connect_one(url: str, **kwargs: object) -> _Held:
        seen.update(kwargs, url=url)
        return _Held()

    monkeypatch.setattr(control_lease, "connect_one", fake_connect_one)
    lease = await control_lease.acquire_control_lease(
        runtime_url,
        "local-djb",
        on_lost=_ignore,
        cloud_sql_instance="proj:us-east1:ge-dev-pg",
        cloud_sql_impersonate="ge-dev-runtime@proj.iam.gserviceaccount.com",
    )
    try:
        assert seen["url"] == runtime_url
        assert seen["instance"] == "proj:us-east1:ge-dev-pg"
        assert seen["impersonate"] == "ge-dev-runtime@proj.iam.gserviceaccount.com"
    finally:
        lease._watch.cancel()


async def test_release_terminates_and_logs_warning_when_close_raises(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A lost connection failing close() logs WARNING and terminates cleanly."""
    conn = _FakeConnection(
        close_error=ConnectionError("unexpected connection_lost() call")
    )
    lease = control_lease.ControlLease(conn, 12345)  # type: ignore[arg-type]
    caplog.set_level(logging.WARNING, logger=control_lease.logger.name)

    await lease.release()

    assert conn.close_calls == 1
    assert conn.terminate_calls == 1
    assert conn.closed
    warnings = [r for r in caplog.records if r.levelname == "WARNING"]
    assert [r.getMessage() for r in warnings] == [
        "control lease connection could not close during release: "
        "ConnectionError: unexpected connection_lost() call"
    ]
    assert all(r.exc_info is None for r in warnings)


@pytest.mark.parametrize("stage", ["unlock", "close"])
async def test_release_terminates_and_reraises_when_cancelled(stage: str) -> None:
    """Cancelling release() during unlock or close terminates and re-raises."""
    conn = _FakeConnection(
        unlock_error=asyncio.CancelledError() if stage == "unlock" else None,
        close_error=asyncio.CancelledError() if stage == "close" else None,
    )
    lease = control_lease.ControlLease(conn, 12345)  # type: ignore[arg-type]

    with pytest.raises(asyncio.CancelledError):
        await lease.release()

    assert conn.terminate_calls == 1
    assert conn.closed
    if stage == "unlock":
        assert conn.close_calls == 0
    else:
        assert conn.close_calls == 1


@pytest.mark.parametrize(
    ("lock_result", "lock_error", "expected_exc"),
    [
        (False, None, control_lease.ControlLeaseHeld),
        (True, RuntimeError("lock query boom"), RuntimeError),
    ],
    ids=["lease-held", "lock-error"],
)
async def test_acquire_preserves_original_error_when_close_raises(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    lock_result: object,
    lock_error: BaseException | None,
    expected_exc: type[BaseException],
) -> None:
    """Cleanup close() failure logs WARNING, terminates, and never masks the error."""
    conn = _FakeConnection(
        lock_result=lock_result,
        lock_error=lock_error,
        close_error=ConnectionError("unexpected connection_lost() call"),
    )

    async def fake_connect_one(*_args: object, **_kwargs: object) -> _FakeConnection:
        """Return the scripted fake connection for acquire_control_lease."""
        return conn

    monkeypatch.setattr(control_lease, "connect_one", fake_connect_one)
    caplog.set_level(logging.WARNING, logger=control_lease.logger.name)

    with pytest.raises(expected_exc):
        await control_lease.acquire_control_lease(
            "postgresql+asyncpg://ge:ge@localhost/ge",
            "local-djb",
            on_lost=_ignore,
        )

    assert conn.close_calls == 1
    assert conn.terminate_calls == 1
    assert conn.closed
    warnings = [r for r in caplog.records if r.levelname == "WARNING"]
    assert [r.getMessage() for r in warnings] == [
        "control lease connection could not close during acquire cleanup: "
        "ConnectionError: unexpected connection_lost() call"
    ]
    assert all(r.exc_info is None for r in warnings)


async def test_acquire_terminates_and_reraises_when_close_cancelled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cancelling cleanup close() in acquire_control_lease terminates and re-raises."""
    conn = _FakeConnection(
        lock_result=False,
        close_error=asyncio.CancelledError(),
    )

    async def fake_connect_one(*_args: object, **_kwargs: object) -> _FakeConnection:
        """Return the scripted fake connection for acquire_control_lease."""
        return conn

    monkeypatch.setattr(control_lease, "connect_one", fake_connect_one)

    with pytest.raises(asyncio.CancelledError):
        await control_lease.acquire_control_lease(
            "postgresql+asyncpg://ge:ge@localhost/ge",
            "local-djb",
            on_lost=_ignore,
        )

    assert conn.close_calls == 1
    assert conn.terminate_calls == 1
    assert conn.closed


async def test_release_skips_unlock_and_close_when_already_closed() -> None:
    """An already-closed lease connection skips unlock, close, and terminate."""
    conn = _FakeConnection(closed=True)
    lease = control_lease.ControlLease(conn, 12345)  # type: ignore[arg-type]

    await lease.release()

    assert conn.executed == []
    assert conn.close_calls == 0
    assert conn.terminate_calls == 0


async def test_release_unlocks_and_closes_when_open() -> None:
    """An open healthy lease connection unlocks and closes without terminating."""
    conn = _FakeConnection()
    lease = control_lease.ControlLease(conn, 12345)  # type: ignore[arg-type]

    await lease.release()

    assert conn.executed == [("SELECT pg_advisory_unlock($1)", 12345)]
    assert conn.close_calls == 1
    assert conn.terminate_calls == 0
    assert conn.closed
