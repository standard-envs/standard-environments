"""Dashboard cookie authorization and launcher request forwarding."""

import base64
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from starlette.websockets import WebSocket

from scripts.trace_studio_spike import relay as relay_module
from scripts.trace_studio_spike.relay_test_fixtures import (
    APP_ORIGIN,
    GENERATION,
    RELAY_ORIGIN,
    SESSION_ID,
    SESSION_PATH,
    _dashboard_cookie,
)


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
