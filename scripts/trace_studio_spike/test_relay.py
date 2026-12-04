"""Local trace relay authorization and generation lifetime checks."""

import asyncio
import base64
import json
import sys
from collections.abc import Iterator
from http.cookies import SimpleCookie
from pathlib import Path
from types import SimpleNamespace
from typing import Literal, cast
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.testclient import TestClient
from starlette.datastructures import Headers
from starlette.routing import WebSocketRoute
from starlette.websockets import WebSocket, WebSocketDisconnect

from scripts.trace_studio_spike import relay as relay_module
from scripts.trace_studio_spike.browser_origins import validate_browser_origin
from scripts.trace_studio_spike.dashboard_fixture import create_dashboard
from scripts.trace_studio_spike.launcher import PtySession
from scripts.trace_studio_spike.relay import (
    COOKIE_NAME,
    COOKIE_SECONDS,
    TICKET_SECONDS,
    Binding,
    LocalRelay,
    create_page_app,
    create_relay,
)

APP_ORIGIN = "http://app.synthetic-run.localhost:9091"
RELAY_ORIGIN = "http://relay.synthetic-run.localhost:9092"
RELAY_HOST = "relay.synthetic-run.localhost:9092"
SESSION_ID = "local-session"
GENERATION = 1
SESSION_PATH = f"/{SESSION_ID}/{GENERATION}"
TERMINAL = f"/terminal{SESSION_PATH}"
LAUNCHER = f"/launcher{SESSION_PATH}"
COOKIE = f"/dashboard-cookie{SESSION_PATH}"
LAUNCHER_TOKEN = "synthetic-launcher-token"
BOOTSTRAP_TOKEN = "synthetic-bootstrap-token"
APP_HEADERS = {"origin": APP_ORIGIN}
BOOTSTRAP_HEADERS = {**APP_HEADERS, "X-Trace-Studio-Bootstrap": BOOTSTRAP_TOKEN}


def test_relay_rejects_a_hosted_origin() -> None:
    """The spike cannot be configured with a public browser origin."""
    binding = Binding("synthetic-owner", SESSION_ID, GENERATION)
    with pytest.raises(ValueError, match="loopback"):
        LocalRelay(binding, "https://outside.invalid", RELAY_ORIGIN, LAUNCHER_TOKEN)


def test_browser_origin_rejects_an_unknown_role_at_runtime() -> None:
    """Keep runtime role validation for callers outside the typed interface."""
    with pytest.raises(ValueError, match="loopback"):
        validate_browser_origin(
            "http://other.synthetic-run.localhost:9091",
            role=cast(Literal["app", "relay"], "other"),
        )


@pytest.mark.parametrize(
    ("app_origin", "relay_origin"),
    [
        ("http://localhost:9091", "http://localhost:9092"),
        ("http://127.0.0.1:9091", "http://127.0.0.1:9092"),
        (APP_ORIGIN, "http://relay.other-run.localhost:9092"),
        (APP_ORIGIN, APP_ORIGIN),
        (APP_ORIGIN, RELAY_ORIGIN + "/"),
        (APP_ORIGIN, RELAY_ORIGIN + "?extra=1"),
        (APP_ORIGIN, RELAY_ORIGIN + "#fragment"),
        (APP_ORIGIN, "http://user@relay.synthetic-run.localhost:9092"),
        (APP_ORIGIN, "http://relay.synthetic-run.localhost.invalid:9092"),
        (APP_ORIGIN, "http://relay.synthetic-run.localhost:0"),
        (APP_ORIGIN, "https://relay.synthetic-run.localhost:9092"),
    ],
)
def test_browser_origins_require_distinct_hosts_in_the_same_run(
    app_origin: str, relay_origin: str
) -> None:
    """Ports alone cannot scope cookies, and sibling runs cannot share a site."""
    with pytest.raises(ValueError):
        LocalRelay(
            Binding("synthetic-owner", SESSION_ID, GENERATION),
            app_origin,
            relay_origin,
            LAUNCHER_TOKEN,
        )


def test_browser_origin_hosts_can_share_a_port() -> None:
    """Cookie isolation comes from the per-role hosts rather than TCP ports."""
    relay = LocalRelay(
        Binding("synthetic-owner", SESSION_ID, GENERATION),
        APP_ORIGIN,
        "http://relay.synthetic-run.localhost:9091",
        LAUNCHER_TOKEN,
    )
    assert relay.app_origin == "http://app.synthetic-run.localhost:9091"
    assert relay.relay_origin == "http://relay.synthetic-run.localhost:9091"


