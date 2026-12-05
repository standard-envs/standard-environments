"""Check native admission and dashboard dispatch without network services."""

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import HTTPException, Request
from starlette.datastructures import Headers
from starlette.routing import WebSocketRoute
from starlette.websockets import WebSocket

from scripts.trace_studio_spike import relay as relay_module
from scripts.trace_studio_spike.relay import Binding, LocalRelay, create_relay


def _relay(port: int = 9092) -> LocalRelay:
    """Create one synthetic generation with canonical configured origins."""
    return LocalRelay(
        Binding("synthetic-owner", "synthetic", 1),
        "http://app.synthetic.localhost:9091",
        f"http://relay.synthetic.localhost:{port}",
        "synthetic-token",
    )


@pytest.mark.parametrize(
    ("port", "headers", "accepted"),
    [
        (9092, [("host", "127.0.0.1:9092")], True),
        (80, [("host", "127.0.0.1")], True),
        (80, [("host", "127.0.0.1:80")], False),
        (9092, [("host", "relay.synthetic.localhost:9092")], False),
        (9092, [("host", "127.0.0.1:9092"), ("origin", "")], False),
        (9092, [("host", "127.0.0.1:9092"), ("origin", "null")], False),
        pytest.param(
            9092,
            [("host", "127.0.0.1:9092"), ("origin", "http://example.invalid")],
            False,
            id="nonempty-origin-on-native-authority",
        ),
        (9092, [("host", "127.0.0.1:9092"), ("host", "127.0.0.1:9092")], False),
    ],
)
def test_native_launcher_admission_precedes_upgrade(port, headers, accepted) -> None:
    """Only the native client's canonical numeric authority reaches accept."""
    relay = _relay(port)
    endpoint = next(
        route.endpoint
        for route in create_relay(relay).routes
        if isinstance(route, WebSocketRoute) and route.path.startswith("/launcher/")
    )
    socket = Mock(
        spec=WebSocket,
        headers=Headers(raw=[(key.encode(), value.encode()) for key, value in headers]),
    )
    socket.accept = AsyncMock(side_effect=RuntimeError("synthetic accepted boundary"))
    socket.close = AsyncMock()
    if accepted:
        with pytest.raises(RuntimeError, match="accepted boundary"):
            asyncio.run(endpoint(socket, "synthetic", 1))
        socket.accept.assert_awaited_once_with()
    else:
        asyncio.run(endpoint(socket, "synthetic", 1))
        socket.accept.assert_not_awaited()
        socket.close.assert_awaited_once_with(code=4403)
    socket.receive.assert_not_called()


def test_cookie_expiry_is_checked_after_waiting_for_dispatch_lock(monkeypatch) -> None:
    """An expired queued write never reaches a launcher after the lock opens."""
    relay = _relay()
    transport = Mock(spec=WebSocket, send_json=AsyncMock())
    relay._launcher = transport
    clock = Mock(return_value=10.0)
    monkeypatch.setattr(relay_module, "time", SimpleNamespace(monotonic=clock))

    async def scenario() -> None:
        """Advance the mocked clock only after the request queues its send."""
        queued = asyncio.Event()
        original_send = relay._send

        async def send(message: dict) -> None:
            """Publish the queue event before entering the real locked send."""
            queued.set()
            await original_send(message)

        monkeypatch.setattr(relay, "_send", send)
        await relay._launcher_send.acquire()
        request = asyncio.create_task(
            relay.dashboard({"method": "POST"}, relay.binding, expires=20.0)
        )
        request.add_done_callback(lambda _request: queued.set())
        try:
            await queued.wait()
            clock.return_value = 21.0
            relay._launcher_send.release()
            with pytest.raises(HTTPException) as failure:
                await request
            assert failure.value.status_code == 403
            assert failure.value.detail == "Dashboard authorization required"
            transport.send_json.assert_not_awaited()
            assert relay._pending == {}
        finally:
            if relay._launcher_send.locked():
                relay._launcher_send.release()
            request.cancel()
            await asyncio.gather(request, return_exceptions=True)

    asyncio.run(scenario())


