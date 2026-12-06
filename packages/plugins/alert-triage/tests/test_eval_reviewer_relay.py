"""The sidecar's reviewer relay: the fixer's reviewer reaches the gateway with a key `main` never holds."""

from __future__ import annotations

import http.client
import json
import socket
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler
from types import SimpleNamespace
from typing import Any

import pytest
from alert_triage.execute import fixer
from at_support import certificate, world_module

relay_module = world_module("reviewer_relay")
listen = world_module("server").listen

KEY = "sentinel-key"
MESSAGE = {
    "id": "msg_1",
    "type": "message",
    "role": "assistant",
    "model": "claude-sonnet-5-5",
    "content": [{"type": "text", "text": "[]"}],
    "stop_reason": "end_turn",
    "stop_sequence": None,
    "usage": {"input_tokens": 1, "output_tokens": 1},
}


def _event(name: str, data: dict[str, Any]) -> bytes:
    """One server-sent event, as the Messages API streams it."""
    return f"event: {name}\ndata: {json.dumps(data)}\n\n".encode()


STREAM = [
    _event("message_start", {"type": "message_start", "message": {**MESSAGE, "content": [], "stop_reason": None}}),
    _event(
        "content_block_start",
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
    ),
    *(
        _event(
            "content_block_delta",
            {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": text}},
        )
        for text in ("a", "b")
    ),
    _event("content_block_stop", {"type": "content_block_stop", "index": 0}),
    _event(
        "message_delta",
        {
            "type": "message_delta",
            "delta": {"stop_reason": "end_turn", "stop_sequence": None},
            "usage": {"output_tokens": 2},
        },
    ),
    _event("message_stop", {"type": "message_stop"}),
]


class _Gateway(BaseHTTPRequestHandler):
    """A gateway that records each request it gets and plays the script its server holds."""

    def _answer(self) -> None:
        """Record the request, then send the scripted status, headers and body chunks."""
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        headers = [(name.lower(), value) for name, value in self.headers.items()]
        self.server.seen.append(SimpleNamespace(method=self.command, path=self.path, headers=headers, body=body))  # type: ignore[attr-defined]
        script = self.server.script  # type: ignore[attr-defined]
        self.send_response(script["status"])
        for name, value in script["headers"].items():
            self.send_header(name, value)
        self.end_headers()
        for chunk in script["chunks"]:
            self.wfile.write(chunk)
            self.wfile.flush()

    do_GET = do_POST = _answer

    def log_message(self, *args: Any) -> None:
        """Say nothing on stderr."""


def _plain(body: bytes, status: int = 200, headers: dict[str, str] | None = None) -> dict[str, Any]:
    """A script that answers with `body` whole, its length stated."""
    return {"status": status, "headers": {"content-length": str(len(body)), **(headers or {})}, "chunks": [body]}


@pytest.fixture(autouse=True)
def _loopback(monkeypatch: pytest.MonkeyPatch) -> None:
    """Clear the shell's proxy variables, since the relay and the gateway are on loopback."""
    for name in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")


@pytest.fixture
def gateway() -> Iterator[SimpleNamespace]:
    """A fake gateway on a free loopback port: its address, what it saw, and the script it plays."""
    seen: list[SimpleNamespace] = []
    script = _plain(json.dumps(MESSAGE).encode(), headers={"content-type": "application/json"})
    server = listen(_Gateway, ("127.0.0.1", 0), seen=seen, script=script)
    yield SimpleNamespace(
        url=f"http://127.0.0.1:{server.server_port}", netloc=f"127.0.0.1:{server.server_port}", seen=seen, script=script
    )
    server.shutdown()
    server.server_close()


@pytest.fixture
def secure_gateway(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> Iterator[SimpleNamespace]:
    """A fake gateway speaking HTTPS as `localhost`, with a certificate from an authority only this test trusts."""
    authority, tls = certificate(tmp_path, ["localhost"])
    monkeypatch.setenv("SSL_CERT_FILE", str(authority))
    seen: list[SimpleNamespace] = []
    script = _plain(json.dumps(MESSAGE).encode(), headers={"content-type": "application/json"})
    server = listen(_Gateway, ("127.0.0.1", 0), tls, seen=seen, script=script)
    yield SimpleNamespace(url=f"https://localhost:{server.server_port}", seen=seen)
    server.shutdown()
    server.server_close()


@pytest.fixture
def relay(gateway: SimpleNamespace) -> Iterator[Callable[..., int]]:
    """A function that starts a relay calling the gateway (or a given base address) with `KEY` and returns its port."""
    started = []

    def start(base: str | None = None, key: str = KEY) -> int:
        """One relay on a free loopback port; it is stopped when the test ends."""
        started.append(relay_module.serve(base or gateway.url, key, ("127.0.0.1", 0)))
        return int(started[-1].server_port)

    yield start
    for server in started:
        server.shutdown()
        server.server_close()


def _reviewer(tmp_path: Any, port: int) -> Any:
    """The fixer's own reviewer model, built from the env `main` gets: the relay's address and the placeholder file."""
    key_file = tmp_path / ".ge-subagent-reviewer-key"
    key_file.write_text(relay_module.PLACEHOLDER)
    env = {
        f"{fixer.REVIEWER_ENV}MODEL": "claude-sonnet-5-5",
        f"{fixer.REVIEWER_ENV}PROVIDER": "anthropic",
        f"{fixer.REVIEWER_ENV}BASE_URL": f"http://127.0.0.1:{port}",
        f"{fixer.REVIEWER_ENV}API_KEY_FILE": str(key_file),
    }
    built = fixer.reviewer_model(env)
    assert built is not None
    return built[1]


def _sent(seen: SimpleNamespace) -> dict[str, str]:
    """The headers one recorded request carried, by lower-cased name."""
    return dict(seen.headers)


def test_the_fixers_reviewer_reaches_the_gateway_with_the_real_key_for_a_plain_reply(tmp_path, gateway, relay):
    """The real `fixer.reviewer_model`, holding only the placeholder, gets the gateway's reply, and the gateway
    sees the host's key where the placeholder was sent."""
    answer = _reviewer(tmp_path, relay()).invoke("review the diff")
    (seen,) = gateway.seen
    assert answer.text == "[]"
    assert (seen.method, seen.path) == ("POST", "/v1/messages") and b"review the diff" in seen.body
    assert _sent(seen)["x-api-key"] == KEY
    assert relay_module.PLACEHOLDER not in str(seen.headers)


def test_the_fixers_reviewer_gets_a_streamed_reply_through_the_relay(tmp_path, gateway, relay):
    """A reply the gateway streams as server-sent events reaches the reviewer whole, with the real key sent."""
    gateway.script.update(_plain(b"") | {"headers": {"content-type": "text/event-stream"}, "chunks": STREAM})
    reply = list(_reviewer(tmp_path, relay()).stream("review the diff"))
    (seen,) = gateway.seen
    assert "".join(chunk.text for chunk in reply) == "ab"
    assert json.loads(seen.body)["stream"] is True and _sent(seen)["x-api-key"] == KEY


def test_an_https_gateway_is_called_over_tls_with_its_certificate_checked_and_the_real_key_sent(
    tmp_path, secure_gateway, relay
):
    """The fixer's reviewer reaches a gateway whose address is `https://` through the relay, which checks the
    certificate against the trusted authority and sends the host's key over the TLS connection."""
    answer = _reviewer(tmp_path, relay(secure_gateway.url)).invoke("review the diff")
    (seen,) = secure_gateway.seen
    assert answer.text == "[]" and _sent(seen)["x-api-key"] == KEY


def test_a_gateway_whose_certificate_does_not_match_its_address_gets_no_request_and_no_key(secure_gateway, relay):
    """The certificate is for `localhost`, so a gateway reached as `127.0.0.1` fails verification: the caller gets a
    502 naming the error and the gateway sees no request, so the key goes to no one."""
    port = relay(secure_gateway.url.replace("localhost", "127.0.0.1"))
    response = _call(port, headers={"X-Api-Key": relay_module.PLACEHOLDER})
    assert (response.status, json.loads(response.body)) == (502, {"error": "SSLCertVerificationError"})
    assert secure_gateway.seen == []


def _call(port: int, *, path: str = "/v1/messages", headers: dict[str, str] | None = None, body: bytes = b"") -> Any:
    """POST `body` to the relay on `port` as a client would, and return the response with its body read."""
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    connection.request("POST", path, body, headers or {})
    response = connection.getresponse()
    response.body = response.read()  # type: ignore[attr-defined]
    connection.close()
    return response


def test_whichever_auth_header_carries_the_placeholder_gets_the_real_key_and_nothing_else_changes(gateway, relay):
    """The placeholder is replaced where it sits (a bearer token or an API key header); every other header and the
    body reach the gateway as sent, and the gateway's own host is the one named to it."""
    headers = {
        "Authorization": f"Bearer {relay_module.PLACEHOLDER}",
        "X-Api-Key": relay_module.PLACEHOLDER,
        "Anthropic-Version": "2023-06-01",
        "X-Other": "kept as sent",
    }
    _call(relay(), headers=headers, body=b'{"a": 1}')
    (seen,) = gateway.seen
    sent = _sent(seen)
    assert (sent["authorization"], sent["x-api-key"]) == (f"Bearer {KEY}", KEY)
    assert (sent["anthropic-version"], sent["x-other"], seen.body) == ("2023-06-01", "kept as sent", b'{"a": 1}')
    assert sent["host"] == gateway.netloc


def test_a_header_that_is_not_an_auth_header_keeps_the_placeholder_and_never_gets_the_key(gateway, relay):
    """`Session-Id` is kept in the gateway's call records, so the placeholder in it (or any non-auth header) is
    sent on as it came while the auth header beside it still gets the key."""
    headers = {
        "X-Api-Key": relay_module.PLACEHOLDER,
        "Session-Id": relay_module.PLACEHOLDER,
        "X-Other": f"a {relay_module.PLACEHOLDER}",
    }
    _call(relay(), headers=headers)
    (seen,) = gateway.seen
    sent = _sent(seen)
    assert sent["x-api-key"] == KEY
    assert (sent["session-id"], sent["x-other"]) == (relay_module.PLACEHOLDER, f"a {relay_module.PLACEHOLDER}")
    assert [name for name, value in seen.headers if KEY in value] == ["x-api-key"]


def test_headers_a_hop_names_in_connection_are_not_passed_on_by_the_relay(gateway, relay):
    """A header named in a message's `Connection` header belongs to that hop: it reaches neither the gateway nor
    `main`, while the headers beside it go through."""
    gateway.script.update(
        _plain(b"ok", headers={"Connection": "X-Gateway-Hop", "X-Gateway-Hop": "1", "X-Kept": "reply"})
    )
    response = _call(relay(), headers={"Connection": "X-Hop", "X-Hop": "1", "X-Kept": "request"})
    (seen,) = gateway.seen
    sent = _sent(seen)
    assert ("x-hop" in sent, sent["x-kept"]) == (False, "request")
    assert (response.getheader("x-gateway-hop"), response.getheader("x-kept")) == (None, "reply")


@pytest.mark.parametrize("length", ["abc", "-1"])
def test_a_content_length_that_is_not_a_whole_number_is_a_400_and_reaches_no_gateway(gateway, relay, length):
    """`main` sets the header, so a value that is not a non-negative whole number is refused, never read to EOF."""
    response = _call(relay(), headers={"Content-Length": length})
    assert response.status == 400 and gateway.seen == []


def test_a_body_shorter_than_its_content_length_is_a_400_and_reaches_no_gateway(gateway, relay):
    """A caller that leaves before its body ends is not forwarded: the gateway would wait for bytes that never come."""
    with socket.create_connection(("127.0.0.1", relay()), timeout=5) as client:
        client.sendall(b"POST /v1/messages HTTP/1.1\r\nHost: relay\r\nContent-Length: 10\r\n\r\nabc")
        client.shutdown(socket.SHUT_WR)
        raw = b"".join(iter(lambda: client.recv(4096), b""))
    assert (raw.split(b"\r\n")[0].split()[1], gateway.seen) == (b"400", [])


def test_a_head_request_the_relay_refuses_gets_its_status_and_headers_but_no_body(relay):
    """A response to `HEAD` carries no body, the relay's own 400 included."""
    with socket.create_connection(("127.0.0.1", relay()), timeout=5) as client:
        client.sendall(b"HEAD http://other.example/v1/messages HTTP/1.1\r\nHost: relay\r\n\r\n")
        raw = b"".join(iter(lambda: client.recv(4096), b""))
    head, _, body = raw.partition(b"\r\n\r\n")
    assert (head.split(b"\r\n")[0].split()[1], body) == (b"400", b"")


def test_the_gateways_status_headers_and_body_come_back_as_they_are(gateway, relay):
    """A refusal such as a rate limit reaches the caller with its status, headers and body."""
    gateway.script.update(_plain(b"slow down", 429, {"retry-after": "7"}))
    response = _call(relay())
    assert (response.status, response.getheader("retry-after"), response.body) == (429, "7", b"slow down")


def test_a_request_that_names_another_host_is_refused_and_forwarded_nowhere(gateway, relay):
    """Only the configured gateway is ever called: a request line naming a host gets a 400 and no call is made."""
    response = _call(relay(), path="http://other.example/v1/messages")
    assert response.status == 400 and gateway.seen == []


def test_a_path_is_appended_to_the_gateways_own_address_and_never_replaces_its_host(gateway, relay):
    """A gateway base with a path prefix keeps it; a path that looks like a URL stays a path on that host."""
    _call(relay(f"{gateway.url}/anthropic"), path="/http://other.example/v1/messages")
    (seen,) = gateway.seen
    assert seen.path == "/anthropic/http://other.example/v1/messages" and _sent(seen)["host"] == gateway.netloc


def test_a_gateway_that_cannot_be_reached_is_a_502_naming_the_error_type_only(relay):
    """The caller gets a 502 whose body names the exception's type, never its text."""
    response = _call(relay("http://127.0.0.1:1"))
    assert (response.status, json.loads(response.body)) == (502, {"error": "ConnectionRefusedError"})


def test_a_key_with_a_trailing_newline_is_sent_stripped_as_the_fixer_strips_its_key_file(gateway, relay):
    """`fixer.reviewer_model` strips its key file, so the relay strips the host's key and a newline breaks no header."""
    _call(relay(key=f"{KEY}\n"), headers={"X-Api-Key": relay_module.PLACEHOLDER})
    (seen,) = gateway.seen
    assert _sent(seen)["x-api-key"] == KEY
