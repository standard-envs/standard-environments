"""Keep the synthetic HTTPS harness isolated from the default local profile."""

import asyncio
import base64
from http.cookies import SimpleCookie
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from scripts.trace_studio_spike import launcher
from scripts.trace_studio_spike.browser_origins import SyntheticHttpsProfile
from scripts.trace_studio_spike.relay import Binding, LocalRelay, create_relay

APP = "https://dev.standardenvs.com"
RELAY = "https://synthetic-123.us-east1.run.app"
SESSION = "synthetic-session"


def _profile() -> SyntheticHttpsProfile:
    """Approve one synthetic relay destination and generation."""
    return SyntheticHttpsProfile(RELAY, SESSION, 7)


def _relay(**options) -> LocalRelay:
    """Use only a synthetic admin in the explicit HTTPS profile."""
    ready = options.pop("ready", True)
    relay = LocalRelay(
        Binding("synthetic-admin", SESSION, 7),
        APP,
        RELAY,
        "ephemeral-launcher",
        https_profile=options.pop("https_profile", _profile()),
        **options,
    )

    if ready:
        relay.launcher_connected.set()
    return relay


def _config(**options) -> launcher.LauncherConfig:
    """Bind the trusted channel and bridge to one HTTPS launch."""
    values = {
        "relay_url": f"wss://synthetic-123.us-east1.run.app/launcher/{SESSION}/7",
        "token": "ephemeral-launcher",
        "dashboard_origin": "http://127.0.0.1:9093",
        "relay_origin": RELAY,
        "https_profile": _profile(),
        "dashboard_request": AsyncMock(
            return_value={"status": 200, "headers": {}, "body": ""}
        ),
        **options,
    }
    return launcher.LauncherConfig(**values)


@pytest.mark.parametrize(
    "origin",
    [
        "http://synthetic-123.us-east1.run.app",
        RELAY + "/",
        RELAY + ":443",
        RELAY + "?extra=1",
        RELAY + "#fragment",
        "https://user@synthetic-123.us-east1.run.app",
        "https://outside.invalid",
        "https://synthetic.run.app.invalid",
        "https://*.run.app",
    ],
)
def test_https_profile_rejects_noncanonical_or_foreign_relay(origin: str) -> None:
    """The approved endpoint must be one exact canonical Cloud Run origin."""
    with pytest.raises(ValueError):
        SyntheticHttpsProfile(origin, SESSION, 7)


@pytest.mark.parametrize(
    "session,generation", [("../other", 7), ("", 7), (SESSION, 0), (SESSION, True)]
)
def test_https_profile_requires_one_unambiguous_generation(session, generation) -> None:
    """Cloud launcher paths cannot alias a different session generation."""
    with pytest.raises(ValueError):
        SyntheticHttpsProfile(RELAY, session, generation)


def test_default_relay_still_refuses_the_hosted_pair() -> None:
    """HTTPS admission is unavailable unless the isolated profile is supplied."""
    with pytest.raises(ValueError):
        LocalRelay(Binding("synthetic-admin", SESSION, 7), APP, RELAY, "ephemeral")


@pytest.mark.parametrize(
    "app,origin,binding",
    [
        ("https://outside.invalid", RELAY, Binding("synthetic-admin", SESSION, 7)),
        (
            APP,
            "https://foreign-123.us-east1.run.app",
            Binding("synthetic-admin", SESSION, 7),
        ),
        (APP, RELAY, Binding("real-user", SESSION, 7)),
        (APP, RELAY, Binding("synthetic-admin", SESSION, 8)),
    ],
)
def test_https_relay_refuses_foreign_binding_or_pair(app, origin, binding) -> None:
    """The profile grants no authority for a real principal or foreign endpoint."""
    with pytest.raises(ValueError):
        LocalRelay(binding, app, origin, "ephemeral", https_profile=_profile())


@pytest.mark.parametrize(
    "url",
    [
        f"ws://synthetic-123.us-east1.run.app/launcher/{SESSION}/7",
        f"wss://foreign-123.us-east1.run.app/launcher/{SESSION}/7",
        f"wss://synthetic-123.us-east1.run.app/launcher/{SESSION}/8",
        f"wss://synthetic-123.us-east1.run.app/launcher/{SESSION}/7?extra=1",
    ],
)
def test_https_launcher_requires_exact_tls_generation_destination(url: str) -> None:
    """No plaintext, foreign destination or old generation reaches connect."""
    with pytest.raises(ValueError):
        _config(relay_url=url)


