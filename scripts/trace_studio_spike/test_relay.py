"""Local trace relay origin, host and asset checks."""

import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Literal, cast
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.testclient import TestClient

from scripts.trace_studio_spike.browser_origins import validate_browser_origin
from scripts.trace_studio_spike.dashboard_fixture import create_dashboard
from scripts.trace_studio_spike.launcher import PtySession
from scripts.trace_studio_spike.relay import (
    Binding,
    LocalRelay,
    create_page_app,
    create_relay,
)
from scripts.trace_studio_spike.relay_test_fixtures import (
    APP_ORIGIN,
    BOOTSTRAP_HEADERS,
    BOOTSTRAP_TOKEN,
    COOKIE,
    GENERATION,
    LAUNCHER_TOKEN,
    RELAY_HOST,
    RELAY_ORIGIN,
    SESSION_ID,
    SESSION_PATH,
)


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