@pytest.mark.parametrize("port_suffix", ["", ":80"])
def test_default_browser_ports_use_canonical_hosts_and_cors(port_suffix: str) -> None:
    """Accept default-port browser authorities across tickets, cookies and CORS."""
    app_origin = "http://app.synthetic-run.localhost"
    relay_origin = "http://relay.synthetic-run.localhost"
    relay = LocalRelay(
        Binding("synthetic-owner", SESSION_ID, GENERATION),
        app_origin + port_suffix,
        relay_origin + port_suffix,
        LAUNCHER_TOKEN,
    )
    assert relay.app_origin == app_origin
    assert relay.relay_origin == relay_origin
    with (
        TestClient(
            create_page_app(relay, bootstrap_token=BOOTSTRAP_TOKEN),
            base_url=app_origin,
        ) as page,
        TestClient(create_relay(relay), base_url=relay_origin) as client,
    ):
        issued = page.post(
            "/tickets",
            headers={
                "origin": app_origin,
                "X-Trace-Studio-Bootstrap": BOOTSTRAP_TOKEN,
            },
        )
        assert issued.status_code == 200
        assert issued.json()["relay_origin"] == relay_origin
        cookie = client.post(
            COOKIE,
            headers={"origin": app_origin},
            json={"ticket": issued.json()["dashboard_ticket"]},
        )
        assert cookie.status_code == 200
        preflight = client.options(
            COOKIE,
            headers={"origin": app_origin, "access-control-request-method": "POST"},
        )
        assert preflight.headers["access-control-allow-origin"] == app_origin
        assert preflight.headers["access-control-allow-credentials"] == "true"
        for browser, host in (
            (page, "app.other-run.localhost"),
            (client, "relay.other-run.localhost"),
        ):
            refused = browser.get("/", headers={"host": host})
            assert refused.status_code == 403
            assert refused.json() == {"detail": "Host refused"}


@pytest.mark.parametrize(
    "name", ["TRACE_STUDIO_LAUNCHER_TOKEN", "GOOGLE_APPLICATION_CREDENTIALS"]
)
def test_pty_rejects_credentials_in_the_child_environment(name: str) -> None:
    """Disallow a trusted-parent credential before the fixture spawns a child."""
    with pytest.raises(ValueError, match="unapproved key"):
        PtySession(("/bin/sh",), home=Path("/"), env={name: "synthetic"})


@pytest.fixture
def studio() -> Iterator[tuple[LocalRelay, TestClient, TestClient]]:
    """Pair in-process ASGI clients around a single synthetic authority."""
    relay = LocalRelay(
        binding=Binding(user_id="synthetic-owner", session_id=SESSION_ID, generation=1),
        app_origin=APP_ORIGIN,
        relay_origin=RELAY_ORIGIN,
        launcher_token=LAUNCHER_TOKEN,
    )
    with (
        TestClient(
            create_page_app(relay, bootstrap_token=BOOTSTRAP_TOKEN),
            base_url=APP_ORIGIN,
        ) as page,
        TestClient(
            create_relay(relay),
            base_url=RELAY_ORIGIN,
            headers={"host": RELAY_HOST},
        ) as client,
    ):
        yield relay, page, client


async def _wait_connected(event: asyncio.Event) -> None:
    """Fail a mocked readiness wait promptly if its handler never signals it."""
    await asyncio.wait_for(event.wait(), timeout=0.5)


def _tickets(page: TestClient) -> dict[str, str]:
    """Get fresh, purpose-specific tickets from the disposable browser app."""
    issued = page.post("/tickets", headers=BOOTSTRAP_HEADERS)
    assert issued.is_success
    return issued.json()


@pytest.mark.parametrize(
    ("asset", "media_type"),
    [("xterm.js", "text/javascript"), ("xterm.css", "text/css")],
)
def test_page_freezes_staged_assets_before_the_first_request(
    studio, tmp_path: Path, asset: str, media_type: str
) -> None:
    """Changing or removing a staged file never changes the startup asset bytes."""
    relay, _page, _client = studio
    path = tmp_path / asset
    path.write_bytes(b"inert startup fixture")
    app = create_page_app(
        relay,
        bootstrap_token=BOOTSTRAP_TOKEN,
        **{"xterm_js" if asset.endswith(".js") else "xterm_css": path},
    )
    path.write_bytes(b"inert replacement fixture")

    with TestClient(app, base_url=APP_ORIGIN) as page:
        for removed in (False, True):
            if removed:
                path.unlink()
            response = page.get(f"/{asset}")
            assert response.content == b"inert startup fixture"
            assert response.headers["content-type"] == f"{media_type}; charset=utf-8"
            assert response.headers["cache-control"] == "no-store"
            assert response.headers["x-content-type-options"] == "nosniff"


@pytest.mark.parametrize("path", ["/", "/index.js", "/xterm.js", "/xterm.css"])
def test_page_csp_forbids_form_submission(studio, path: str) -> None:
    """Every page response denies form submission independently of default-src."""
    _relay, page, _client = studio

    response = page.get(path)

    directives = response.headers["content-security-policy"].split("; ")
    assert "form-action 'none'" in directives
    assert "frame-ancestors 'none'" in directives
    assert "base-uri 'none'" in directives
    assert (
        "connect-src 'self' http://relay.synthetic-run.localhost:9092 "
        "ws://relay.synthetic-run.localhost:9092"
    ) in directives
    assert "frame-src http://relay.synthetic-run.localhost:9092" in directives


