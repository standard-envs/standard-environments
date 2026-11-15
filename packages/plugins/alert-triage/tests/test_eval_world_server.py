"""The eval's world server: the fakes over HTTPS under their real host names, reached by the plugin's client."""

from __future__ import annotations

import json
import socket
import socketserver
import ssl
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from alert_triage.monitoring import MonitoringClient
from at_support import DATA, world_module
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

exchange = world_module("exchange")
Answer, Call, Log = exchange.Answer, exchange.Call, exchange.Log
server_module = world_module("server")
Router, serve = server_module.Router, server_module.serve
Monitoring = world_module("fake_monitoring").Monitoring
Slack = world_module("fake_slack").Slack

PROJECT = "general-envs-poc-20260824"
READER = "ya29.reader-" + "0" * 20
BOT = "xoxb-eval-" + "0" * 24
CHANNEL = "C0CFMNLB1PF"
ALERTS = json.loads((DATA / "monitoring" / "alerts.json").read_text())["alerts"]


def _named(name: str) -> x509.Name:
    """A certificate name holding one common name."""
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])


def _usage(*, signs_certificates: bool) -> x509.KeyUsage:
    """What a key is for: an authority's signs certificates, a leaf's signs the TLS greeting."""
    return x509.KeyUsage(
        digital_signature=not signs_certificates,
        key_cert_sign=signs_certificates,
        crl_sign=signs_certificates,
        content_commitment=False,
        key_encipherment=False,
        data_encipherment=False,
        key_agreement=False,
        encipher_only=False,
        decipher_only=False,
    )


