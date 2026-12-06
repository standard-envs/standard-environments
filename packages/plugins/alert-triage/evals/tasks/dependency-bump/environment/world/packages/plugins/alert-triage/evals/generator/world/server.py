"""The fakes behind one server: each request goes to the fake that answers for its host."""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import socket
import ssl
import threading
from collections.abc import Iterable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Protocol
from urllib.parse import urlsplit

from exchange import Answer, Call, Log


class Fake(Protocol):
    """What the server needs of a fake: the hosts it answers for and its answer to one request."""

    HOSTS: tuple[str, ...]

    def answer(self, call: Call) -> Answer:
        """Answer one request and log it."""
        ...


class Router:
    """Every fake of one world by the hosts it answers for; a host none of them names is a logged 404."""

    def __init__(self, log: Log, fakes: Iterable[Fake]) -> None:
        """Index the fakes by host; two fakes naming one host is the world's mistake."""
        self._log = log
        self._fakes: dict[str, Fake] = {}
        for fake in fakes:
            for host in fake.HOSTS:
                if host in self._fakes:
                    raise ValueError(f"two fakes answer for {host}")
                self._fakes[host] = fake

    @property
    def hosts(self) -> tuple[str, ...]:
        """Every host the world answers for, the names its certificate must carry."""
        return tuple(sorted(self._fakes))

    def answer(self, call: Call) -> Answer:
        """Hand the request to its host's fake, which logs it; log it here when no fake has that host."""
        # Review (headless, 2026-11-15), not changed: no lock here. Each fake guards its own state, and one
        # lock over all of them would stall a git push whose hook asks the REST fake on another thread.
        fake = self._fakes.get(call.host)
        if fake is not None:
            return fake.answer(call)
        self._log.add("world", {"method": "unknown_host", "host": call.host, "path": call.path, "status": 404})
        return Answer(404, {"error": f"nothing answers for {call.host}"})

    def failed(self, verb: str, host: str, path: str, error: Exception) -> Answer:
        """Log a request no fake could answer, by the error's type and never its text, and answer 500."""
        entry = {"method": "broken", "verb": verb, "host": host, "path": path, "error": type(error).__name__}
        self._log.add("world", {**entry, "status": 500})
        return Answer(500, {"error": "the world could not answer this request"})


def _count(text: bytes, base: int) -> int:
    """A length (base 10) or a chunk size (base 16) written in digits alone; a sign or a prefix is refused."""
    if not re.fullmatch(rb"[0-9A-Fa-f]+" if base == 16 else rb"[0-9]+", text.strip()):
        raise ValueError("a size that is not digits")
    return int(text, base)


