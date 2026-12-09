"""Tests for event-driven local HTTP test server startup and shutdown."""

from __future__ import annotations

import socket
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from http_server_support import start_http_server, stop_http_server


class _QuietHandler(BaseHTTPRequestHandler):
    """Minimal 200 handler for testing idle and active server shutdown."""

    def do_GET(self) -> None:
        """Answer GET with an empty 200 response."""
        self.send_response(200)
        self.end_headers()

    def log_message(self, format: str, *args: object) -> None:
        """Silence stderr request logs during tests."""


def test_stop_http_server_sets_event_before_wake_and_exits_without_polling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An idle server blocks with no poll timeout and exits on the wake connection
    because `stop` is already set before the wake socket connects."""
    server = ThreadingHTTPServer(("127.0.0.1", 0), _QuietHandler)
    server.timeout = 3600
    stop, thread = start_http_server(server)
    assert server.timeout is None

    # Serve one request first so the server thread is in its idle handle_request().
    with urllib.request.urlopen(
        f"http://127.0.0.1:{server.server_port}/", timeout=2
    ) as response:
        assert response.status == 200

    saw_stop_before_wake: list[bool] = []
    real_connect = socket.create_connection

    def checked_connect(
        address: tuple[str, int], timeout: float | None = None
    ) -> socket.socket:
        """Record whether *stop* is set before opening the wake connection."""
        saw_stop_before_wake.append(stop.is_set())
        return real_connect(address, timeout=timeout)

    monkeypatch.setattr(socket, "create_connection", checked_connect)

    stop_http_server(server, stop, thread)
    thread.join(5)

    assert saw_stop_before_wake == [True]
    assert not thread.is_alive()
