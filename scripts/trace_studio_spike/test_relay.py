"""Local trace relay authorization and generation lifetime checks."""

from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocket, WebSocketDisconnect

from scripts.trace_studio_spike import relay as relay_module
from scripts.trace_studio_spike.launcher import PtySession
from scripts.trace_studio_spike.relay import (
    TICKET_SECONDS,
    Binding,
    LocalRelay,
    create_page_app,
    create_relay,
)

APP_ORIGIN = "http://localhost:9091"
RELAY_ORIGIN = "http://localhost:9092"
SESSION_ID = "local-session"
GENERATION = 1
SESSION_PATH = f"/{SESSION_ID}/{GENERATION}"
TERMINAL = f"/terminal{SESSION_PATH}"
LAUNCHER = f"/launcher{SESSION_PATH}"
COOKIE = f"/dashboard-cookie{SESSION_PATH}"
LAUNCHER_TOKEN = "synthetic-launcher-token"
APP_HEADERS = {"origin": APP_ORIGIN}


def test_relay_rejects_a_hosted_origin() -> None:
    """The spike cannot be configured with a public browser origin."""
    binding = Binding("synthetic-owner", SESSION_ID, GENERATION)
    with pytest.raises(ValueError, match="loopback"):
        LocalRelay(binding, "https://outside.invalid", RELAY_ORIGIN, LAUNCHER_TOKEN)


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
        TestClient(create_page_app(relay), base_url=APP_ORIGIN) as page,
        TestClient(create_relay(relay), base_url=RELAY_ORIGIN) as client,
    ):
        yield relay, page, client


def _tickets(page: TestClient) -> dict[str, str]:
    """Get fresh, purpose-specific tickets from the disposable browser app."""
    issued = page.post("/tickets", headers=APP_HEADERS)
    assert issued.is_success
    return issued.json()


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
        client.portal.call(relay.launcher_connected.wait)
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
    cookie = first.headers["set-cookie"].lower()
    assert "httponly" in cookie and "secure" in cookie and "samesite=" in cookie
    assert f"path=/dashboard{SESSION_PATH}" in cookie
    assert "domain=" not in cookie

    replay = client.post(COOKIE, headers=APP_HEADERS, json={"ticket": ticket})
    assert replay.status_code == 403
    assert "set-cookie" not in replay.headers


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
        client.portal.call(relay.launcher_connected.wait)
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
        client.portal.call(relay.browser_connected.wait)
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
        client.portal.call(relay.launcher_connected.wait)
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