def test_https_launcher_requires_bridge_and_preserves_fixed_dashboard() -> None:
    """The cloud profile cannot fall back to parent HTTP or a foreign upstream."""
    for options in (
        {"dashboard_request": None},
        {"dashboard_origin": "https://outside.invalid"},
    ):
        with pytest.raises(ValueError):
            _config(**options)


@pytest.mark.parametrize(
    "origin,token",
    [
        (None, None),
        (APP, None),
        (APP, "wrong"),
        ("https://outside.invalid", "ephemeral-bootstrap"),
    ],
)
def test_synthetic_issuer_requires_exact_origin_and_bootstrap(origin, token) -> None:
    """Neither public ingress nor an app Origin alone mints synthetic tickets."""
    relay = _relay()
    relay.issue_ticket = Mock()
    headers = {}
    if origin:
        headers["origin"] = origin
    if token:
        headers["x-trace-studio-bootstrap"] = token
    with TestClient(
        create_relay(relay, bootstrap_token="ephemeral-bootstrap"), base_url=RELAY
    ) as client:
        response = client.post("/synthetic-tickets", headers=headers)
    assert response.status_code == 403
    relay.issue_ticket.assert_not_called()


def test_synthetic_issuer_and_cross_site_cookie_stay_scoped() -> None:
    """Cross-site opt-in retains single-use, host-only and generation cookie scope."""
    relay = _relay()
    with TestClient(
        create_relay(relay, bootstrap_token="ephemeral-bootstrap"), base_url=RELAY
    ) as client:
        issued = client.post(
            "/synthetic-tickets",
            headers={"origin": APP, "x-trace-studio-bootstrap": "ephemeral-bootstrap"},
        )
        assert issued.status_code == 200
        details = issued.json()
        assert details["generation"] == 7
        assert details["session_id"] == SESSION
        assert details["relay_origin"] == RELAY
        response = client.post(
            f"/dashboard-cookie/{SESSION}/7",
            headers={"origin": APP},
            json={"ticket": details["dashboard_ticket"]},
        )
        assert response.status_code == 200
        cookie = SimpleCookie()
        cookie.load(response.headers["set-cookie"])
        authority = cookie["trace_dashboard"]
        assert authority["samesite"] == "none"
        assert authority["secure"] is True
        assert authority["httponly"] is True
        assert authority["domain"] == ""
        assert authority["path"] == f"/dashboard/{SESSION}/7/"
        assert (
            client.post(
                f"/dashboard-cookie/{SESSION}/7",
                headers={"origin": APP},
                json={"ticket": details["dashboard_ticket"]},
            ).status_code
            == 403
        )
        client.cookies.clear()
        assert client.get(f"/dashboard/{SESSION}/7/").status_code == 403


@pytest.mark.parametrize(
    "host,origin,scheme",
    [
        ("foreign.run.app", None, "wss"),
        ("synthetic-123.us-east1.run.app", APP, "wss"),
        ("synthetic-123.us-east1.run.app", None, "ws"),
    ],
)
def test_https_launcher_refuses_foreign_host_browser_origin_or_plaintext(
    host, origin, scheme
) -> None:
    """Cloud trusted transport requires its exact TLS host and an absent Origin."""
    headers = {"host": host, "authorization": "Bearer ephemeral-launcher"}
    if origin:
        headers["origin"] = origin
    with (
        TestClient(create_relay(_relay()), base_url=RELAY) as client,
        pytest.raises(WebSocketDisconnect),
        client.websocket_connect(
            f"{scheme}://synthetic-123.us-east1.run.app/launcher/{SESSION}/7",
            headers=headers,
        ),
    ):
        pass


def test_https_launcher_accepts_exact_authenticated_transport() -> None:
    """The same bearer and valid host/TLS with no Origin can connect."""
    with (
        TestClient(create_relay(_relay(ready=False)), base_url=RELAY) as client,
        client.websocket_connect(
            f"wss://synthetic-123.us-east1.run.app/launcher/{SESSION}/7",
            headers={"authorization": "Bearer ephemeral-launcher"},
        ),
    ):
        pass