@pytest.mark.parametrize(
    ("surface", "path"),
    [("page", "/tickets"), ("relay", COOKIE), ("relay", f"/dashboard{SESSION_PATH}/")],
)
@pytest.mark.parametrize(
    "host", ["localhost:9092", "relay.other-run.localhost:9092", RELAY_HOST + "0"]
)
def test_browser_http_routes_refuse_a_different_host(
    studio, monkeypatch, surface: str, path: str, host: str
) -> None:
    """Reject Host before any browser credential can mint, exchange or forward."""
    relay, page, client = studio
    mint = Mock()
    consume = Mock()
    forward = AsyncMock()
    monkeypatch.setattr(relay, "issue_ticket", mint)
    monkeypatch.setattr(relay, "consume_ticket", consume)
    monkeypatch.setattr(relay, "dashboard", forward)

    response = (page if surface == "page" else client).post(
        path,
        headers={**BOOTSTRAP_HEADERS, "host": host},
        json={"ticket": "unused-synthetic-ticket"},
    )

    assert response.status_code == 403
    assert response.json() == {"detail": "Host refused"}
    mint.assert_not_called()
    consume.assert_not_called()
    forward.assert_not_awaited()


@pytest.mark.parametrize("origin", [APP_ORIGIN, "http://app.other-run.localhost:9091"])
def test_browser_cors_allows_only_the_exact_app_origin(studio, origin: str) -> None:
    """A related localhost name never broadens the credentialed CORS allowlist."""
    _relay, _page, client = studio
    response = client.options(
        COOKIE,
        headers={"origin": origin, "access-control-request-method": "POST"},
    )
    if origin == APP_ORIGIN:
        assert response.headers["access-control-allow-origin"] == APP_ORIGIN
        assert response.headers["access-control-allow-credentials"] == "true"
    else:
        assert "access-control-allow-origin" not in response.headers


def test_dashboard_freezes_assets_without_bypassing_installed_checks(
    monkeypatch, tmp_path: Path
) -> None:
    """Keep installed middleware and API routes while freezing static assets."""
    directory = tmp_path / "web"
    directory.mkdir()
    assets = {
        "/": (
            "index.html",
            "text/html",
            b'<link href="/style.css"><script src="/app.js"></script>',
            b'<link href="style.css"><script src="app.js"></script>',
        ),
        "/app.js": (
            "app.js",
            "text/javascript",
            b'/* inert fixture: fetch("/api/" */',
            b'/* inert fixture: fetch("api/" */',
        ),
        "/style.css": (
            "style.css",
            "text/css",
            b"/* inert style */",
            b"/* inert style */",
        ),
    }
    for filename, _media_type, original, _expected in assets.values():
        (directory / filename).write_bytes(original)
    installed = FastAPI()
    checks = Mock()

    @installed.middleware("http")
    async def installed_checks(request: Request, call_next):
        """Model installed authorization middleware surrounding all preserved routes."""
        checks(request.url.path)
        if request.headers.get("x-fixture-authorized") != "yes":
            return JSONResponse({"error": "installed check refused"}, status_code=403)
        response = await call_next(request)
        response.headers["Content-Security-Policy"] = "default-src 'self'"
        response.headers["Cache-Control"] = "no-store"
        return response

    async def installed_asset(request: Request) -> FileResponse:
        """Model installed static routes that reopen writable files per request."""
        filename, media_type, _original, _expected = assets[request.url.path]
        return FileResponse(directory / filename, media_type=media_type)

    for route in assets:
        installed.add_api_route(route, installed_asset, methods=["GET"])

    @installed.get("/api/state")
    async def installed_state() -> dict[str, str]:
        """Keep an installed API route available through the same middleware."""
        return {"state": "synthetic"}

    dashboard = SimpleNamespace(
        __file__=str(tmp_path / "dashboard.py"), create_app=Mock(return_value=installed)
    )
    monkeypatch.setitem(
        sys.modules, "trace_to_skill", SimpleNamespace(dashboard=dashboard)
    )
    monkeypatch.setitem(sys.modules, "trace_to_skill.dashboard", dashboard)
    app = create_dashboard()
    for filename, _media_type, original, _expected in assets.values():
        (directory / filename).write_bytes(original + b"\n/* inert change */")

    with TestClient(app) as client:
        for removed in (False, True):
            for route, (filename, media_type, _original, expected) in assets.items():
                if removed:
                    (directory / filename).unlink()
                assert client.get(route).status_code == 403
                response = client.get(route, headers={"x-fixture-authorized": "yes"})
                assert response.content == expected
                assert (
                    response.headers["content-type"] == f"{media_type}; charset=utf-8"
                )
                assert response.headers["cache-control"] == "no-store"
                assert (
                    "form-action 'none'" in response.headers["content-security-policy"]
                )
        assert client.get("/api/state").status_code == 403
        assert client.get(
            "/api/state", headers={"x-fixture-authorized": "yes"}
        ).json() == {"state": "synthetic"}
        assert (
            client.post("/api/spike-write", json={"value": "inert"}).status_code == 403
        )
        assert client.post(
            "/api/spike-write",
            headers={"x-fixture-authorized": "yes"},
            json={"value": "inert"},
        ).json() == {"write_count": 1}
    assert checks.call_count == 16


