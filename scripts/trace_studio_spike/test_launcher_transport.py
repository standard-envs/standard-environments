"""Exercise launcher backpressure and teardown without real terminal processes."""

import asyncio
import base64
import json
import signal
from collections.abc import Callable
from pathlib import Path
from typing import cast
from unittest.mock import AsyncMock, Mock, call

import pytest
from websockets.asyncio.client import ClientConnection

from scripts.trace_studio_spike import launcher


def _config(**options) -> launcher.LauncherConfig:
    """Build a synthetic trusted launcher configuration."""
    values = {
        "relay_url": "ws://127.0.0.1:9092/launcher/synthetic/1",
        "token": "synthetic-launcher-token",
        "dashboard_origin": "http://localhost:9093",
        "relay_origin": "http://relay.synthetic-run.localhost:9092",
        **options,
    }
    return launcher.LauncherConfig(**values)


@pytest.mark.parametrize(
    "relay_url",
    [
        "ws://localhost:9092/launcher/synthetic/1",
        "ws://relay.synthetic-run.localhost:9092/launcher/synthetic/1",
        "ws://outside.invalid:9092/launcher/synthetic/1",
        "ws://127.0.0.2:9092/launcher/synthetic/1",
        "ws://127.0.0.1:9094/launcher/synthetic/1",
        "ws://user@127.0.0.1:9092/launcher/synthetic/1",
    ],
)
def test_launcher_transport_requires_the_fixed_numeric_destination(
    monkeypatch, relay_url: str
) -> None:
    """Browser names and mismatched ports never enter the trusted transport."""
    connect = Mock()
    monkeypatch.setattr(launcher, "connect", connect)
    with pytest.raises(ValueError):
        _config(relay_url=relay_url)
    connect.assert_not_called()


@pytest.mark.parametrize(
    "relay_origin",
    [
        "http://localhost:9092",
        "http://127.0.0.1:9092",
        "http://app.synthetic-run.localhost:9092",
        "http://relay.synthetic-run.localhost:9092/",
        "http://relay.synthetic-run.localhost.invalid:9092",
    ],
)
def test_launcher_requires_the_exact_browser_relay_origin(relay_origin: str) -> None:
    """Dashboard Origin validation cannot inherit the numeric transport origin."""
    with pytest.raises(ValueError):
        _config(relay_origin=relay_origin)


@pytest.mark.parametrize("port_suffix", ["", ":80"])
def test_launcher_default_browser_port_matches_numeric_transport(
    port_suffix: str,
) -> None:
    """Infer HTTP port 80 while keeping the trusted numeric destination exact."""
    relay_origin = "http://relay.synthetic-run.localhost"
    config = _config(
        relay_origin=relay_origin + port_suffix,
        relay_url="ws://127.0.0.1:80/launcher/synthetic/1",
    )
    assert config.relay_origin == relay_origin
    assert config.relay_url == "ws://127.0.0.1:80/launcher/synthetic/1"
    with pytest.raises(ValueError, match="ports must match"):
        _config(relay_origin=relay_origin + port_suffix)


@pytest.mark.parametrize(
    "outcome", ["success", "origin", "numeric-origin", "other-run", "unavailable"]
)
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
            "Origin": {
                "origin": "http://app.synthetic-run.localhost:9091",
                "numeric-origin": "http://127.0.0.1:9092",
                "other-run": "http://relay.other-run.localhost:9092",
            }.get(outcome, "http://relay.synthetic-run.localhost:9092"),
            "Host": "relay.synthetic-run.localhost:9092",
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
    if outcome in {"origin", "numeric-origin", "other-run"}:
        assert result == {
            "type": "dashboard_response",
            "id": "synthetic-request-id",
            "status": 400,
            "headers": {},
            "body": "",
        }
        connect.assert_not_called()
        return
    connect.assert_called_once_with("127.0.0.1", 9093, timeout=10)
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
    if outcome == "unavailable":
        assert result["error"] == "write_outcome_unknown"
    assert result["headers"] == (
        {}
        if outcome == "unavailable"
        else {"content-type": "application/json", "cache-control": "private"}
    )
    assert base64.b64decode(result["body"]) == (
        b"" if outcome == "unavailable" else b'{"ready":true}'
    )