async def test_cloud_bridge_is_awaited_without_direct_parent_http(monkeypatch) -> None:
    """Only validated method/path and permitted headers reach the fixed bridge."""
    http = Mock(side_effect=AssertionError("direct parent HTTP forbidden"))
    monkeypatch.setattr(launcher.http.client, "HTTPConnection", http)
    bridge = AsyncMock(
        return_value={
            "status": 202,
            "headers": {},
            "body": base64.b64encode(b"ok").decode(),
        }
    )
    config = _config(dashboard_request=bridge)
    message = {
        "id": "request",
        "method": "POST",
        "path": "/api/spike-write",
        "headers": {
            "origin": RELAY,
            "x-review-token": "review",
            "authorization": "foreign",
        },
        "body": "e30=",
    }
    result = await launcher.dispatch_dashboard_request(config, message)
    assert result == {
        "type": "dashboard_response",
        "id": "request",
        "status": 202,
        "headers": {},
        "body": "b2s=",
    }
    bridge.assert_awaited_once_with(
        {**message, "headers": {"origin": RELAY, "x-review-token": "review"}}
    )
    http.assert_not_called()


@pytest.mark.parametrize(
    "method,path,origin",
    [
        ("POST", "/api/spike-write", None),
        ("GET", "//foreign.invalid", RELAY),
        ("GET", "/api/state", "https://outside.invalid"),
        ("TRACE", "/api/state", RELAY),
    ],
)
async def test_cloud_bridge_refuses_invalid_requests_before_dispatch(
    method, path, origin
) -> None:
    """A callback cannot bypass central dashboard method/path/Origin checks."""
    bridge = AsyncMock()
    result = await launcher.dispatch_dashboard_request(
        _config(dashboard_request=bridge),
        {
            "id": "request",
            "method": method,
            "path": path,
            "headers": {} if origin is None else {"origin": origin},
        },
    )
    assert result["status"] == 400
    bridge.assert_not_awaited()


async def test_cloud_bridge_write_failure_preserves_unknown_outcome() -> None:
    """Transport loss after dispatch never reports a rejected synthetic write."""
    bridge = AsyncMock(side_effect=OSError("synthetic transport loss"))
    result = await launcher.dispatch_dashboard_request(
        _config(dashboard_request=bridge),
        {
            "id": "request",
            "method": "POST",
            "path": "/api/spike-write",
            "headers": {"origin": RELAY},
        },
    )
    assert result["status"] == 502
    assert result["error"] == "write_outcome_unknown"


def test_synthetic_ticket_route_is_absent_without_explicit_bootstrap() -> None:
    """The HTTPS profile alone does not enable public synthetic issuance."""
    with TestClient(create_relay(_relay()), base_url=RELAY) as client:
        assert (
            client.post("/synthetic-tickets", headers={"origin": APP}).status_code
            == 404
        )


def test_https_http_requests_require_exact_host_and_tls() -> None:
    """A proxy must attest HTTPS and the precise approved relay Host."""
    app = create_relay(_relay(), bootstrap_token="ephemeral-bootstrap")
    headers = {"origin": APP, "x-trace-studio-bootstrap": "ephemeral-bootstrap"}
    with TestClient(app, base_url=RELAY) as client:
        assert (
            client.post(
                "/synthetic-tickets", headers={**headers, "host": "foreign.run.app"}
            ).status_code
            == 403
        )
        assert (
            client.post(
                "http://synthetic-123.us-east1.run.app/synthetic-tickets",
                headers=headers,
            ).status_code
            == 403
        )
        preflight = client.options(
            "/synthetic-tickets",
            headers={
                "origin": APP,
                "access-control-request-method": "POST",
                "access-control-request-headers": "x-trace-studio-bootstrap",
            },
        )
        assert preflight.status_code == 200
        assert preflight.headers["access-control-allow-origin"] == APP
        foreign = client.options(
            "/synthetic-tickets",
            headers={
                "origin": "https://outside.invalid",
                "access-control-request-method": "POST",
            },
        )
        assert "access-control-allow-origin" not in foreign.headers


def test_cloud_direct_http_adapter_cannot_bypass_the_bridge(monkeypatch) -> None:
    """Even a mistaken direct adapter call refuses parent-side cloud forwarding."""
    http = Mock()
    monkeypatch.setattr(launcher.http.client, "HTTPConnection", http)
    response = launcher._dashboard_request(
        _config(),
        {"id": "request", "method": "GET", "path": "/api/state", "headers": {}},
    )
    assert response["status"] == 400
    http.assert_not_called()