@pytest.mark.parametrize("bootstrap", [None, "incorrect-bootstrap-token"])
def test_ticket_mint_requires_the_trusted_bootstrap_header(
    studio, monkeypatch, bootstrap: str | None
) -> None:
    """An exact Origin alone cannot mint any browser authority."""
    relay, page, _client = studio
    mint = Mock(return_value="unused-ticket")
    monkeypatch.setattr(relay, "issue_ticket", mint)
    headers = dict(APP_HEADERS)
    if bootstrap is not None:
        headers["X-Trace-Studio-Bootstrap"] = bootstrap

    response = page.post("/tickets", headers=headers)

    assert response.status_code == 403
    mint.assert_not_called()


def test_dashboard_ticket_refresh_does_not_mint_terminal_authority(
    studio, monkeypatch
) -> None:
    """A dashboard refresh returns only the requested purpose's authority."""
    relay, page, _client = studio
    mint = Mock(return_value="synthetic-dashboard-ticket")
    monkeypatch.setattr(relay, "issue_ticket", mint)

    response = page.post("/tickets?purpose=dashboard", headers=BOOTSTRAP_HEADERS)

    assert response.status_code == 200
    assert response.json() == {
        "dashboard_ticket": "synthetic-dashboard-ticket",
        "relay_origin": RELAY_ORIGIN,
        "session_id": SESSION_ID,
        "generation": GENERATION,
    }
    mint.assert_called_once_with("dashboard")


def test_terminal_forwards_only_the_fixed_refresh_command(monkeypatch) -> None:
    """A validated browser refresh forwards no caller-controlled command fields."""
    relay = LocalRelay(
        Binding("synthetic-owner", SESSION_ID, GENERATION),
        APP_ORIGIN,
        RELAY_ORIGIN,
        LAUNCHER_TOKEN,
    )
    socket = Mock(spec=WebSocket)
    socket.headers = Headers({**APP_HEADERS, "host": RELAY_HOST})
    socket.accept = AsyncMock()
    socket.close = AsyncMock()
    socket.receive = AsyncMock(
        side_effect=[
            {"type": "websocket.receive", "text": relay.issue_ticket("terminal")},
            {
                "type": "websocket.receive",
                "text": json.dumps({"type": "refresh", "data": "discarded"}),
            },
            {"type": "websocket.disconnect", "code": 1000},
        ]
    )
    forward = AsyncMock()
    monkeypatch.setattr(relay, "_send", forward)
    app = create_relay(relay)
    handler = next(
        route.endpoint
        for route in app.routes
        if isinstance(route, WebSocketRoute)
        and route.path == "/terminal/{session_id}/{generation}"
    )

    asyncio.run(handler(socket, SESSION_ID, GENERATION))

    forward.assert_awaited_once_with({"type": "refresh"})
    socket.accept.assert_awaited_once()
    socket.close.assert_not_awaited()


@pytest.mark.parametrize(
    "hosts",
    [[], ["relay.other-run.localhost:9092"], [RELAY_HOST, RELAY_HOST]],
    ids=["missing", "other-run", "duplicate"],
)
def test_browser_websocket_refuses_a_different_host(
    monkeypatch, hosts: list[str]
) -> None:
    """A mismatched Host is refused before upgrading or reading ticket bytes."""
    relay = LocalRelay(
        Binding("synthetic-owner", SESSION_ID, GENERATION),
        APP_ORIGIN,
        RELAY_ORIGIN,
        LAUNCHER_TOKEN,
    )
    socket = Mock(spec=WebSocket)
    socket.headers = Headers(
        raw=[(b"origin", APP_ORIGIN.encode())]
        + [(b"host", host.encode()) for host in hosts]
    )
    socket.accept = AsyncMock()
    socket.close = AsyncMock()
    socket.receive = AsyncMock()
    consume = Mock()
    monkeypatch.setattr(relay, "consume_ticket", consume)
    handler = next(
        route.endpoint
        for route in create_relay(relay).routes
        if isinstance(route, WebSocketRoute)
        and route.path == "/terminal/{session_id}/{generation}"
    )

    asyncio.run(handler(socket, SESSION_ID, GENERATION))

    socket.close.assert_awaited_once_with(code=4403)
    socket.accept.assert_not_awaited()
    socket.receive.assert_not_awaited()
    consume.assert_not_called()


