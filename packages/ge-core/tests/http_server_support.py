"""Event-driven start and shutdown for local ThreadingHTTPServer test fixtures."""

from __future__ import annotations

import socket
import threading
from http.server import HTTPServer


def start_http_server(server: HTTPServer) -> tuple[threading.Event, threading.Thread]:
    """Run *server* on a `handle_request()` loop with no select poll timeout."""
    server.timeout = None
    stop = threading.Event()

    def serve() -> None:
        """Serve requests until *stop* is set."""
        while not stop.is_set():
            server.handle_request()

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    return stop, thread


def stop_http_server(
    server: HTTPServer, stop: threading.Event, thread: threading.Thread
) -> None:
    """Set *stop* before waking `select()`, then join *thread* and close *server*."""
    stop.set()
    try:
        with socket.create_connection(("127.0.0.1", server.server_port), timeout=1):
            pass
    except OSError:
        pass
    thread.join(timeout=5)
    server.server_close()
