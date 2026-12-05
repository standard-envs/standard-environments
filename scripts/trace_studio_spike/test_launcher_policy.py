"""Check launcher request policy with mocked transports only."""

import asyncio
from unittest.mock import AsyncMock, Mock

import pytest
from websockets.datastructures import Headers
from websockets.exceptions import InvalidStatus
from websockets.http11 import Response

from scripts.trace_studio_spike import launcher


def _config() -> launcher.LauncherConfig:
    """Build one fixed synthetic launcher configuration."""
    return launcher.LauncherConfig(
        relay_url="ws://127.0.0.1:9092/launcher/synthetic/1",
        token="synthetic",
        dashboard_origin="http://localhost:9093",
        relay_origin="http://relay.synthetic.localhost:9092",
    )


@pytest.mark.parametrize(
    "target",
    [
        "/api?path=C%3A%5Cnotes&line=%0A&raw=%252F",
        "/api?path=../notes&next=%2F%2Foutside.invalid",
    ],
)
def test_dashboard_query_remains_encoded(target: str) -> None:
    """Query values do not become path policy or change before forwarding."""
    assert launcher._dashboard_path(target) == target


@pytest.mark.parametrize(
    "target",
    ["/safe%3F/../secret", "/safe%253F/%252e%252e/secret", "/\tapi", "/api?x=\n"],
)
def test_dashboard_path_decodes_before_segment_checks(target: str) -> None:
    """Encoded delimiters cannot hide traversal and raw controls stay refused."""
    with pytest.raises(ValueError, match="invalid dashboard path"):
        launcher._dashboard_path(target)


@pytest.mark.parametrize("status", [403, 401])
def test_launcher_handshake_refusal_closes_terminal(monkeypatch, status: int) -> None:
    """An HTTP 403 ends normally while unrelated handshake failures propagate."""
    error = InvalidStatus(Response(status, "Synthetic refusal", Headers()))
    connection = Mock(
        __aenter__=AsyncMock(side_effect=error),
        __aexit__=AsyncMock(return_value=None),
    )
    connect = Mock(return_value=connection)
    monkeypatch.setattr(launcher, "connect", connect)
    terminal = Mock(start=AsyncMock(), close=AsyncMock())
    if status == 403:
        asyncio.run(launcher.run_launcher(_config(), terminal))
    else:
        with pytest.raises(InvalidStatus) as failure:
            asyncio.run(launcher.run_launcher(_config(), terminal))
        assert failure.value is error
    connect.assert_called_once()
    terminal.close.assert_awaited_once_with()


def test_upstream_write_failure_is_explicitly_unconfirmed(monkeypatch) -> None:
    """Losing the upstream response cannot imply a mutating request was refused."""
    connection = Mock()
    connection.getresponse.side_effect = OSError("synthetic transport loss")
    connect = Mock(return_value=connection)
    monkeypatch.setattr(launcher.http.client, "HTTPConnection", connect)

    result = launcher._dashboard_request(
        _config(),
        {
            "id": "synthetic-request",
            "method": "POST",
            "path": "/api/reviews",
            "headers": {"origin": "http://relay.synthetic.localhost:9092"},
        },
    )

    assert result["status"] == 502
    assert result["error"] == "write_outcome_unknown"
    connection.request.assert_called_once()
    connection.close.assert_called_once_with()


def test_launcher_retries_transport_failure_without_replaying_commands(
    monkeypatch,
) -> None:
    """A failed connection backs off once and then starts a fresh exchange."""
    websocket = Mock(send=AsyncMock())
    failed = Mock(
        __aenter__=AsyncMock(side_effect=OSError("synthetic refusal")),
        __aexit__=AsyncMock(return_value=None),
    )
    connected = Mock(
        __aenter__=AsyncMock(return_value=websocket),
        __aexit__=AsyncMock(return_value=None),
    )
    connect = Mock(side_effect=[failed, connected])
    exchange = AsyncMock(return_value=True)
    sleep = AsyncMock()
    terminal = Mock(start=AsyncMock(), close=AsyncMock())
    monkeypatch.setattr(launcher, "connect", connect)
    monkeypatch.setattr(launcher, "_exchange", exchange)
    monkeypatch.setattr(launcher.asyncio, "sleep", sleep)

    asyncio.run(launcher.run_launcher(_config(), terminal))

    assert connect.call_count == 2
    sleep.assert_awaited_once_with(0.1)
    websocket.send.assert_awaited_once_with("synthetic")
    exchange.assert_awaited_once()
    terminal.close.assert_awaited_once_with()