class _Handler(BaseHTTPRequestHandler):
    """One connection: read each request whole, ask the router, write its answer."""

    protocol_version = "HTTP/1.1"

    def _body(self) -> bytes:
        """The request body: its chunks when it says chunked, as git sends a large push, else by its length."""
        if "chunked" not in self.headers.get("Transfer-Encoding", "").lower():
            length = _count((self.headers.get("Content-Length") or "0").encode(), 10)
            whole = self.rfile.read(length)
            if len(whole) != length:
                raise ValueError("a body shorter than its length")
            return whole
        chunks: list[bytes] = []
        while size := _count(self.rfile.readline().split(b";")[0], 16):
            chunks.append(self.rfile.read(size))
            if len(chunks[-1]) != size or self.rfile.readline() not in (b"\r\n", b"\n"):
                raise ValueError("a chunk that is not as long as its size")
        while (trailer := self.rfile.readline()) not in (b"\r\n", b"\n"):  # trailers, which no fake reads
            if not trailer:
                raise ValueError("a body that ends inside its trailers")
        return b"".join(chunks)

    def _serve(self) -> None:
        """Answer one request: a JSON body is encoded; bytes and an open file go out as they are, with their headers."""
        path, _, query = self.path.partition("?")
        headers = {name.lower(): value for name, value in self.headers.items()}
        router: Router = self.server.router  # type: ignore[attr-defined]
        host, broken = "", False
        try:
            host = urlsplit("//" + headers.get("host", "")).hostname or ""
            answer = router.answer(Call(self.command, host, path, headers, self._body(), query))
        except Exception as error:  # a fake or a body that breaks is a logged 500, not a dropped connection
            # Review (headless, 2026-11-15), not changed: a log that cannot be written still drops the
            # connection. Nothing a verifier reads is true after that, so the trial should fail loudly.
            answer, broken = router.failed(self.command, host, path, error), True
        # Review (headless, 2026-12-06), not changed: a body with no file descriptor (`BytesIO`) drops the connection,
        # as a body `json.dumps` cannot encode already did; `bytes` carries data held in memory.
        file = answer.body if hasattr(answer.body, "read") else None
        if file is not None:
            raw, length = b"", os.fstat(file.fileno()).st_size - file.tell()
        else:
            raw = answer.body if isinstance(answer.body, bytes) else json.dumps(answer.body).encode()
            length = len(raw)
        self.send_response(answer.status)
        sent = {name.lower() for name in answer.headers}
        for name, value in answer.headers.items():
            self.send_header(name, value)
        if "content-type" not in sent and file is None and not isinstance(answer.body, bytes):
            self.send_header("Content-Type", "application/json; charset=UTF-8")
        # Review (bot, 2026-11-15), not changed: `send_header` sets `close_connection` itself for this
        # header (`http.server`), so the handler closes; the wire tests read to the stream's end and return.
        if broken:
            self.send_header("Connection", "close")  # what is left of the request cannot be trusted
        self.send_header("Content-Length", str(length))
        try:
            self.end_headers()
            # Review (headless, 2026-11-15), not changed: 204 and 304 would get a body. No fake answers
            # either, and one that does brings its rule here then.
            if self.command == "HEAD":
                pass
            elif file is not None:
                shutil.copyfileobj(file, self.wfile, 1 << 20)
            else:
                self.wfile.write(raw)
        finally:
            if file is not None:
                file.close()

    do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = do_HEAD = do_OPTIONS = _serve

    def log_message(self, *args: Any) -> None:
        """Say nothing on stderr; the request log is the record."""


class _Server(ThreadingHTTPServer):
    """The listening socket; each connection's TLS greeting happens on that connection's own thread."""

    daemon_threads = True
    router: Router
    tls: ssl.SSLContext | None = None
    #: Seconds a caller has to finish the TLS greeting before it is hung up on.
    greeting = 10.0
    _stopping = False
    _thread: threading.Thread

    def run(self) -> None:
        """Take each connection as it arrives, asleep until one does; `serve_forever` would wake on a timer."""
        while not self._stopping:
            self.handle_request()

    def shutdown(self) -> None:
        """Stop taking connections: mark the stop, then wake the loop with one connection of our own."""
        self._stopping = True
        with contextlib.suppress(OSError):  # a listening socket already gone has no loop to wake
            socket.create_connection((str(self.server_address[0]), self.server_port), timeout=5).close()
        self._thread.join()

    def finish_request(self, request: Any, client_address: Any) -> None:
        """Greet the caller over TLS when the world has a certificate, then serve its requests."""
        if self.tls is None:
            return super().finish_request(request, client_address)
        request.settimeout(self.greeting)
        try:
            secure = self.tls.wrap_socket(request, server_side=True)
        except (ssl.SSLError, OSError):
            return  # a caller that does not trust the certificate, or says nothing, asked nothing
        secure.settimeout(None)
        try:
            super().finish_request(secure, client_address)
        finally:
            secure.close()  # the server closes only the socket it accepted, which the wrapping emptied


def serve(router: Router, address: tuple[str, int], tls: ssl.SSLContext | None = None) -> ThreadingHTTPServer:
    """Start the world's server on `address` in a thread of its own; with `tls` it speaks HTTPS."""
    server = _Server(address, _Handler)
    server.router, server.tls = router, tls
    server._thread = threading.Thread(target=server.run, daemon=True)
    server._thread.start()
    return server