@pytest.mark.parametrize(
    "route,headers",
    [
        ("terminal", {"origin": APP}),
        (
            "terminal",
            {"origin": APP, "sec-websocket-protocol": "trace-studio, missing-ticket"},
        ),
        ("launcher", {}),
        ("launcher", {"authorization": "Bearer wrong-launch-token"}),
    ],
)
async def test_cloud_websocket_authority_is_required_before_upgrade(
    route, headers
) -> None:
    """Public TLS ingress cannot upgrade either unauthenticated transport."""
    from types import SimpleNamespace

    from starlette.datastructures import Headers

    app = create_relay(_relay())
    endpoint = next(
        item.endpoint
        for item in app.routes
        if item.path == f"/{route}/{{session_id}}/{{generation}}"
    )
    socket = Mock(
        headers=Headers({"host": "synthetic-123.us-east1.run.app", **headers}),
        url=SimpleNamespace(scheme="wss"),
        accept=AsyncMock(side_effect=AssertionError("unauthenticated upgrade")),
        close=AsyncMock(),
    )
    await endpoint(socket, SESSION, 7)
    socket.accept.assert_not_awaited()
    socket.close.assert_awaited_once_with(code=4403)


async def test_cloud_terminal_consumes_upgrade_ticket_once() -> None:
    """The admitted synthetic upgrade cannot be replayed after disconnection."""
    from types import SimpleNamespace

    from starlette.datastructures import Headers

    relay = _relay()
    ticket = relay.issue_ticket("terminal")
    endpoint = next(
        item.endpoint
        for item in create_relay(relay).routes
        if item.path == "/terminal/{session_id}/{generation}"
    )
    socket = Mock(
        headers=Headers(
            {
                "host": "synthetic-123.us-east1.run.app",
                "origin": APP,
                "sec-websocket-protocol": f"trace-studio, {ticket}",
            }
        ),
        url=SimpleNamespace(scheme="wss"),
        accept=AsyncMock(),
        close=AsyncMock(),
        receive=AsyncMock(return_value={"type": "websocket.disconnect", "code": 1000}),
    )
    await endpoint(socket, SESSION, 7)
    socket.accept.assert_awaited_once_with(subprotocol="trace-studio")
    socket.accept.reset_mock()
    await endpoint(socket, SESSION, 7)
    socket.accept.assert_not_awaited()
    socket.close.assert_awaited_once_with(code=4403)


async def test_cloud_launcher_authenticates_only_with_scoped_upgrade_header(
    monkeypatch,
) -> None:
    """The trusted launcher sends no token as terminal data in the cloud profile."""
    websocket = Mock(send=AsyncMock())
    connect = Mock(
        return_value=Mock(
            __aenter__=AsyncMock(return_value=websocket),
            __aexit__=AsyncMock(return_value=None),
        )
    )
    monkeypatch.setattr(launcher, "connect", connect)
    monkeypatch.setattr(launcher, "_exchange", AsyncMock(return_value=True))
    terminal = Mock(start=AsyncMock(), close=AsyncMock())
    config = _config()
    await launcher.run_launcher(config, terminal)
    connect.assert_called_once_with(
        config.relay_url,
        proxy=None,
        ping_interval=None,
        additional_headers={"Authorization": "Bearer ephemeral-launcher"},
    )
    websocket.send.assert_not_awaited()
    terminal.close.assert_awaited_once_with()


@pytest.mark.parametrize("purpose", ["terminal", "dashboard"])
async def test_cloud_upgrade_refuses_expired_or_wrong_purpose_ticket(
    monkeypatch, purpose
) -> None:
    """Ticket scope and expiry are enforced before any cloud browser upgrade."""
    from types import SimpleNamespace

    from starlette.datastructures import Headers

    from scripts.trace_studio_spike import relay as relay_module

    relay = _relay()
    ticket = relay.issue_ticket(purpose)
    if purpose == "terminal":
        monkeypatch.setattr(
            relay_module, "time", SimpleNamespace(monotonic=lambda: float("inf"))
        )
    endpoint = next(
        item.endpoint
        for item in create_relay(relay).routes
        if item.path == "/terminal/{session_id}/{generation}"
    )
    socket = Mock(
        headers=Headers(
            {
                "host": "synthetic-123.us-east1.run.app",
                "origin": APP,
                "sec-websocket-protocol": f"trace-studio, {ticket}",
            }
        ),
        url=SimpleNamespace(scheme="wss"),
        accept=AsyncMock(),
        close=AsyncMock(),
    )
    await endpoint(socket, SESSION, 7)
    socket.accept.assert_not_awaited()
    socket.close.assert_awaited_once_with(code=4403)