def _certificate(folder: Path, hosts: tuple[str, ...]) -> tuple[Path, ssl.SSLContext]:
    """An authority made for this test and a leaf it signed for `hosts`: the authority's file, the server's context."""
    start = datetime.now(UTC) - timedelta(minutes=5)
    authority_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    builder = x509.CertificateBuilder().not_valid_before(start).not_valid_after(start + timedelta(days=1))
    authority = (
        builder.subject_name(_named("eval world authority"))
        .issuer_name(_named("eval world authority"))
        .public_key(authority_key.public_key())
        .serial_number(x509.random_serial_number())
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(authority_key.public_key()), critical=False)
        .add_extension(_usage(signs_certificates=True), critical=True)
        .sign(authority_key, hashes.SHA256())
    )
    leaf_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    leaf = (
        builder.subject_name(_named("eval world"))
        .issuer_name(authority.subject)
        .public_key(leaf_key.public_key())
        .serial_number(x509.random_serial_number())
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(host) for host in hosts]), critical=False)
        .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(authority_key.public_key()), critical=False)
        .sign(authority_key, hashes.SHA256())
    )
    pem = serialization.Encoding.PEM
    (folder / "authority.pem").write_bytes(authority.public_bytes(pem))
    (folder / "leaf.pem").write_bytes(leaf.public_bytes(pem))
    key = leaf_key.private_bytes(pem, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    (folder / "leaf.key").write_bytes(key)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(folder / "leaf.pem", folder / "leaf.key")
    return folder / "authority.pem", context


class Echo:
    """A fake that says back what it was sent, to hold the server to what it hands a fake."""

    HOSTS = ("echo.example",)

    def answer(self, call: Call) -> Answer:
        """The request's parts as JSON, the body's bytes back under `/raw`, and an error under `/boom`."""
        if call.path == "/boom":
            raise RuntimeError("secret detail")
        if call.path == "/raw":
            return Answer(207, call.body, {"Content-Type": "application/x-eval", "X-Fake": "echo"})
        seen = {"method": call.method, "host": call.host, "path": call.path, "query": call.query}
        return Answer(200, {**seen, "body": call.body.decode(), "sent": call.headers.get("x-sent")})


class World:
    """Monitoring, Slack and the echo behind one HTTPS server on loopback, with the names sent there."""

    def __init__(self, folder: Path, monkeypatch: pytest.MonkeyPatch, trust: tuple[Path, ssl.SSLContext]) -> None:
        """Start the server and point every faked host name, on any port, at it."""
        self.log = Log(folder / "sidecar" / "calls.jsonl")
        monitoring = Monitoring(
            self.log, project=PROJECT, authorized=lambda token: token == READER, alerts=ALERTS, series=[]
        )
        self.slack = Slack(self.log, token=BOT, channels=[CHANNEL], clock=lambda: 1794175346.0)
        self.router = Router(self.log, [monitoring, self.slack, Echo()])
        self.authority, context = trust
        self.server = serve(self.router, ("127.0.0.1", 0), context)
        port, real = self.server.server_port, socket.getaddrinfo
        for name in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
            monkeypatch.delenv(name, raising=False)  # a proxy would look the faked names up itself

        def resolve(host, wanted, *rest, **named):
            """A faked name is this server; any other name is looked up as it would be."""
            faked = host in (*self.router.hosts, "nobody.example")
            return real("127.0.0.1" if faked else host, port if faked else wanted, *rest, **named)

        monkeypatch.setattr(socket, "getaddrinfo", resolve)

    def lines(self) -> list[dict]:
        """The request log, in order."""
        return [json.loads(line) for line in self.log.path.read_text().splitlines()]


@pytest.fixture(scope="module")
def trust(tmp_path_factory) -> tuple[Path, ssl.SSLContext]:
    """One authority and leaf for the module: every test serves the same host names."""
    return _certificate(tmp_path_factory.mktemp("trust"), (*Monitoring.HOSTS, *Slack.HOSTS, *Echo.HOSTS))


@pytest.fixture
def world(tmp_path, monkeypatch, trust):
    """One served world per test, trusted through the variable the trial's image will set."""
    # Review (headless, 2026-11-15), not changed: a `World` that fails to build leaves its server up.
    # That is a broken setup, which fails every test here and is fixed, not cleaned up after.
    made = World(tmp_path, monkeypatch, trust)
    monkeypatch.setenv("SSL_CERT_FILE", str(made.authority))
    yield made
    made.server.shutdown()
    made.server.server_close()


def test_the_plugins_monitoring_client_reads_alerts_over_https_under_the_real_name(world):
    """Nothing in the client is told about the fake: the name resolves to it and its certificate is trusted."""
    with MonitoringClient(PROJECT, token=lambda: READER) as client:
        alerts = client.alerts(opened_after=datetime(2026, 1, 1, tzinfo=UTC))

    assert len(alerts) == len(ALERTS)
    assert [(line["app"], line["method"], line["status"]) for line in world.lines()] == [
        ("monitoring", "alerts.list", 200)
    ]


def test_a_second_host_on_the_same_server_goes_to_its_own_fake(world):
    """Slack's name reaches the Slack fake, with the body and the bearer as they were sent."""
    sent = httpx.post(
        "https://slack.com/api/chat.postMessage",
        json={"channel": CHANNEL, "text": "hello"},
        headers={"Authorization": f"Bearer {BOT}"},
    )

    assert sent.json()["ok"] is True
    assert [message["text"] for message in world.slack.state()["channels"][CHANNEL]] == ["hello"]


def test_a_fake_gets_the_method_host_path_query_headers_and_body(world):
    """The host loses its port and its capitals; the query is split off the path."""
    seen = httpx.put("https://ECHO.example:443/a/b?x=1&y=2", content=b"payload", headers={"X-Sent": "yes"}).json()

    expected = {"method": "PUT", "host": "echo.example", "path": "/a/b", "query": "x=1&y=2"}
    assert seen == {**expected, "body": "payload", "sent": "yes"}


def test_an_answer_of_bytes_goes_out_as_it_is_with_the_fakes_headers(world):
    """Git's answers are bytes with their own content type; the server adds only the length."""
    got = httpx.post("https://echo.example/raw", content=b"\x00\x01pack")

    assert (got.status_code, got.content) == (207, b"\x00\x01pack")
    assert (got.headers["content-type"], got.headers["x-fake"]) == ("application/x-eval", "echo")


def test_a_body_sent_in_chunks_arrives_whole(world):
    """Git sends a large push with no length, in chunks."""
    got = httpx.post("https://echo.example/raw", content=iter([b"one ", b"two ", b"three"]))

    assert got.content == b"one two three"


def test_a_host_no_fake_answers_for_is_a_logged_404(world):
    """The certificate does not name it, so only a caller that skips the check gets as far as the 404."""
    got = httpx.get("https://nobody.example/x", verify=False)

    assert got.status_code == 404
    assert world.lines() == [
        {**world.lines()[0], "app": "world", "method": "unknown_host", "host": "nobody.example", "path": "/x"}
    ]


def test_a_caller_that_does_not_trust_the_authority_is_refused_and_the_server_goes_on(world, monkeypatch):
    """Without the trial's certificate variable the greeting fails, nothing is logged, and the next caller is served."""
    monkeypatch.delenv("SSL_CERT_FILE")
    with pytest.raises(httpx.ConnectError):
        httpx.get("https://echo.example/a")
    monkeypatch.setenv("SSL_CERT_FILE", str(world.authority))

    assert httpx.get("https://echo.example/a").status_code == 200
    assert world.lines() == []


def test_two_fakes_naming_one_host_cannot_be_served_together(tmp_path):
    """The world is refused when it is built, before any request could go to the wrong fake."""
    with pytest.raises(ValueError, match="echo.example"):
        Router(Log(tmp_path / "calls.jsonl"), [Echo(), Echo()])


def _wire(world, request: bytes) -> bytes:
    """Everything the server sends back for bytes written straight onto one TLS connection."""
    trusted = ssl.create_default_context(cafile=str(world.authority))
    plain = socket.create_connection(("127.0.0.1", world.server.server_port), timeout=10)
    with trusted.wrap_socket(plain, server_hostname="echo.example") as secure:
        secure.sendall(request)
        got = b""
        while piece := secure.recv(65536):
            got += piece
    return got


def test_a_fake_that_raises_is_a_logged_500_and_the_server_goes_on(world):
    """The caller gets an answer, the log names the error's type and never its text, and the next call is served."""
    got = httpx.get("https://echo.example/boom")

    assert got.status_code == 500 and "secret detail" not in got.text
    assert httpx.get("https://echo.example/a").status_code == 200
    broken = {"method": "broken", "verb": "GET", "host": "echo.example", "path": "/boom", "error": "RuntimeError"}
    assert world.lines() == [{**world.lines()[0], "app": "world", **broken, "status": 500}]
    assert "secret detail" not in world.log.path.read_text()


def test_a_body_that_cannot_be_read_is_a_logged_500(world):
    """A chunk size that is no number is the caller's fault; it is answered and the connection closed."""
    head = b"POST /raw HTTP/1.1\r\nHost: echo.example\r\nTransfer-Encoding: chunked\r\n\r\n"

    assert _wire(world, head + b"zz\r\n").startswith(b"HTTP/1.1 500 ")
    assert [(line["method"], line["error"]) for line in world.lines()] == [("broken", "ValueError")]


def test_trailers_after_the_last_chunk_are_read_so_the_next_request_is_served(world):
    """Two requests on one connection: the first ends in trailers, which must not be taken for the second."""
    first = b"POST /raw HTTP/1.1\r\nHost: echo.example\r\nTransfer-Encoding: chunked\r\n\r\n"
    first += b"3\r\nabc\r\n0\r\nX-One: 1\r\nX-Two: 2\r\n\r\n"
    second = b"GET /a HTTP/1.1\r\nHost: echo.example\r\nConnection: close\r\n\r\n"
    got = _wire(world, first + second)

    assert got.count(b"HTTP/1.1 207 ") == 1 and got.count(b"HTTP/1.1 200 ") == 1 and b"HTTP/1.1 400 " not in got


def test_chunks_win_over_a_length_sent_with_them(world):
    """RFC 9112 section 6.3: with both headers the body is the chunks."""
    head = b"POST /raw HTTP/1.1\r\nHost: echo.example\r\nContent-Length: 3\r\nTransfer-Encoding: chunked\r\n"
    got = _wire(world, head + b"Connection: close\r\n\r\n5\r\nhello\r\n0\r\n\r\n")

    assert got.startswith(b"HTTP/1.1 207 ") and got.endswith(b"\r\n\r\nhello")


def test_head_and_options_reach_the_fake(world):
    """`HEAD` gets the headers of its answer and no body; `OPTIONS` is a request like any other."""
    head = httpx.head("https://echo.example/a")

    assert (head.status_code, head.content) == (200, b"") and int(head.headers["content-length"]) > 0
    assert httpx.options("https://echo.example/a").json()["method"] == "OPTIONS"


def test_a_host_that_is_an_ipv6_address_loses_its_port_and_brackets(world):
    """`[::1]:8443` is the address `::1`, which no fake answers for."""
    httpx.get("https://nobody.example/x", verify=False, headers={"Host": "[::1]:8443"})

    assert [(line["method"], line["host"]) for line in world.lines()] == [("unknown_host", "::1")]


def test_without_a_certificate_the_server_speaks_plain_http(tmp_path):
    """`serve` with no `tls` is the same router over HTTP, the host still read from the header."""
    plain = serve(Router(Log(tmp_path / "calls.jsonl"), [Echo()]), ("127.0.0.1", 0))
    try:
        got = httpx.get(f"http://127.0.0.1:{plain.server_port}/a?x=1", headers={"Host": "echo.example"})
    finally:
        plain.shutdown()
        plain.server_close()

    assert got.json()["host"] == "echo.example" and got.json()["query"] == "x=1"


def test_the_server_closes_each_tls_connection_itself(world, monkeypatch):
    """The wrapped socket is closed when its requests are done, not whenever the collector finds it."""
    closed, real = threading.Event(), ssl.SSLSocket.close

    def close(wrapped):
        """Note the server's side closing, then close."""
        if wrapped.server_side:
            closed.set()
        real(wrapped)

    monkeypatch.setattr(ssl.SSLSocket, "close", close)
    httpx.get("https://echo.example/a", headers={"Connection": "close"})

    assert closed.wait(5)


@pytest.mark.parametrize(
    "request_bytes",
    [
        b"POST /raw HTTP/1.1\r\nHost: echo.example\r\nContent-Length: -1\r\n\r\n",
        b"POST /raw HTTP/1.1\r\nHost: echo.example\r\nTransfer-Encoding: chunked\r\n\r\n+5\r\nhello\r\n0\r\n\r\n",
        b"POST /raw HTTP/1.1\r\nHost: echo.example\r\nTransfer-Encoding: chunked\r\n\r\n0x5\r\nhello\r\n0\r\n\r\n",
        b"POST /raw HTTP/1.1\r\nHost: echo.example\r\nTransfer-Encoding: chunked\r\n\r\n3\r\nabcdef\r\n0\r\n\r\n",
    ],
    ids=["negative length", "signed chunk", "prefixed chunk", "long chunk"],
)
def test_a_size_that_is_signed_prefixed_or_wrong_is_a_500_not_a_hang(world, request_bytes):
    """A length is digits and a chunk size hex digits, and a chunk is as long as it says."""
    assert _wire(world, request_bytes).startswith(b"HTTP/1.1 500 ")


def test_a_500_tells_the_caller_the_connection_closes_and_logs_the_host_as_any_other_line_does(world):
    """The host in a `broken` line is the one a served line would carry: no port, no capitals."""
    got = _wire(world, b"GET /boom HTTP/1.1\r\nHost: ECHO.example:443\r\n\r\n")

    assert got.startswith(b"HTTP/1.1 500 ") and b"\r\nConnection: close\r\n" in got
    assert [line["host"] for line in world.lines()] == ["echo.example"]


def test_a_caller_that_connects_and_says_nothing_is_hung_up_on(world):
    """The TLS greeting has a deadline, so a silent caller does not hold its thread for the whole trial."""
    world.server.greeting = 0.2
    with socket.create_connection(("127.0.0.1", world.server.server_port), timeout=5) as silent:
        assert silent.recv(1) == b""


def test_a_body_shorter_than_its_length_never_reaches_a_fake(tmp_path):
    """A caller that sends less than it said and stops writing gets the 500, and the fake is not asked."""
    log = Log(tmp_path / "calls.jsonl")
    plain = serve(Router(log, [Echo()]), ("127.0.0.1", 0))
    try:
        with socket.create_connection(("127.0.0.1", plain.server_port), timeout=10) as caller:
            caller.sendall(b"POST /raw HTTP/1.1\r\nHost: echo.example\r\nContent-Length: 10\r\n\r\nabc")
            caller.shutdown(socket.SHUT_WR)
            got = b""
            while piece := caller.recv(65536):
                got += piece
    finally:
        plain.shutdown()
        plain.server_close()

    assert got.startswith(b"HTTP/1.1 500 ")
    assert [json.loads(line)["method"] for line in log.path.read_text().splitlines()] == ["broken"]


def test_the_server_waits_for_a_connection_and_never_on_a_timer(tmp_path, monkeypatch):
    """`serve_forever` wakes twice a second to look for a shutdown; the world's loop sleeps until someone connects."""
    polled = []
    monkeypatch.setattr(socketserver.BaseServer, "serve_forever", lambda self, *args: polled.append(self))
    plain = serve(Router(Log(tmp_path / "calls.jsonl"), [Echo()]), ("127.0.0.1", 0))
    try:
        got = httpx.get(f"http://127.0.0.1:{plain.server_port}/a", headers={"Host": "echo.example"})
    finally:
        plain.shutdown()
        plain.server_close()

    assert got.status_code == 200 and polled == [] and plain.timeout is None


@pytest.fixture
def proxied(monkeypatch):
    """A proxy named in the environment, at an address nothing listens on."""
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9")


def test_a_proxy_in_the_environment_is_not_used(proxied, world):
    """The faked names are resolved here, so a request sent through a proxy would never reach the world."""
    assert httpx.get("https://echo.example/a").status_code == 200
