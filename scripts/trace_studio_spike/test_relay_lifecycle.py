"""Local relay revocation and pending-request cleanup."""

import asyncio
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import HTTPException
from starlette.datastructures import Headers
from starlette.routing import WebSocketRoute
from starlette.websockets import WebSocket

from scripts.trace_studio_spike.relay import Binding, LocalRelay, create_relay
from scripts.trace_studio_spike.relay_test_fixtures import (
    APP_HEADERS,
    APP_ORIGIN,
    COOKIE,
    GENERATION,
    LAUNCHER,
    LAUNCHER_TOKEN,
    RELAY_HOST,
    RELAY_ORIGIN,
    SESSION_ID,
    SESSION_PATH,
    TERMINAL,
    _receive_json,
    _tickets,
    _wait_connected,
)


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
    with client.websocket_connect(
        LAUNCHER, headers={"host": "127.0.0.1:9092"}
    ) as launcher:
        launcher.send_text(LAUNCHER_TOKEN)
        assert client.portal is not None
        client.portal.call(_wait_connected, relay.launcher_connected)
        with client.websocket_connect(TERMINAL, headers=APP_HEADERS) as browser:
            browser.send_text(tickets["terminal_ticket"])
            browser.send_json({"type": "input", "data": "paired"})
            assert client.portal.call(_receive_json, launcher)["data"] == "paired"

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
    socket.headers = Headers(
        {"host": "127.0.0.1:9092"}
        if endpoint == "launcher"
        else {**APP_HEADERS, "host": RELAY_HOST}
    )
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
    socket.headers = Headers(
        {"host": "127.0.0.1:9092"}
        if endpoint == "launcher"
        else {**APP_HEADERS, "host": RELAY_HOST}
    )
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