@pytest.mark.parametrize(
    "origin,token",
    [
        (APP, "ephemeral-bootstrap"),
        (APP, "wrong"),
        ("https://outside.invalid", "ephemeral-bootstrap"),
    ],
)
def test_synthetic_revoke_requires_scoped_authority_and_ends_generation(
    origin, token
) -> None:
    """Only the trusted fixture controller can revoke its single fixed generation."""
    relay = _relay()
    ticket = relay.issue_ticket("terminal")
    with TestClient(
        create_relay(relay, bootstrap_token="ephemeral-bootstrap"), base_url=RELAY
    ) as client:
        response = client.post(
            "/synthetic-revoke",
            headers={"origin": origin, "x-trace-studio-bootstrap": token},
        )
        authorized = origin == APP and token == "ephemeral-bootstrap"
        assert response.status_code == (200 if authorized else 403)
        assert relay.current(relay.binding) is not authorized
        assert relay.consume_ticket(ticket, "terminal", relay.binding) is not authorized
        if authorized:
            assert (
                client.post(
                    "/synthetic-tickets",
                    headers={
                        "origin": APP,
                        "x-trace-studio-bootstrap": "ephemeral-bootstrap",
                    },
                ).status_code
                == 403
            )


@pytest.mark.parametrize("event", ["ready", "revoke", "disconnect"])
async def test_synthetic_issuer_waits_for_ready_or_end(monkeypatch, event) -> None:
    """Readiness waits on events and never mints before trusted launch or after end."""
    from fastapi import HTTPException
    from starlette.datastructures import Headers

    relay = _relay(ready=False)
    waiting = asyncio.Event()
    disconnected = asyncio.Event()
    original_wait = relay.launcher_connected.wait

    async def ready_wait() -> None:
        """Expose the pending readiness wait without sampling application state."""
        waiting.set()
        await original_wait()

    async def receive() -> dict:
        """Deliver only a browser disconnection event to the synthetic request."""
        await disconnected.wait()
        return {"type": "http.disconnect"}

    monkeypatch.setattr(relay.launcher_connected, "wait", ready_wait)
    mint = Mock(wraps=relay.issue_ticket)
    monkeypatch.setattr(relay, "issue_ticket", mint)
    request = Mock(
        headers=Headers(
            {"origin": APP, "x-trace-studio-bootstrap": "ephemeral-bootstrap"}
        ),
        receive=receive,
    )
    app = create_relay(relay, bootstrap_token="ephemeral-bootstrap")
    endpoint = next(
        item.endpoint for item in app.routes if item.path == "/synthetic-tickets"
    )
    issuing = asyncio.create_task(endpoint(request))
    try:
        async with asyncio.timeout(0.2):
            await waiting.wait()
        mint.assert_not_called()
        if event == "ready":
            relay.launcher_connected.set()
            assert (await issuing)["terminal_auth"] == "subprotocol"
            assert mint.call_count == 2
        else:
            if event == "revoke":
                await relay.revoke()
            else:
                disconnected.set()
            with pytest.raises(HTTPException):
                async with asyncio.timeout(0.2):
                    await issuing
            mint.assert_not_called()
    finally:
        issuing.cancel()
        await asyncio.gather(issuing, return_exceptions=True)


async def test_cloud_dashboard_startup_graph_route_is_exact() -> None:
    """The pinned dashboard's graph read is allowed without opening other routes."""
    bridge = AsyncMock(return_value={"status": 200, "headers": {}, "body": ""})
    config = _config(dashboard_request=bridge)
    request = {"id": "graph", "method": "GET", "path": "/api/graph", "headers": {}}
    assert (await launcher.dispatch_dashboard_request(config, request))["status"] == 200
    bridge.assert_awaited_once()
    for path in ("/api/graph?target=foreign", "/api/graph/", "/api/graph/../secret"):
        assert (
            await launcher.dispatch_dashboard_request(config, {**request, "path": path})
        )["status"] == 400
    bridge.assert_awaited_once()