def test_cookie_timeout_before_dispatch_refuses_without_uncertain_write() -> None:
    """An authorization timeout while queued cannot imply a write was sent."""
    relay = _relay()
    transport = Mock(spec=WebSocket, send_json=AsyncMock())
    relay._launcher = transport

    async def scenario() -> None:
        """Keep dispatch blocked until the request's one-shot deadline expires."""
        async with relay._launcher_send:
            with pytest.raises(HTTPException) as error:
                await relay.dashboard(
                    {"method": "POST"}, relay.binding, expires=time.monotonic() + 0.01
                )
        assert error.value.status_code == 403
        assert error.value.detail == "Dashboard authorization required"
        transport.send_json.assert_not_awaited()
        assert relay._pending == {}

    asyncio.run(scenario())


def test_absent_launcher_write_is_definitely_unavailable() -> None:
    """A POST with no launcher remains a definite pre-dispatch failure."""
    relay = _relay()

    async def scenario() -> None:
        """Refuse the write before sending it to an absent launcher."""
        with pytest.raises(HTTPException) as error:
            await relay.dashboard({"method": "POST"}, relay.binding)
        assert error.value.status_code == 503
        assert error.value.detail == "Launcher unavailable"
        assert relay._pending == {}

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "failure", ["send", "disconnect", "timeout", "upstream", "revoked_confirmation"]
)
def test_dispatched_write_failure_has_unknown_outcome(failure: str) -> None:
    """Unconfirmed writes stop once with an explicit warning against retries."""
    relay = _relay()

    async def send(message: dict) -> None:
        """Model failures after the relay starts its single launcher send."""
        if failure == "send":
            raise RuntimeError("synthetic partial send")
        if failure == "disconnect":
            relay._fail_pending()
        if failure == "upstream":
            relay._pending[message["id"]].set_result({"error": "write_outcome_unknown"})
        if failure == "revoked_confirmation":
            relay._pending[message["id"]].set_result(
                {"status": 200, "headers": {}, "body": ""}
            )
            await relay.revoke()

    transport = Mock(spec=WebSocket, send_json=AsyncMock(side_effect=send))
    relay._launcher = transport

    async def scenario() -> None:
        """Bound only the timeout case with a short one-shot request deadline."""
        with pytest.raises(HTTPException) as error:
            await relay.dashboard(
                {"method": "POST"}, relay.binding, expires=time.monotonic() + 0.01
            )
        assert error.value.status_code == 502
        assert error.value.detail == "Dashboard write outcome unknown. Do not retry."
        transport.send_json.assert_awaited_once()
        assert relay._pending == {}

    asyncio.run(scenario())


@pytest.mark.parametrize("method", ["GET", "POST"])
@pytest.mark.parametrize("malformed", [False, True])
def test_dashboard_response_errors_preserve_known_upstream_status(
    method, malformed
) -> None:
    """A malformed write response is uncertain while valid upstream errors survive."""
    relay = _relay()
    relay._cookies["synthetic-cookie"] = relay_module._Authority(
        relay.binding, "dashboard", time.monotonic() + 300
    )

    async def reply(message: dict) -> None:
        """Resolve one correlated request with known or malformed upstream metadata."""
        relay._pending[message["id"]].set_result(
            {"status": "unknown" if malformed else 502, "headers": {}, "body": ""}
        )

    relay._launcher = Mock(spec=WebSocket, send_json=AsyncMock(side_effect=reply))
    request = Mock(
        spec=Request,
        method=method,
        cookies={"trace_dashboard": "synthetic-cookie"},
        headers=Headers({"origin": relay.relay_origin}),
        url=SimpleNamespace(query=""),
        body=AsyncMock(return_value=b"{}"),
    )
    endpoint = next(
        route.endpoint
        for route in create_relay(relay).routes
        if route.path.startswith("/dashboard/")
    )
    if malformed:
        with pytest.raises(HTTPException) as error:
            asyncio.run(endpoint(request, "synthetic", 1, "api/reviews"))
        assert error.value.status_code == 502
        assert error.value.detail == (
            "Dashboard write outcome unknown. Do not retry."
            if method == "POST"
            else "Invalid dashboard response"
        )
    else:
        response = asyncio.run(endpoint(request, "synthetic", 1, "api/reviews"))
        assert response.status_code == 502
        assert response.body == b""
    relay._launcher.send_json.assert_awaited_once()
