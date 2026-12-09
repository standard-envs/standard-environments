"""Event-driven shutdown for local ThreadingHTTPServer test fixtures."""

from __future__ import annotations

import socket
import threading
from http.server import HTTPServer


def stop_http_server(server: HTTPServer) -> None:
    """Wake the server's select() on shutdown instead of waiting for poll_interval."""
    closer = threading.Thread(target=server.shutdown, daemon=True)
    closer.start()
    try:
        with socket.create_connection(("127.0.0.1", server.server_port), timeout=1):
            pass
    except OSError:
        pass
    closer.join()
    server.server_close()
