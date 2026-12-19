"""Unit tests for bounded WorkOS HTTP calls and WorkOS invitations client."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from ge_api.services.workos_http import WorkOSUnavailable, workos_request
from ge_api.services.workos_invitations import (
    Invitation,
    InvitationRefused,
    InvitationsUnavailable,
    WorkOSInvitations,
)


def _invite_payload(
    invitation_id: str = "invitation_01ABC",
    *,
    email: str = "invitee@example.com",
    state: str = "pending",
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a WorkOS invitation JSON payload matching Staging responses."""
    payload: dict[str, Any] = {
        "id": invitation_id,
        "email": email,
        "state": state,
        "expires_at": "2026-12-10T00:00:00Z",
        "created_at": "2026-12-03T00:00:00Z",
        "token": "sensitive-token-should-be-ignored",
        "accept_invitation_url": "https://example.com/accept?token=sensitive",
    }
    if extra:
        payload.update(extra)
    return payload


@pytest.mark.anyio
async def test_workos_request_bounds_body_disables_redirects_and_maps_errors() -> None:
    """workos_request sends bearer auth, rejects oversized bodies, and maps HTTP."""
    seen: list[tuple[str, str, str, str | None, bytes]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        """Record outbound request attributes and simulate responses."""
        seen.append(
            (
                request.method,
                str(request.url),
                request.headers["authorization"],
                request.headers.get("content-type"),
                request.content,
            )
        )
        if request.url.path == "/ok":
            return httpx.Response(200, json={"ok": True})
        if request.url.path == "/redirect":
            return httpx.Response(302, headers={"Location": "https://other.test/"})
        if request.url.path == "/huge":
            return httpx.Response(200, content=b"x" * 1_000_001)
        raise httpx.ConnectError("network down", request=request)

    transport = httpx.MockTransport(handler)
    status, body = await workos_request(
        "synth-workos-key",
        transport,
        "POST",
        "https://api.workos.test/ok",
        json={"email": "a@example.com"},
        params={"limit": "10"},
    )
    assert status == 200
    assert json.loads(body) == {"ok": True}
    assert seen[0][0] == "POST"
    assert seen[0][1] == "https://api.workos.test/ok?limit=10"
    assert seen[0][2] == "Bearer synth-workos-key"
    assert json.loads(seen[0][4]) == {"email": "a@example.com"}

    redirect_status, redirect_body = await workos_request(
        "synth-workos-key",
        transport,
        "GET",
        "https://api.workos.test/redirect",
    )
    assert redirect_status == 302
    assert redirect_body == b""

    with pytest.raises(WorkOSUnavailable, match="exceeds size limit"):
        await workos_request(
            "synth-workos-key",
            transport,
            "GET",
            "https://api.workos.test/huge",
        )

    with pytest.raises(WorkOSUnavailable, match="did not answer"):
        await workos_request(
            "synth-workos-key",
            transport,
            "GET",
            "https://api.workos.test/down",
        )


def test_invitations_client_requires_non_empty_api_key() -> None:
    """WorkOSInvitations rejects empty API keys before issuing requests."""
    with pytest.raises(ValueError, match="API key is required"):
        WorkOSInvitations("")


@pytest.mark.anyio
async def test_invitations_send_resend_and_revoke_round_trip() -> None:
    """send, resend, and revoke hit exact endpoints and strip sensitive fields."""
    calls: list[tuple[str, str, bytes]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        """Respond with synthetic invitations keyed by path."""
        calls.append((request.method, str(request.url), request.content))
        if request.url.path == "/user_management/invitations":
            return httpx.Response(201, json=_invite_payload("invitation_01SEND"))
        if request.url.path == "/user_management/invitations/invitation_01RES/resend":
            return httpx.Response(200, json=_invite_payload("invitation_01RES"))
        if request.url.path == "/user_management/invitations/invitation_01REV/revoke":
            return httpx.Response(
                200, json=_invite_payload("invitation_01REV", state="revoked")
            )
        raise AssertionError(f"unexpected path: {request.url.path}")

    client = WorkOSInvitations(
        "synth-workos-key", transport=httpx.MockTransport(handler)
    )
    sent = await client.send("person@example.com")
    resent = await client.resend("invitation_01RES")
    revoked = await client.revoke("invitation_01REV")

    assert sent == Invitation(
        id="invitation_01SEND",
        email="invitee@example.com",
        state="pending",
        expires_at=datetime(2026, 12, 10, 0, 0, tzinfo=UTC),
        created_at=datetime(2026, 12, 3, 0, 0, tzinfo=UTC),
    )
    assert not hasattr(sent, "token")
    assert not hasattr(sent, "accept_invitation_url")
    assert resent.id == "invitation_01RES"
    assert revoked.state == "revoked"
    assert calls == [
        (
            "POST",
            "https://api.workos.com/user_management/invitations",
            b'{"email":"person@example.com"}',
        ),
        (
            "POST",
            "https://api.workos.com/user_management/invitations/invitation_01RES/resend",
            b"",
        ),
        (
            "POST",
            "https://api.workos.com/user_management/invitations/invitation_01REV/revoke",
            b"",
        ),
    ]


@pytest.mark.anyio
async def test_invitations_pending_paginates_and_filters() -> None:
    """pending follows `after` cursors and drops non-pending rows."""
    seen_queries: list[dict[str, str]] = []

    def paged_handler(request: httpx.Request) -> httpx.Response:
        """Serve two pages mixing pending and non-pending invitation states."""
        seen_queries.append(dict(request.url.params))
        after = request.url.params.get("after")
        if after is None:
            return httpx.Response(
                200,
                json={
                    "data": [
                        _invite_payload("invitation_01P1", state="pending"),
                        _invite_payload("invitation_01A1", state="accepted"),
                    ],
                    "list_metadata": {"after": "cursor_2"},
                },
            )
        return httpx.Response(
            200,
            json={
                "data": [
                    _invite_payload("invitation_01E1", state="expired"),
                    _invite_payload("invitation_01P2", state="pending"),
                ],
                "list_metadata": {"after": ""},
            },
        )

    client = WorkOSInvitations(
        "synth-workos-key", transport=httpx.MockTransport(paged_handler)
    )
    pending = await client.pending()
    assert [item.id for item in pending] == ["invitation_01P1", "invitation_01P2"]
    assert seen_queries == [{"limit": "100"}, {"limit": "100", "after": "cursor_2"}]

    bad_list_client = WorkOSInvitations(
        "synth-workos-key",
        transport=httpx.MockTransport(
            lambda _req: httpx.Response(200, json={"data": "not-a-list"})
        ),
    )
    with pytest.raises(InvitationsUnavailable, match="unreadable invitation list"):
        await bad_list_client.pending()


@pytest.mark.anyio
async def test_pending_follows_every_page_past_ten() -> None:
    """A list longer than ten pages is read to its last page."""
    pages = 12

    def handler(request: httpx.Request) -> httpx.Response:
        """Serve page n with one pending row and a cursor to page n + 1."""
        page = int(request.url.params.get("after", "page_1").removeprefix("page_"))
        after = f"page_{page + 1}" if page < pages else ""
        return httpx.Response(
            200,
            json={
                "data": [_invite_payload(f"invitation_01P{page}")],
                "list_metadata": {"after": after},
            },
        )

    client = WorkOSInvitations(
        "synth-workos-key", transport=httpx.MockTransport(handler)
    )
    pending = await client.pending()
    assert [item.id for item in pending] == [
        f"invitation_01P{page}" for page in range(1, pages + 1)
    ]


@pytest.mark.anyio
async def test_a_257_character_invitation_id_reaches_workos() -> None:
    """An id longer than 256 characters is listed as pending and sent on revoke."""
    long_id = "invitation_" + "A" * 246
    assert len(long_id) == 257
    paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        """List the long id as pending and echo it back as revoked."""
        paths.append(request.url.path)
        if request.method == "GET":
            return httpx.Response(200, json={"data": [_invite_payload(long_id)]})
        return httpx.Response(200, json=_invite_payload(long_id, state="revoked"))

    client = WorkOSInvitations(
        "synth-workos-key", transport=httpx.MockTransport(handler)
    )
    assert [item.id for item in await client.pending()] == [long_id]
    revoked = await client.revoke(long_id)
    assert revoked.id == long_id
    assert paths[-1] == f"/user_management/invitations/{long_id}/revoke"


@pytest.mark.anyio
async def test_invitations_rejects_malformed_invitation_ids_before_network() -> None:
    """Malformed invitation IDs refuse locally with zero I/O."""
    called = False

    def spy_handler(_request: httpx.Request) -> httpx.Response:
        """Fail if an invalid invitation id still triggers network I/O."""
        nonlocal called
        called = True
        return httpx.Response(200, json={})

    guard_client = WorkOSInvitations(
        "synth-workos-key", transport=httpx.MockTransport(spy_handler)
    )
    for bad_id in ("../escape", "invitation_", "not_an_invite"):
        with pytest.raises(InvitationRefused, match="not a WorkOS invitation id"):
            await guard_client.revoke(bad_id)
    assert not called


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("email_case", "expected_exc", "expected_match"),
    [
        ("transport@example.com", InvitationsUnavailable, "did not answer"),
        ("unauth@example.com", InvitationsUnavailable, "did not accept GE's API key"),
        (
            "forbidden@example.com",
            InvitationsUnavailable,
            "did not accept GE's API key",
        ),
        ("server@example.com", InvitationsUnavailable, "HTTP 502"),
        ("redirect@example.com", InvitationsUnavailable, "HTTP 307"),
        ("errors-array@example.com", InvitationRefused, "Email already invited"),
        ("message@example.com", InvitationRefused, "Invalid email domain"),
        ("fallback@example.com", InvitationRefused, r"WorkOS refused \(HTTP 404\)"),
        ("bad-shape@example.com", InvitationsUnavailable, "unreadable invitation"),
    ],
)
async def test_invitations_maps_http_transport_and_schema_failures(
    email_case: str, expected_exc: type[Exception], expected_match: str
) -> None:
    """Transport, auth, server, redirect, malformed JSON, and 4xx errors map."""

    def error_handler(request: httpx.Request) -> httpx.Response:
        """Serve HTTP and JSON failure variants selected by email local-part."""
        body = json.loads(request.content or b"{}")
        kind = body.get("email", "").split("@", 1)[0]
        if kind == "transport":
            raise httpx.ReadTimeout("slow", request=request)
        if kind == "unauth":
            return httpx.Response(401, json={"message": "bad key"})
        if kind == "forbidden":
            return httpx.Response(403, json={"message": "forbidden"})
        if kind == "server":
            return httpx.Response(502, content=b"bad gateway")
        if kind == "redirect":
            return httpx.Response(307, headers={"Location": "https://other.test/"})
        if kind == "errors-array":
            return httpx.Response(
                422,
                json={"errors": [{"message": "Email already invited"}]},
            )
        if kind == "message":
            return httpx.Response(
                400,
                json={"errors": [{"message": ""}], "message": "Invalid email domain"},
            )
        if kind == "fallback":
            return httpx.Response(404, content=b"[]")
        if kind == "bad-shape":
            return httpx.Response(200, json={"id": "invitation_01", "state": "other"})
        raise AssertionError(f"unexpected case: {kind}")

    client = WorkOSInvitations(
        "synth-workos-key", transport=httpx.MockTransport(error_handler)
    )
    with pytest.raises(expected_exc, match=expected_match):
        await client.send(email_case)
