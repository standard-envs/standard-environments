"""Exercise launcher backpressure and teardown without real terminal processes."""

import asyncio
import base64
import json
from collections.abc import Callable
from pathlib import Path
from typing import cast
from unittest.mock import AsyncMock, Mock

import pytest
from websockets.asyncio.client import ClientConnection

from scripts.trace_studio_spike import launcher


def _config(**options) -> launcher.LauncherConfig:
    """Build a synthetic trusted launcher configuration."""
    return launcher.LauncherConfig(
        relay_url="ws://localhost:9092/launcher/synthetic/1",
        token="synthetic-launcher-token",
        dashboard_origin="http://localhost:9093",
        relay_origin="http://localhost:9092",
        **options,
    )


@pytest.mark.parametrize("outcome", ["success", "origin", "unavailable"])
def test_dashboard_adapter_uses_fixed_upstream_and_maps_failures(
    monkeypatch, outcome: str
) -> None:
    """The HTTP adapter rewrites trusted routing and keeps only dashboard headers."""
    response = Mock(status=202)
    response.getheaders.return_value = [
        ("Content-Type", "application/json"),
        ("Cache-Control", "private"),
        ("Set-Cookie", "upstream=synthetic"),
    ]
    response.read.return_value = b'{"ready":true}'
    connection = Mock()
    connection.getresponse.return_value = response
    if outcome == "unavailable":
        connection.request.side_effect = OSError("synthetic unavailable upstream")
    connect = Mock(return_value=connection)
    monkeypatch.setattr(launcher.http.client, "HTTPConnection", connect)
    message = {
        "id": "synthetic-request-id",
        "method": "POST",
        "path": "/api/reviews?state=pending",
        "headers": {
            "Origin": "http://localhost:9091"
            if outcome == "origin"
            else "http://localhost:9092",
            "Host": "localhost:9092",
            "Content-Type": "application/json",
            "X-Review-Token": "synthetic-review-token",
            "Cookie": "synthetic-browser-cookie",
            "Authorization": "synthetic-browser-credential",
        },
        "body": base64.b64encode(b'{"review":"accepted"}').decode("ascii"),
    }

    result = launcher._dashboard_request(_config(), message)

    assert result["type"] == "dashboard_response"
    assert result["id"] == "synthetic-request-id"
    if outcome == "origin":
        assert result == {
            "type": "dashboard_response",
            "id": "synthetic-request-id",
            "status": 400,
            "headers": {},
            "body": "",
        }
        connect.assert_not_called()
        return
    connect.assert_called_once_with("localhost", 9093, timeout=10)
    connection.request.assert_called_once_with(
        "POST",
        "/api/reviews?state=pending",
        body=b'{"review":"accepted"}',
        headers={
            "origin": "http://localhost:9093",
            "host": "localhost:9093",
            "content-type": "application/json",
            "x-review-token": "synthetic-review-token",
        },
    )
    connection.close.assert_called_once_with()
    assert result["status"] == (502 if outcome == "unavailable" else 202)
    assert result["headers"] == (
        {}
        if outcome == "unavailable"
        else {"content-type": "application/json", "cache-control": "private"}
    )
    assert base64.b64decode(result["body"]) == (
        b"" if outcome == "unavailable" else b'{"ready":true}'
    )


async def _terminal(monkeypatch, tmp_path: Path):
    """Start a PTY with mocked descriptors and observable reader registration."""
    readers: dict[int, Callable[[], None]] = {}
    loop = asyncio.get_running_loop()
    monkeypatch.setattr(
        loop, "add_reader", lambda fd, callback: readers.update({fd: callback})
    )
    monkeypatch.setattr(
        loop, "remove_reader", lambda fd: readers.pop(fd, None) is not None
    )
    monkeypatch.setattr(launcher.pty, "fork", Mock(return_value=(123, 456)))
    monkeypatch.setattr(launcher.os, "set_blocking", Mock())
    terminal = launcher.PtySession(("/bin/sh",), home=tmp_path, env={})
    monkeypatch.setattr(terminal, "resize", AsyncMock())
    monkeypatch.setattr(terminal, "_wait_child", AsyncMock())
    await terminal.start()
    assert terminal._waiter is not None
    await terminal._waiter
    return terminal, readers


async def test_start_does_not_read_terminal_without_demand(
    monkeypatch, tmp_path
) -> None:
    """Starting or disconnecting leaves unread bytes in the mocked kernel."""
    terminal, readers = await _terminal(monkeypatch, tmp_path)
    read = Mock(return_value=b"synthetic output")
    monkeypatch.setattr(launcher.os, "read", read)

    for callback in tuple(readers.values()):
        callback()

    read.assert_not_called()
    assert terminal._output.empty()
    assert readers == {}