def test_wrong_origin_is_refused_before_the_ticket_is_consumed(studio) -> None:
    """A valid ticket still works after a foreign-Origin upgrade is refused."""
    relay, page, client = studio
    ticket = _tickets(page)["terminal_ticket"]

    with (
        pytest.raises(WebSocketDisconnect),
        client.websocket_connect(TERMINAL, headers={"origin": "http://foreign.test"}),
    ):
        pytest.fail("the relay upgraded a socket from a foreign origin")

    with client.websocket_connect(LAUNCHER) as launcher:
        launcher.send_text(LAUNCHER_TOKEN)
        assert client.portal is not None
        client.portal.call(_wait_connected, relay.launcher_connected)
        with client.websocket_connect(TERMINAL, headers=APP_HEADERS) as browser:
            browser.send_text(ticket)
            browser.send_json({"type": "input", "data": "synthetic-keystroke"})
            assert launcher.receive_json() == {
                "type": "input",
                "data": "synthetic-keystroke",
            }


def test_dashboard_exchange_ticket_is_single_use(studio) -> None:
    """A successful exchange spends the ticket and sets a narrowly scoped cookie."""
    _relay, page, client = studio
    ticket = _tickets(page)["dashboard_ticket"]
    first = client.post(COOKIE, headers=APP_HEADERS, json={"ticket": ticket})
    assert first.is_success
    cookie = SimpleCookie()
    cookie.load(first.headers["set-cookie"])
    assert set(cookie) == {COOKIE_NAME}
    authority = cookie[COOKIE_NAME]
    assert authority["path"] == f"/dashboard{SESSION_PATH}/"
    assert authority["samesite"] == "strict"
    assert authority["secure"] is True
    assert authority["httponly"] is True
    assert authority["domain"] == ""
    assert authority["max-age"] == str(COOKIE_SECONDS)
    assert authority.value in _relay._cookies
    stored = next(iter(client.cookies.jar))
    assert stored.domain == "relay.synthetic-run.localhost"
    assert stored.domain_specified is False
    assert stored.port is None

    replay = client.post(COOKIE, headers=APP_HEADERS, json={"ticket": ticket})
    assert replay.status_code == 403
    assert "set-cookie" not in replay.headers


def _dashboard_cookie(studio) -> str:
    """Exchange a real dashboard ticket for the request's cookie header."""
    _relay, page, client = studio
    response = client.post(
        COOKIE,
        headers=APP_HEADERS,
        json={"ticket": _tickets(page)["dashboard_ticket"]},
    )
    assert response.is_success
    return response.headers["set-cookie"].split(";", 1)[0]


@pytest.mark.parametrize("method", ["GET", "POST"])
def test_dashboard_cookie_forwards_request_and_hardens_response(
    studio, method: str
) -> None:
    """Cookie-authorized reads and writes traverse the correlated launcher link."""
    relay, _page, client = studio
    cookie = _dashboard_cookie(studio)

    async def reply(message: dict) -> None:
        """Return a synthetic upstream response through the pending request ID."""
        assert message["type"] == "dashboard_request"
        relay._pending[message["id"]].set_result(
            {
                "status": 201,
                "headers": {
                    "Content-Type": "text/plain",
                    "Set-Cookie": "upstream=synthetic",
                    "Connection": "keep-alive",
                    "Content-Encoding": "gzip",
                    "Content-Security-Policy": "default-src 'none'",
                    "X-Frame-Options": "DENY",
                },
                "body": base64.b64encode(b"synthetic dashboard").decode("ascii"),
            }
        )

    transport = Mock(spec=WebSocket, send_json=AsyncMock(side_effect=reply))
    relay._launcher = transport
    headers = {
        "cookie": cookie,
        "authorization": "synthetic-browser-credential",
        "content-type": "application/json",
        "x-review-token": "synthetic-review-token",
    }
    if method == "POST":
        headers["origin"] = RELAY_ORIGIN
    body = b'{"review":"accepted"}' if method == "POST" else b""

    response = client.request(
        method,
        f"/dashboard{SESSION_PATH}/api/reviews?state=pending",
        headers=headers,
        content=body,
    )

    assert response.status_code == 201
    assert response.content == b"synthetic dashboard"
    message = transport.send_json.await_args.args[0]
    assert message["method"] == method
    assert message["path"] == "/api/reviews?state=pending"
    assert base64.b64decode(message["body"]) == body
    assert message["headers"]["x-review-token"] == "synthetic-review-token"
    assert message["headers"]["content-type"] == "application/json"
    assert (
        not {"cookie", "authorization", "host", "content-length"}
        & message["headers"].keys()
    )
    assert response.headers["content-type"] == "text/plain"
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["content-security-policy"] == (
        "default-src 'self'; script-src 'self'; style-src 'self'; "
        f"frame-ancestors {APP_ORIGIN}; base-uri 'self'; object-src 'none'; "
        "form-action 'none'"
    )
    assert not {"set-cookie", "connection", "content-encoding", "x-frame-options"} & (
        response.headers.keys()
    )
    assert relay._pending == {}


