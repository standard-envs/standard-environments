"""The LISTEN connection is probed, and one that stops answering is dropped."""

import asyncio
import contextlib

import pytest

from ge_api.services import task_share_invalidation as invalidation

INTERVAL = 0.2
DEADLINE = 0.2
SLACK = 1.0


class _Link:
    """Forward TCP to PostgreSQL; `blackhole` makes open links drop bytes, not close."""

    def __init__(self, host: str, port: int) -> None:
        """Remember the real server and start with no links."""
        self._target = (host, port)
        self._server: asyncio.Server | None = None
        self._silent: list[list[bool]] = []
        self._tasks: list[asyncio.Task[None]] = []
        self.connections = 0

    async def start(self) -> int:
        """Listen on a free local port and return it."""
        self._server = await asyncio.start_server(self._accept, "127.0.0.1", 0)
        return self._server.sockets[0].getsockname()[1]

    async def _accept(self, reader, writer) -> None:
        """Pair one client with a fresh upstream connection."""
        self.connections += 1
        up_reader, up_writer = await asyncio.open_connection(*self._target)
        flag = [False]
        self._silent.append(flag)
        for source, sink in ((reader, up_writer), (up_reader, writer)):
            self._tasks.append(asyncio.create_task(self._pipe(source, sink, flag)))

    async def _pipe(self, source, sink, flag: list[bool]) -> None:
        """Copy bytes one way until the source ends, dropping them while silent."""
        try:
            while data := await source.read(65536):
                if not flag[0]:
                    sink.write(data)
                    await sink.drain()
        except (ConnectionError, asyncio.CancelledError):
            pass
        finally:
            sink.close()

    def blackhole(self) -> None:
        """Silence every link open now; links opened later work normally."""
        for flag in self._silent:
            flag[0] = True

    async def stop(self) -> None:
        """Close the listener and every forwarded link."""
        if self._server is not None:
            self._server.close()
        for task in self._tasks:
            task.cancel()
        for task in self._tasks:
            with contextlib.suppress(asyncio.CancelledError):
                await task


@pytest.fixture
async def link(isolated_engine, monkeypatch):
    """A forwarder to the isolated database, with the health timings shortened."""
    monkeypatch.setattr(invalidation, "LISTENER_HEALTH_INTERVAL_SECONDS", INTERVAL)
    monkeypatch.setattr(invalidation, "LISTENER_HEALTH_DEADLINE_SECONDS", DEADLINE)
    monkeypatch.setattr(invalidation, "TASK_SHARE_RECONNECT_DELAYS", (0.05,))
    url = isolated_engine.url
    forwarder = _Link(url.host or "localhost", url.port or 5432)
    port = await forwarder.start()
    forwarder.url = url.set(host="127.0.0.1", port=port).render_as_string(
        hide_password=False
    )
    yield forwarder
    await forwarder.stop()


# Closing a link the listener never dropped hangs, so a missing check fails here.
@pytest.mark.timeout(30, method="signal", func_only=True)
async def test_a_silent_listener_connection_is_dropped_and_every_stream_resyncs(link):
    """A link that stops answering closes within one interval and then reconnects."""
    disconnected, reconnected = asyncio.Event(), asyncio.Event()
    listener = invalidation.TaskShareAuthorizationListener(
        link.url,
        on_disconnect=(disconnected.set,),
        on_reconnect=(reconnected.set,),
    )
    await listener.start()
    try:
        assert listener.connected
        link.blackhole()
        await asyncio.wait_for(disconnected.wait(), INTERVAL + DEADLINE + SLACK)
        await asyncio.wait_for(reconnected.wait(), SLACK)
        assert listener.connected
        assert link.connections == 2
    finally:
        await listener.close()


async def test_a_healthy_listener_connection_is_left_open(link):
    """The probe answers every interval, so nothing closes or reconnects."""
    disconnected = asyncio.Event()
    listener = invalidation.TaskShareAuthorizationListener(
        link.url, on_disconnect=(disconnected.set,)
    )
    await listener.start()
    try:
        await asyncio.sleep(5 * INTERVAL)
        assert listener.connected
        assert not disconnected.is_set()
        assert link.connections == 1
    finally:
        await listener.close()