async def test_read_removes_reader_after_one_chunk_and_on_cancel(
    monkeypatch, tmp_path
) -> None:
    """A pending consumer owns readiness only until delivery or cancellation."""
    terminal, readers = await _terminal(monkeypatch, tmp_path)
    read = Mock(return_value=b"synthetic output")
    monkeypatch.setattr(launcher.os, "read", read)
    consumer = asyncio.create_task(terminal.read())
    try:
        await asyncio.sleep(0)
        readers[456]()
        assert await consumer == "synthetic output"
        assert readers == {}
        read.assert_called_once_with(456, 65536)
    finally:
        consumer.cancel()
        await asyncio.gather(consumer, return_exceptions=True)

    consumer = asyncio.create_task(terminal.read())
    await asyncio.sleep(0)
    assert 456 in readers
    consumer.cancel()
    with pytest.raises(asyncio.CancelledError):
        await consumer
    assert readers == {}


async def test_read_preserves_decoder_until_a_complete_chunk(
    monkeypatch, tmp_path
) -> None:
    """Partial UTF-8 keeps its waiter and EOF flushes the decoder once."""
    terminal, readers = await _terminal(monkeypatch, tmp_path)
    monkeypatch.setattr(
        launcher.os, "read", Mock(side_effect=[b"\xe2", b"\x82\xac", b"\xe2", b""])
    )
    consumer = asyncio.create_task(terminal.read())
    try:
        await asyncio.sleep(0)
        readers[456]()
        assert not consumer.done()
        readers[456]()
        assert await consumer == "€"
        assert readers == {}

        consumer = asyncio.create_task(terminal.read())
        await asyncio.sleep(0)
        readers[456]()
        readers[456]()
        assert await consumer == "�"
        assert await terminal.read() == ""
        assert await terminal.read() == ""
        assert readers == {}
    finally:
        consumer.cancel()
        await asyncio.gather(consumer, return_exceptions=True)


async def test_blocked_send_retains_one_chunk_for_reconnect() -> None:
    """Cancelling an unsent chunk neither drops it nor reads another chunk."""
    sending = asyncio.Event()

    async def send(_message: str) -> None:
        """Hold the synthetic transport until its task is cancelled."""
        sending.set()
        await asyncio.Future()

    terminal = Mock(
        spec=launcher.PtySession, read=AsyncMock(side_effect=["retained output", ""])
    )
    pending: list[str] = []
    task = asyncio.create_task(
        launcher._send_output(Mock(spec=ClientConnection, send=send), terminal, pending)
    )
    await sending.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    terminal.read.assert_awaited_once()
    assert pending == ["retained output"]

    websocket = Mock(spec=ClientConnection, send=AsyncMock())
    await launcher._send_output(websocket, terminal, pending)
    websocket.send.assert_awaited_once_with(
        json.dumps({"type": "pty", "data": "retained output"})
    )
    assert terminal.read.await_count == 2


class _Socket:
    """Model trusted commands and an independently observed transport close."""

    def __init__(self, messages: list[dict]) -> None:
        """Retain finite synthetic commands and an explicit close event."""
        self.messages = iter(messages)
        self.closed = asyncio.Event()
        self.close_code: int | None = None
        self.send = AsyncMock()

    def __aiter__(self):
        """Expose the socket command stream."""
        return self

    async def __anext__(self) -> str:
        """Deliver commands before waiting for transport closure."""
        message = next(self.messages, None)
        if message is not None:
            return json.dumps(message)
        await self.closed.wait()
        raise StopAsyncIteration

    async def wait_closed(self) -> None:
        """Expose a close event independently of command consumption."""
        await self.closed.wait()


async def test_revoke_cancels_blocked_input_and_closes_terminal() -> None:
    """A 4403 close terminates input even when the PTY cannot accept bytes."""
    writing = asyncio.Event()
    cancelled = asyncio.Event()

    async def write(_data: str) -> None:
        """Block a synthetic write until transport teardown cancels it."""
        writing.set()
        try:
            await asyncio.Future()
        finally:
            cancelled.set()

    terminal = Mock(
        spec=launcher.PtySession,
        read=AsyncMock(side_effect=asyncio.Event().wait),
        write=write,
        close=AsyncMock(),
    )
    websocket = _Socket([{"type": "input", "data": "synthetic input"}])
    exchange = asyncio.create_task(
        launcher._exchange(cast(ClientConnection, websocket), terminal, _config(), [])
    )
    await writing.wait()
    websocket.close_code = 4403
    websocket.closed.set()

    assert await asyncio.wait_for(exchange, timeout=0.2) is False
    assert cancelled.is_set()
    terminal.close.assert_awaited_once()


async def test_trusted_refresh_dispatches_only_the_configured_callback() -> None:
    """Refresh ignores command-like payload fields and invokes trusted wiring."""
    refresh = AsyncMock()
    websocket = _Socket([{"type": "refresh", "argv": ["untrusted-value"]}])
    websocket.closed.set()

    await launcher._receive_commands(
        cast(ClientConnection, websocket),
        Mock(spec=launcher.PtySession),
        _config(refresh_terminal=refresh),
    )

    refresh.assert_awaited_once_with()