@pytest.mark.parametrize(
    "path", ["relative", "/a/../path", "/a%5Cb", "/a%255Cb", "/a%00b"]
)
def test_invalid_dashboard_targets_do_not_open_the_upstream(monkeypatch, path) -> None:
    """Refuse ambiguous targets before constructing the loopback connection."""
    connect = Mock()
    monkeypatch.setattr(launcher.http.client, "HTTPConnection", connect)

    result = launcher._dashboard_request(
        _config(),
        {"id": "synthetic", "method": "GET", "path": path, "headers": {}},
    )

    assert result["status"] == 400
    connect.assert_not_called()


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


@pytest.mark.parametrize("failure", ["descriptor", "resize"])
async def test_partial_pty_start_is_closed_and_reaped(
    monkeypatch, tmp_path: Path, failure: str
) -> None:
    """A fallible post-fork setup step leaves the owned PTY fully reaped."""
    terminal = launcher.PtySession(("/bin/sh",), home=tmp_path, env={})
    setup_error = OSError("synthetic PTY setup failure")
    wait_child = AsyncMock()
    connect = Mock()
    close = Mock()
    kill_group = Mock()
    monkeypatch.setattr(launcher.pty, "fork", Mock(return_value=(123, 456)))
    monkeypatch.setattr(launcher.os, "tcgetpgrp", Mock(return_value=123))
    monkeypatch.setattr(launcher.os, "close", close)
    monkeypatch.setattr(launcher.os, "killpg", kill_group)
    monkeypatch.setattr(launcher, "connect", connect)
    monkeypatch.setattr(terminal, "_wait_child", wait_child)
    monkeypatch.setattr(asyncio.get_running_loop(), "remove_reader", Mock())
    if failure == "descriptor":
        monkeypatch.setattr(launcher.os, "set_blocking", Mock(side_effect=setup_error))
        monkeypatch.setattr(terminal, "resize", AsyncMock())
    else:
        monkeypatch.setattr(launcher.os, "set_blocking", Mock())
        monkeypatch.setattr(
            terminal, "resize", AsyncMock(side_effect=[None, setup_error])
        )

    with pytest.raises(OSError, match="synthetic PTY setup failure"):
        await launcher.run_launcher(_config(), terminal)

    close.assert_called_once_with(456)
    wait_child.assert_awaited_once()
    kill_group.assert_any_call(123, signal.SIGTERM)
    assert terminal.master_fd is None
    connect.assert_not_called()