class _ScriptedConnection:
    """A connection whose UNLISTEN and close each return, raise or hang; the default
    raise is the error the Cloud SQL connector gives on UNLISTEN."""

    def __init__(self, unlisten: str = "raise", close: str = "ok") -> None:
        """Start open; `unlisten` and `close` pick "ok", "raise" or "hang"."""
        self.closed = False
        self.terminated = False
        self.unlisten_attempts: list[str] = []
        self.hanging = asyncio.Event()
        self._modes = {"unlisten": unlisten, "close": close}

    async def _behave(self, call: str, message: str) -> None:
        """Act out the mode chosen for `call`: return, raise, or wait for a cancel."""
        mode = self._modes[call]
        if mode == "raise":
            raise ConnectionError(message)
        if mode == "hang":
            self.hanging.set()
            await asyncio.Event().wait()

    def is_closed(self) -> bool:
        """Whether the connection was closed or terminated."""
        return self.closed or self.terminated

    async def add_listener(self, channel, callback) -> None:
        """Subscribe one channel."""

    def add_termination_listener(self, callback) -> None:
        """Accept the supervisor's termination callback."""

    def remove_termination_listener(self, callback) -> None:
        """Accept the supervisor's termination callback removal."""

    async def remove_listener(self, channel, callback) -> None:
        """Record the attempt, then act out the unlisten mode."""
        self.unlisten_attempts.append(channel)
        await self._behave("unlisten", "unexpected connection_lost() call")

    async def close(self) -> None:
        """Act out the close mode, and mark the connection closed once it returns."""
        await self._behave("close", "close handshake failed")
        self.closed = True

    def terminate(self) -> None:
        """Drop the connection without a close handshake."""
        self.terminated = True


async def _started_listener(monkeypatch, connection):
    """Start a two-channel listener whose connect hands back `connection`."""

    async def connect(*_args, **_kwargs):
        """Hand back the stub connection."""
        return connection

    monkeypatch.setattr(invalidation, "connect_one", connect)
    listener = invalidation.TaskShareAuthorizationListener(
        "postgresql://unused",
        channels={
            "ge_live_changes": lambda *_args: None,
            "ge_task_share_invalidation": lambda *_args: None,
        },
    )
    await listener.start()
    assert listener.connected
    return listener


async def test_a_refused_unlisten_does_not_escape_close(monkeypatch, caplog):
    """A channel that refuses to be left is logged and the connection still ends, so
    close() returns and the listener is closed."""
    connection = _ScriptedConnection()
    caplog.set_level("WARNING", logger=invalidation.logger.name)
    listener = await _started_listener(monkeypatch, connection)

    await listener.close()

    assert listener.closed
    assert connection.closed
    assert not connection.terminated
    assert connection.unlisten_attempts == [
        "ge_live_changes",
        "ge_task_share_invalidation",
    ]
    warnings = [r for r in caplog.records if r.levelname == "WARNING"]
    refusal = "ConnectionError: unexpected connection_lost() call"
    assert [r.getMessage() for r in warnings] == [
        f"PostgreSQL listener could not leave channel ge_live_changes: {refusal}",
        "PostgreSQL listener could not leave channel "
        f"ge_task_share_invalidation: {refusal}",
    ]
    assert all(r.exc_info is None for r in warnings)


async def test_a_failed_close_terminates_the_connection_and_is_logged(
    monkeypatch, caplog
):
    """When connection.close() raises, close() logs it, terminates the connection and
    returns with the listener closed."""
    connection = _ScriptedConnection(unlisten="ok", close="raise")
    caplog.set_level("WARNING", logger=invalidation.logger.name)
    listener = await _started_listener(monkeypatch, connection)

    await listener.close()

    assert listener.closed
    assert not listener.connected
    assert connection.terminated
    assert not connection.closed
    warnings = [r for r in caplog.records if r.levelname == "WARNING"]
    assert [r.getMessage() for r in warnings] == [
        "PostgreSQL listener could not close its connection: "
        "ConnectionError: close handshake failed"
    ]
    assert all(r.exc_info is None for r in warnings)


# A close() that never ends after the cancel would hang, so the timeout fails it.
@pytest.mark.timeout(10, method="signal", func_only=True)
@pytest.mark.parametrize(
    "modes",
    [{"unlisten": "hang"}, {"unlisten": "ok", "close": "hang"}],
    ids=["during-unlisten", "during-close"],
)
async def test_a_cancelled_close_terminates_the_connection_and_reraises(
    monkeypatch, modes
):
    """Cancelling close() mid-cleanup terminates the connection and the cancellation
    reaches the caller."""
    connection = _ScriptedConnection(**modes)
    listener = await _started_listener(monkeypatch, connection)

    closing = asyncio.create_task(listener.close())
    await asyncio.wait_for(connection.hanging.wait(), 5)
    # Review finding shown invalid: one except clause serves a cancel at any channel,
    # and async with frees the connection lock on it.
    closing.cancel()
    with pytest.raises(asyncio.CancelledError):
        await closing

    assert listener.closed
    assert not listener.connected
    assert connection.terminated
    assert not connection.closed
