"""The LISTEN connection is probed, and one that stops answering is dropped."""

import asyncio
import contextlib

import pytest

from ge_api.services import task_share_invalidation as invalidation
from ge_api.services.trial_stream_auth_cache import TrialStreamAuthorizationCache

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
        TrialStreamAuthorizationCache(),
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
        link.url, TrialStreamAuthorizationCache(), on_disconnect=(disconnected.set,)
    )
    await listener.start()
    try:
        await asyncio.sleep(5 * INTERVAL)
        assert listener.connected
        assert not disconnected.is_set()
        assert link.connections == 1
    finally:
        await listener.close()