async def test_close_falls_back_to_owned_pid_when_group_signals_are_denied(
    monkeypatch, tmp_path: Path
) -> None:
    """Signal only the owned child when the sandbox refuses process-group signals."""
    terminal = launcher.PtySession(("/bin/sh",), home=tmp_path, env={})
    terminal.pid = 123
    group_signal = Mock(side_effect=PermissionError("group signal refused"))
    child_signal = Mock()
    monkeypatch.setattr(launcher.os, "killpg", group_signal)
    monkeypatch.setattr(launcher.os, "kill", child_signal)

    await terminal.close()

    expected = [call(123, signal.SIGTERM), call(123, signal.SIGKILL)]
    assert group_signal.call_args_list == expected
    assert child_signal.call_args_list == expected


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
    try:
        await asyncio.wait_for(sending.wait(), timeout=0.2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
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
        self.second_frame = asyncio.Event()
        self.frames_read = 0
        self.close_code: int | None = None
        self.send = AsyncMock()

    def __aiter__(self):
        """Expose the socket command stream."""
        return self

    async def __anext__(self) -> str:
        """Deliver commands before waiting for transport closure."""
        message = next(self.messages, None)
        if message is not None:
            self.frames_read += 1
            if self.frames_read == 2:
                self.second_frame.set()
            return json.dumps(message)
        await self.closed.wait()
        raise StopAsyncIteration

    async def wait_closed(self) -> None:
        """Expose a close event independently of command consumption."""
        await self.closed.wait()


@pytest.mark.parametrize("blocked_input", [False, True], ids=["idle", "blocked-input"])
async def test_revoke_finishes_terminal_teardown_after_io_joins(
    monkeypatch, tmp_path, blocked_input: bool
) -> None:
    """Revocation joins I/O before the sole close owner waits for its child."""
    writing = asyncio.Event()
    cancelled = asyncio.Event()
    closing = asyncio.Event()
    child_exit = asyncio.Event()

    async def wait_child() -> None:
        """Keep the synthetic child alive until its test explicitly releases it."""
        await child_exit.wait()

    async def write(_data: str) -> None:
        """Block a synthetic write until transport teardown cancels it."""
        writing.set()
        try:
            await asyncio.Future()
        finally:
            cancelled.set()

    terminal = launcher.PtySession(("/bin/sh",), home=tmp_path, env={})
    terminal.pid = 123
    terminal._waiter = asyncio.create_task(wait_child())
    monkeypatch.setattr(terminal, "start", AsyncMock())
    monkeypatch.setattr(terminal, "read", AsyncMock(side_effect=asyncio.Event().wait))
    monkeypatch.setattr(terminal, "write", write)
    killpg = Mock()
    monkeypatch.setattr(launcher.os, "killpg", killpg)
    close_terminal = terminal.close

    async def close() -> None:
        """Expose entry to real teardown while its synthetic child remains alive."""
        closing.set()
        await close_terminal()

    close_spy = AsyncMock(side_effect=close)
    monkeypatch.setattr(terminal, "close", close_spy)
    websocket = _Socket(
        [{"type": "input", "data": value} for value in ("first", "second")]
        if blocked_input
        else []
    )
    if not blocked_input:
        monkeypatch.setattr(websocket, "wait_closed", closing.wait)
    connection = Mock(
        __aenter__=AsyncMock(return_value=websocket),
        __aexit__=AsyncMock(return_value=None),
    )
    monkeypatch.setattr(launcher, "connect", Mock(return_value=connection))
    running = asyncio.create_task(launcher.run_launcher(_config(), terminal))
    try:
        if blocked_input:
            await asyncio.wait_for(writing.wait(), timeout=0.2)
            await asyncio.wait_for(websocket.second_frame.wait(), timeout=0.2)
        websocket.close_code = 4403
        websocket.closed.set()
        await asyncio.wait_for(closing.wait(), timeout=0.2)

        with pytest.raises(TimeoutError):
            await asyncio.wait_for(asyncio.shield(running), timeout=0.02)
        if blocked_input:
            assert cancelled.is_set()
        assert not terminal._waiter.done()
        child_exit.set()
        await asyncio.wait_for(running, timeout=0.2)
        close_spy.assert_awaited_once_with()
        assert terminal._waiter.done()
        killpg.assert_any_call(123, signal.SIGTERM)
        killpg.assert_any_call(123, signal.SIGKILL)
    finally:
        child_exit.set()
        running.cancel()
        await asyncio.gather(running, terminal._waiter, return_exceptions=True)


async def test_blocked_input_does_not_hold_dashboard_resize_or_refresh(
    monkeypatch,
) -> None:
    """Control messages complete while one synthetic PTY write awaits readiness."""
    writing = asyncio.Event()
    responding = asyncio.Event()
    refreshing = asyncio.Event()

    async def write(_data: str) -> None:
        """Hold the first input until command teardown cancels its writer."""
        writing.set()
        await asyncio.Future()

    async def send(_data: str) -> None:
        """Expose completion of the synthetic dashboard exchange."""
        responding.set()

    websocket = _Socket(
        [
            {"type": "input", "data": "synthetic input"},
            {"type": "resize", "cols": 120, "rows": 40},
            {"type": "dashboard_request", "id": "synthetic-request-id"},
            {"type": "refresh"},
        ]
    )
    websocket.send = AsyncMock(side_effect=send)
    terminal = Mock(spec=launcher.PtySession, write=write, resize=AsyncMock())
    refresh = AsyncMock(side_effect=refreshing.set)
    monkeypatch.setattr(launcher.asyncio, "to_thread", AsyncMock(return_value={}))
    commands = asyncio.create_task(
        launcher._receive_commands(
            cast(ClientConnection, websocket),
            terminal,
            _config(refresh_terminal=refresh),
        )
    )
    try:
        await asyncio.wait_for(writing.wait(), timeout=0.2)
        await asyncio.wait_for(responding.wait(), timeout=0.2)
        await asyncio.wait_for(refreshing.wait(), timeout=0.2)
        terminal.resize.assert_awaited_once_with(120, 40)
        refresh.assert_awaited_once_with()
    finally:
        commands.cancel()
        await asyncio.gather(commands, return_exceptions=True)


async def test_next_input_waits_for_the_previous_write() -> None:
    """A second input preserves order and applies backpressure without a queue."""
    writing = asyncio.Event()
    release = asyncio.Event()
    second = asyncio.Event()
    resized = asyncio.Event()
    received: list[str] = []

    async def write(data: str) -> None:
        """Record ordered input and hold each synthetic write at an event."""
        received.append(data)
        if data == "first":
            writing.set()
            await release.wait()
        else:
            second.set()
            await asyncio.Future()

    terminal = Mock(
        spec=launcher.PtySession,
        write=write,
        resize=AsyncMock(side_effect=lambda *_dimensions: resized.set()),
    )
    websocket = _Socket(
        [
            {"type": "input", "data": "first"},
            {"type": "input", "data": "second"},
            {"type": "resize", "cols": 120, "rows": 40},
        ]
    )
    commands = asyncio.create_task(
        launcher._receive_commands(
            cast(ClientConnection, websocket), terminal, _config()
        )
    )
    try:
        await asyncio.wait_for(writing.wait(), timeout=0.2)
        assert received == ["first"]
        terminal.resize.assert_not_awaited()
        release.set()
        await asyncio.wait_for(second.wait(), timeout=0.2)
        await asyncio.wait_for(resized.wait(), timeout=0.2)
        assert received == ["first", "second"]
    finally:
        commands.cancel()
        await asyncio.gather(commands, return_exceptions=True)


async def test_next_input_observes_a_failed_write() -> None:
    """A failed writer stops ordered input before starting the next write."""
    terminal = Mock(
        spec=launcher.PtySession,
        write=AsyncMock(side_effect=OSError("synthetic failed write")),
    )
    websocket = _Socket(
        [{"type": "input", "data": "first"}, {"type": "input", "data": "second"}]
    )

    with pytest.raises(OSError, match="synthetic failed write"):
        async with asyncio.timeout(0.2):
            await launcher._receive_commands(
                cast(ClientConnection, websocket), terminal, _config()
            )

    terminal.write.assert_awaited_once_with("first")


async def test_failed_terminal_write_surfaces_while_the_transport_is_idle() -> None:
    """Stop dispatch promptly after a write fails with no next input frame."""
    terminal = Mock(
        spec=launcher.PtySession,
        write=AsyncMock(side_effect=OSError("synthetic failed write")),
    )
    websocket = _Socket([{"type": "input", "data": "first"}])

    with pytest.raises(OSError, match="synthetic failed write"):
        async with asyncio.timeout(0.2):
            await launcher._receive_commands(
                cast(ClientConnection, websocket), terminal, _config()
            )

    terminal.write.assert_awaited_once_with("first")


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