@pytest.mark.parametrize(
    "refusal", ["missing-cookie", "expired-cookie", "generation", "origin", "write"]
)
def test_dashboard_refuses_wrong_authority_before_forwarding(
    studio, monkeypatch, refusal: str
) -> None:
    """Harmless mismatched authority never reaches the launcher transport."""
    relay, _page, client = studio
    cookie = _dashboard_cookie(studio)
    transport = Mock(
        spec=WebSocket,
        send_json=AsyncMock(
            side_effect=AssertionError("Refused request was forwarded")
        ),
    )
    relay._launcher = transport
    headers = {} if refusal == "missing-cookie" else {"cookie": cookie}
    generation = GENERATION + 1 if refusal == "generation" else GENERATION
    if refusal == "expired-cookie":
        expiry = next(iter(relay._cookies.values())).expires
        monkeypatch.setattr(
            relay_module,
            "time",
            SimpleNamespace(monotonic=Mock(return_value=expiry + 1)),
        )
    if refusal == "origin":
        headers["origin"] = APP_ORIGIN

    response = client.request(
        "POST" if refusal == "write" else "GET",
        f"/dashboard/{SESSION_ID}/{generation}/api/reviews",
        headers=headers,
    )

    assert response.status_code == 403
    transport.send_json.assert_not_awaited()
    assert relay._pending == {}


@pytest.mark.parametrize(
    ("failure", "status"),
    [("absent", 503), ("send", 503), ("disconnect", 503), ("metadata", 502)],
)
def test_dashboard_maps_launcher_failures_and_cleans_pending(
    studio, failure: str, status: int
) -> None:
    """Transport loss and malformed response metadata produce stable HTTP errors."""
    relay, _page, client = studio
    cookie = _dashboard_cookie(studio)

    async def fail(message: dict) -> None:
        """Model a failed send, connection teardown, or harmless wrong status type."""
        if failure == "send":
            raise RuntimeError("synthetic closed transport")
        if failure == "disconnect":
            relay._fail_pending()
        else:
            relay._pending[message["id"]].set_result(
                {"status": "unknown", "headers": {}, "body": ""}
            )

    if failure != "absent":
        relay._launcher = Mock(spec=WebSocket, send_json=AsyncMock(side_effect=fail))

    response = client.get(f"/dashboard{SESSION_PATH}/", headers={"cookie": cookie})

    assert response.status_code == status
    assert response.json()["detail"] == (
        "Invalid dashboard response" if status == 502 else "Launcher unavailable"
    )
    assert relay._pending == {}


@pytest.mark.parametrize("dimension", ["cols", "rows"])
def test_terminal_rejects_size_outside_pty_range(
    studio, monkeypatch, dimension: str
) -> None:
    """An invalid resize never reaches the launcher or breaks its attachment."""
    relay, page, client = studio
    forward = AsyncMock(side_effect=ValueError("size outside PTY range"))
    monkeypatch.setattr(relay, "_send", forward)
    with client.websocket_connect(LAUNCHER) as launcher:
        launcher.send_text(LAUNCHER_TOKEN)
        assert client.portal is not None
        client.portal.call(_wait_connected, relay.launcher_connected)
        with client.websocket_connect(TERMINAL, headers=APP_HEADERS) as browser:
            browser.send_text(_tickets(page)["terminal_ticket"])
            size = {"cols": 80, "rows": 24}
            size[dimension] = 1 << 16
            browser.send_json({"type": "resize", **size})
            with pytest.raises(WebSocketDisconnect) as rejected:
                browser.receive_text()
            assert rejected.value.code == 4403
        forward.assert_not_awaited()
        assert relay.launcher_connected.is_set()


@pytest.mark.parametrize("destination", ["dashboard", "terminal"])
def test_each_ticket_is_refused_by_the_other_endpoint(studio, destination: str) -> None:
    """Reject both cross-purpose exchanges with otherwise valid local authority."""
    relay, page, client = studio
    tickets = _tickets(page)
    if destination == "dashboard":
        wrong = client.post(
            COOKIE, headers=APP_HEADERS, json={"ticket": tickets["terminal_ticket"]}
        )
        assert wrong.status_code == 403
        assert "set-cookie" not in wrong.headers
        return

    with client.websocket_connect(TERMINAL, headers=APP_HEADERS) as writer:
        writer.send_text(tickets["terminal_ticket"])
        assert client.portal is not None
        client.portal.call(_wait_connected, relay.browser_connected)
        with client.websocket_connect(TERMINAL, headers=APP_HEADERS) as browser:
            browser.send_text(tickets["dashboard_ticket"])
            with pytest.raises(WebSocketDisconnect) as rejected:
                browser.receive_text()
            assert rejected.value.code == 4403


