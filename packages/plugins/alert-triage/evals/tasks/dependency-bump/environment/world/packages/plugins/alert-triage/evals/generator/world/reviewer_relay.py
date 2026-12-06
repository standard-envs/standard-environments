"""The fixer's reviewer relay: the sidecar holds the host's gateway key and calls the gateway for `main`, whose agent
runs as the user the fixer does, so the agent could read a key file there."""

from __future__ import annotations

import http.client
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

from server import listen

#: What `main` holds in place of the key: the fixer sends it, and the relay puts the key where it arrives.
PLACEHOLDER = "relayed-by-the-world"
#: The headers the gateway reads a key from (`_presented_key`); only these get the key, so a header its call records
#: keep, such as `Session-Id`, never carries it.
AUTH_HEADERS = frozenset(("authorization", "x-api-key"))
#: Headers that belong to one connection, so neither leg passes them on; the relay sets its own `Host`.
HOP_BY_HOP = frozenset(
    ("connection", "host", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailer")
    + ("transfer-encoding", "upgrade")
)


class _Relay(BaseHTTPRequestHandler):
    """One request to the gateway: the placeholder becomes the key in an auth header and the rest goes as it came."""

    def _refuse(self, status: int, error: str) -> None:
        """Answer `status` with the relay's own JSON error body, never anything from the gateway."""
        raw = json.dumps({"error": error}).encode()
        self.send_response_only(status)
        for name, value in (("Content-Type", "application/json"), ("Content-Length", str(len(raw)))):
            self.send_header(name, value)
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(raw)

    def _forward(self) -> None:
        """Send the request to the configured gateway and pass its answer back as it arrives, streamed or not."""
        if not self.path.startswith("/"):  # a request line that names a host is never followed to that host
            return self._refuse(400, "a request names a path on the gateway, never a host")
        gateway, key = self.server.gateway, self.server.key  # type: ignore[attr-defined]
        # Review (PR 3614, drop the review prefix on these notes) shown invalid: Git rule 8 keeps an invalid finding's
        # note at its code, marked this way in 155 files of this plugin.
        # Review (headless, 2026-12-05), not changed: a chunked request body is not decoded. The fixer's client sends
        # Content-Length, which the real-`reviewer_model` tests in test_eval_reviewer_relay.py read its body by.
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        connect = http.client.HTTPSConnection if gateway.scheme == "https" else http.client.HTTPConnection
        # Review (headless, 2026-12-05), not changed: no upstream timeout (Code rule 12: no cap without an
        # incident), and a stream that breaks frees this connection with the handler's frame, closing its socket.
        connection = connect(gateway.hostname, gateway.port)
        try:
            url = gateway.path.rstrip("/") + self.path
            connection.putrequest(self.command, url, skip_host=True, skip_accept_encoding=True)
            connection.putheader("Host", gateway.netloc)
            for name, value in self.headers.items():
                if name.lower() not in HOP_BY_HOP:
                    connection.putheader(
                        name, value.replace(PLACEHOLDER, key) if name.lower() in AUTH_HEADERS else value
                    )
            connection.endheaders(body)
            response = connection.getresponse()
        except (OSError, http.client.HTTPException) as error:
            # Only the exception's type is sent back; its text may quote a request.
            return self._refuse(502, type(error).__name__)
        self.send_response_only(response.status, response.reason)
        for name, value in response.getheaders():
            if name.lower() not in HOP_BY_HOP:
                self.send_header(name, value)
        self.send_header("Connection", "close")
        self.end_headers()
        while chunk := response.read1(65536):
            self.wfile.write(chunk)
            self.wfile.flush()
        connection.close()

    do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = do_HEAD = do_OPTIONS = _forward

    def log_message(self, *args: object) -> None:
        """Say nothing on stderr."""


def serve(gateway: str, key: str, address: tuple[str, int]) -> ThreadingHTTPServer:
    """Start the relay on `address`: it calls `gateway` and no other host, putting the stripped `key` in."""
    # Review (headless, 2026-12-05), not changed: a gateway address with no scheme or host is not refused
    # (Code rule 14). Compose passes the operator's address as given, as STA-421 passed it to the fixer's client.
    return listen(_Relay, address, gateway=urlsplit(gateway), key=key.strip())
