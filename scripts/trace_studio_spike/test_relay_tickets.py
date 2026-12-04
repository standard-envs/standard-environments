"""Local relay ticket purpose, lifetime and generation fencing."""

from http.cookies import SimpleCookie
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from starlette.websockets import WebSocketDisconnect

from scripts.trace_studio_spike import relay as relay_module
from scripts.trace_studio_spike.relay import (
    COOKIE_NAME,
    COOKIE_SECONDS,
    TICKET_SECONDS,
    Binding,
)
from scripts.trace_studio_spike.relay_test_fixtures import (
    APP_HEADERS,
    BOOTSTRAP_HEADERS,
    COOKIE,
    GENERATION,
    RELAY_ORIGIN,
    SESSION_ID,
    SESSION_PATH,
    TERMINAL,
    _receive_text,
    _tickets,
    _wait_connected,
)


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
                client.portal.call(_receive_text, browser)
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