def test_ticket_expiry_is_enforced_without_pruning_and_prunes_stale_tickets(
    studio, monkeypatch
) -> None:
    """Refuse an expired bearer independently of opportunistic registry cleanup."""
    relay, _page, _client = studio
    clock = Mock(return_value=100.0)
    monkeypatch.setattr(relay_module, "time", SimpleNamespace(monotonic=clock))
    fresh = relay.issue_ticket("dashboard")
    assert relay.consume_ticket(fresh, "dashboard", relay.binding)
    expired = relay.issue_ticket("dashboard")
    leftover = relay.issue_ticket("dashboard")
    clock.return_value = 102.0
    live = relay.issue_ticket("dashboard")
    clock.return_value = 100.0 + TICKET_SECONDS + 1

    with monkeypatch.context() as scoped:
        scoped.setattr(relay, "_discard_expired", Mock())
        assert not relay.consume_ticket(expired, "dashboard", relay.binding)

    assert leftover in relay._tickets
    assert relay.consume_ticket(live, "dashboard", relay.binding)
    assert leftover not in relay._tickets


def test_ticket_cannot_be_redeemed_for_another_generation(studio) -> None:
    """A ticket is unusable at a different generation's exchange route."""
    _relay, page, client = studio
    ticket = _tickets(page)["dashboard_ticket"]
    wrong_route = f"/dashboard-cookie/{SESSION_ID}/{GENERATION + 1}"

    wrong = client.post(wrong_route, headers=APP_HEADERS, json={"ticket": ticket})
    assert wrong.status_code == 403
    assert "set-cookie" not in wrong.headers
    assert client.post(COOKIE, headers=APP_HEADERS, json={"ticket": ticket}).is_success


def test_unspent_terminal_ticket_is_fenced_after_generation_change(studio) -> None:
    """A prior generation's unspent authority cannot attach to the new one."""
    relay, _page, _client = studio
    old_ticket = relay.issue_ticket("terminal")
    replacement = Binding(relay.binding.user_id, SESSION_ID, GENERATION + 1)
    relay.binding = replacement

    assert not relay.consume_ticket(old_ticket, "terminal", replacement)
    assert relay.consume_ticket(relay.issue_ticket("terminal"), "terminal", replacement)


def test_revocation_closes_both_sockets_and_invalidates_dashboard_cookie(
    studio, monkeypatch
) -> None:
    """The revocation event closes the paired transports and fences dashboard reads."""
    relay, page, client = studio
    tickets = _tickets(page)
    response = client.post(
        COOKIE, headers=APP_HEADERS, json={"ticket": tickets["dashboard_ticket"]}
    )
    assert response.is_success
    cookie = response.headers["set-cookie"].split(";", 1)[0]
    closed: list[str] = []
    original = WebSocket.close

    async def remember_close(socket: WebSocket, code=1000, reason=None) -> None:
        """Record the sockets closed directly by the revocation event."""
        closed.append(socket.url.path)
        await original(socket, code, reason)

    monkeypatch.setattr(WebSocket, "close", remember_close)
    with client.websocket_connect(LAUNCHER) as launcher:
        launcher.send_text(LAUNCHER_TOKEN)
        assert client.portal is not None
        client.portal.call(_wait_connected, relay.launcher_connected)
        with client.websocket_connect(TERMINAL, headers=APP_HEADERS) as browser:
            browser.send_text(tickets["terminal_ticket"])
            browser.send_json({"type": "input", "data": "paired"})
            assert launcher.receive_json()["data"] == "paired"

            client.portal.call(relay.revoke)
            assert set(closed) == {TERMINAL, LAUNCHER}
            assert (
                client.get(
                    f"/dashboard{SESSION_PATH}/", headers={"cookie": cookie}
                ).status_code
                == 403
            )


def test_dashboard_does_not_send_failed_pending_request_to_replacement(
    monkeypatch,
) -> None:
    """A queued request failed by transport loss never reaches its replacement."""
    relay = LocalRelay(
        Binding("synthetic-owner", SESSION_ID, GENERATION),
        APP_ORIGIN,
        RELAY_ORIGIN,
        LAUNCHER_TOKEN,
    )
    replacement = Mock(spec=WebSocket, send_json=AsyncMock())

    async def scenario() -> None:
        """Lose the transport after registration but before the send lock opens."""
        queued = asyncio.Event()
        original_send = relay._send

        async def wait_to_send(message: dict) -> None:
            """Signal that dashboard registered its future and entered sending."""
            queued.set()
            await original_send(message)

        monkeypatch.setattr(relay, "_send", AsyncMock(side_effect=wait_to_send))
        async with asyncio.timeout(0.5):
            await relay._launcher_send.acquire()
            request = asyncio.create_task(
                relay.dashboard({"method": "GET"}, relay.binding)
            )
            try:
                await queued.wait()
                relay._fail_pending()
                relay._launcher = replacement
                relay._launcher_send.release()
                with pytest.raises(HTTPException) as failed:
                    await request
                assert failed.value.status_code == 503
                replacement.send_json.assert_not_awaited()
                assert relay._pending == {}
            finally:
                if relay._launcher_send.locked():
                    relay._launcher_send.release()
                request.cancel()
                await asyncio.gather(request, return_exceptions=True)

    asyncio.run(scenario())


