"""Browser terminal websocket validation and command forwarding."""

import asyncio
import json
from unittest.mock import AsyncMock, Mock, call

import pytest
from starlette.datastructures import Headers
from starlette.routing import WebSocketRoute
from starlette.websockets import WebSocket, WebSocketDisconnect

from scripts.trace_studio_spike.relay import Binding, LocalRelay, create_relay
from scripts.trace_studio_spike.relay_test_fixtures import (
    APP_HEADERS,
    APP_ORIGIN,
    GENERATION,
    LAUNCHER,
    LAUNCHER_TOKEN,
    RELAY_HOST,
    RELAY_ORIGIN,
    SESSION_ID,
    TERMINAL,
    _receive_json,
    _receive_text,
    _tickets,
    _wait_connected,
)


def test_terminal_forwards_sanitized_resize_and_fixed_refresh(monkeypatch) -> None:
    """Forward accepted resize dimensions and discard caller-controlled fields."""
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
                "text": json.dumps(
                    {"type": "resize", "cols": 120, "rows": 40, "data": "discarded"}
                ),
            },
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

    forward.assert_has_awaits(
        [
            call({"type": "resize", "cols": 120, "rows": 40}),
            call({"type": "refresh"}),
        ]
    )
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

    with client.websocket_connect(
        LAUNCHER, headers={"host": "127.0.0.1:9092"}
    ) as launcher:
        launcher.send_text(LAUNCHER_TOKEN)
        assert client.portal is not None
        client.portal.call(_wait_connected, relay.launcher_connected)
        with client.websocket_connect(TERMINAL, headers=APP_HEADERS) as browser:
            browser.send_text(ticket)
            browser.send_json({"type": "input", "data": "synthetic-keystroke"})
            assert client.portal.call(_receive_json, launcher) == {
                "type": "input",
                "data": "synthetic-keystroke",
            }


@pytest.mark.parametrize("dimension", ["cols", "rows"])
def test_terminal_rejects_size_outside_pty_range(
    studio, monkeypatch, dimension: str
) -> None:
    """An invalid resize never reaches the launcher or breaks its attachment."""
    relay, page, client = studio
    forward = AsyncMock(side_effect=ValueError("size outside PTY range"))
    monkeypatch.setattr(relay, "_send", forward)
    with client.websocket_connect(
        LAUNCHER, headers={"host": "127.0.0.1:9092"}
    ) as launcher:
        launcher.send_text(LAUNCHER_TOKEN)
        assert client.portal is not None
        client.portal.call(_wait_connected, relay.launcher_connected)
        with client.websocket_connect(TERMINAL, headers=APP_HEADERS) as browser:
            browser.send_text(_tickets(page)["terminal_ticket"])
            size = {"cols": 80, "rows": 24}
            size[dimension] = 1 << 16
            browser.send_json({"type": "resize", **size})
            with pytest.raises(WebSocketDisconnect) as rejected:
                client.portal.call(_receive_text, browser)
            assert rejected.value.code == 4403
        forward.assert_not_awaited()
        assert relay.launcher_connected.is_set()