def test_dashboard_observes_failed_future_when_send_also_fails(monkeypatch) -> None:
    """A send error keeps its 503 and retrieves an already-failed future error."""
    relay = LocalRelay(
        Binding("synthetic-owner", SESSION_ID, GENERATION),
        APP_ORIGIN,
        RELAY_ORIGIN,
        LAUNCHER_TOKEN,
    )
    send_error = RuntimeError("synthetic closed transport")

    async def scenario() -> None:
        """Fail pending work inside the send before raising the transport error."""
        loop = asyncio.get_running_loop()
        future = loop.create_future()
        observed = Mock(wraps=future.exception)
        monkeypatch.setattr(future, "exception", observed)
        monkeypatch.setattr(loop, "create_future", Mock(return_value=future))

        async def fail_send(message: dict) -> None:
            """Complete the registered future before send failure is reported."""
            relay._fail_pending()
            raise send_error

        relay._launcher = Mock(
            spec=WebSocket, send_json=AsyncMock(side_effect=fail_send)
        )
        try:
            with pytest.raises(HTTPException) as failed:
                await relay.dashboard({"method": "GET"}, relay.binding)
            assert failed.value.status_code == 503
            assert failed.value.__cause__ is send_error
            observed.assert_called_once_with()
            assert relay._pending == {}
        finally:
            future.exception()

    asyncio.run(scenario())


@pytest.mark.parametrize("endpoint", ["terminal", "launcher"])
async def test_revoke_during_accept_closes_before_first_receive(endpoint: str) -> None:
    """Close a socket revoked during acceptance before reading its first frame."""
    relay = LocalRelay(
        Binding("synthetic-owner", SESSION_ID, GENERATION),
        APP_ORIGIN,
        RELAY_ORIGIN,
        LAUNCHER_TOKEN,
    )
    socket = Mock(spec=WebSocket)
    socket.headers = Headers({**APP_HEADERS, "host": RELAY_HOST})
    socket.accept = AsyncMock(side_effect=relay.revoke)
    socket.close = AsyncMock()
    socket.receive = AsyncMock(
        return_value={"type": "websocket.disconnect", "code": 1000}
    )
    handler = next(
        route.endpoint
        for route in create_relay(relay).routes
        if isinstance(route, WebSocketRoute)
        and route.path == f"/{endpoint}/{{session_id}}/{{generation}}"
    )

    await handler(socket, SESSION_ID, GENERATION)

    socket.accept.assert_awaited_once()
    socket.receive.assert_not_awaited()
    socket.close.assert_awaited_once_with(code=4403)


@pytest.mark.parametrize("endpoint", ["terminal", "launcher"])
def test_revoke_closes_accepted_socket_waiting_for_first_frame(endpoint: str) -> None:
    """Revocation closes accepted sockets before either handler receives a frame."""
    relay = LocalRelay(
        Binding("synthetic-owner", SESSION_ID, GENERATION),
        APP_ORIGIN,
        RELAY_ORIGIN,
        LAUNCHER_TOKEN,
    )
    socket = Mock(spec=WebSocket)
    socket.headers = Headers({**APP_HEADERS, "host": RELAY_HOST})
    socket.accept = AsyncMock()
    handler = next(
        route.endpoint
        for route in create_relay(relay).routes
        if isinstance(route, WebSocketRoute)
        and route.path == f"/{endpoint}/{{session_id}}/{{generation}}"
    )

    async def scenario() -> None:
        """Revoke after acceptance and before any authentication frame arrives."""
        receiving = asyncio.Event()
        disconnected = asyncio.Event()

        async def receive() -> dict:
            """Wait for the mocked close event without emitting a first frame."""
            receiving.set()
            await disconnected.wait()
            return {"type": "websocket.disconnect", "code": 4403}

        async def close(*, code: int) -> None:
            """Release the blocked receive when revocation closes the socket."""
            disconnected.set()

        socket.receive = AsyncMock(side_effect=receive)
        socket.close = AsyncMock(side_effect=close)
        async with asyncio.timeout(0.5):
            task = asyncio.create_task(handler(socket, SESSION_ID, GENERATION))
            try:
                await receiving.wait()
                socket.accept.assert_awaited_once()
                await relay.revoke()
                socket.close.assert_awaited_once_with(code=4403)
                await task
                assert relay._browser is None
                assert relay._launcher is None
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    asyncio.run(scenario())
