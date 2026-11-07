"""People: the owner lists accounts and moves friends between contributor and dev."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
import sqlalchemy as sa

from ge_api.db.tables.identity import (
    Contributor,
    Identity,
    IdentityDeletion,
    IdentityEventCursor,
    User,
)
from ge_api.deps import get_session
from ge_api.services.identity import DatabasePrincipalRepository
from ge_api.services.workos_invitations import WorkOSInvitations
from ge_api.settings import get_api_settings
from ge_api.testing import as_user
from ge_core.adapters.oidc_identity import workos_provider
from ge_core.ports.identity import Role

OWNER = "dev-admin"


async def _role(session, user_id: str) -> Role:
    return await session.scalar(sa.select(User.role).where(User.user_id == user_id))


async def test_owner_lists_every_account_with_its_role(client, users) -> None:
    response = await client.get("/admin/people", headers=as_user(OWNER))

    assert response.status_code == 200
    roles = {person["user_id"]: person["role"] for person in response.json()["people"]}
    assert roles == {
        "dev-contributor": "contributor",
        "dev-reviewer": "contributor",
        "dev-lab": "lab",
        "dev-dev": "dev",
        "dev-admin": "admin",
    }


async def test_people_says_which_accounts_have_a_sign_in_identity(
    client, session, users
) -> None:
    """People reports which accounts a provider identity maps to."""
    session.add(Identity(provider="workos:test", subject="user_dev", user_id="dev-dev"))
    await session.flush()

    listed = await client.get("/admin/people", headers=as_user(OWNER))
    changed = await client.put(
        "/admin/people/dev-dev/role",
        json={"role": "contributor"},
        headers=as_user(OWNER),
    )

    flags = {
        person["user_id"]: person["has_identity"] for person in listed.json()["people"]
    }
    assert flags["dev-dev"] is True
    assert flags["dev-contributor"] is False
    assert changed.json()["has_identity"] is True


async def test_owner_grants_dev_and_the_next_principal_read_is_dev(
    client, session, users
) -> None:
    response = await client.put(
        "/admin/people/dev-reviewer/role", json={"role": "dev"}, headers=as_user(OWNER)
    )

    assert response.status_code == 200
    assert response.json()["role"] == "dev"
    principal = await DatabasePrincipalRepository.locked_principal(
        session, "dev-reviewer"
    )
    assert principal is not None and principal.role is Role.DEV
    assert principal.is_admin and not principal.is_owner
    assert await session.get(Contributor, "dev-reviewer") is not None


async def test_owner_revokes_dev(client, session, users) -> None:
    response = await client.put(
        "/admin/people/dev-dev/role",
        json={"role": "contributor"},
        headers=as_user(OWNER),
    )

    assert response.status_code == 200
    assert await _role(session, "dev-dev") is Role.CONTRIBUTOR


@pytest.mark.parametrize("caller", ["dev-dev", "dev-contributor", "dev-lab"])
async def test_only_the_owner_reaches_people(client, session, users, caller) -> None:
    listed = await client.get("/admin/people", headers=as_user(caller))
    granted = await client.put(
        "/admin/people/dev-contributor/role",
        json={"role": "dev"},
        headers=as_user(caller),
    )

    assert (listed.status_code, granted.status_code) == (403, 403)
    assert await _role(session, "dev-contributor") is Role.CONTRIBUTOR


@pytest.mark.parametrize(
    ("user_id", "role", "kept"),
    [
        ("dev-contributor", "admin", Role.CONTRIBUTOR),
        ("dev-admin", "contributor", Role.ADMIN),
        ("dev-admin", "dev", Role.ADMIN),
        ("dev-lab", "dev", Role.LAB),
        ("dev-contributor", "lab", Role.CONTRIBUTOR),
    ],
)
async def test_people_moves_only_between_contributor_and_dev(
    client, session, users, user_id, role, kept
) -> None:
    response = await client.put(
        f"/admin/people/{user_id}/role", json={"role": role}, headers=as_user(OWNER)
    )

    assert response.status_code == 409
    assert "only between contributor and dev" in response.json()["detail"]
    assert await _role(session, user_id) is kept


async def test_a_deleted_identity_is_refused_with_the_cli_reason(
    client, session, users
) -> None:
    session.add(
        Identity(provider="workos:test", subject="user_gone", user_id="dev-reviewer")
    )
    await session.flush()
    session.add(
        IdentityDeletion(
            provider="workos:test",
            subject="user_gone",
            event_id="event_01",
            deleted_at=datetime.now(UTC),
        )
    )
    await session.flush()

    response = await client.put(
        "/admin/people/dev-reviewer/role", json={"role": "dev"}, headers=as_user(OWNER)
    )

    assert response.status_code == 409
    assert (
        "has a deleted identity and cannot be granted a role"
        in response.json()["detail"]
    )
    assert await _role(session, "dev-reviewer") is Role.CONTRIBUTOR


async def test_an_unknown_account_is_404(client, users) -> None:
    response = await client.put(
        "/admin/people/nobody/role", json={"role": "dev"}, headers=as_user(OWNER)
    )

    assert response.status_code == 404


async def test_deletion_sync_is_absent_without_a_workos_application(
    client, users
) -> None:
    response = await client.get("/admin/people", headers=as_user(OWNER))

    assert response.json()["deletion_sync"] is None


def _with_workos(api_app) -> str:
    services = api_app.state.services
    identity = services.settings.identity.model_copy(
        update={
            "workos_client_id": "client_01TEST",
            "oidc_issuer": "https://api.workos.com/",
        }
    )
    settings = services.settings.model_copy(update={"identity": identity})
    api_app.state.services = replace(services, settings=settings)
    return workos_provider(identity)


@pytest.mark.parametrize(
    ("age", "stale"),
    [(timedelta(minutes=5), False), (timedelta(minutes=16), True), (None, True)],
)
async def test_deletion_sync_is_stale_after_three_missed_intervals(
    api_app, client, session, users, age, stale
) -> None:
    provider = _with_workos(api_app)
    if age is not None:
        session.add(
            IdentityEventCursor(provider=provider, checked_at=datetime.now(UTC) - age)
        )
        await session.flush()

    sync = (await client.get("/admin/people", headers=as_user(OWNER))).json()[
        "deletion_sync"
    ]

    assert sync["interval_seconds"] == 300
    assert sync["stale"] is stale
    assert (sync["checked_at"] is None) is (age is None)


async def test_a_webhook_run_keeps_the_sync_fresh(
    api_app, client, isolated_engine
) -> None:
    """A signed hint's empty catch-up moves `checked_at`, so People says not stale."""
    from workos_webhook_support import EventsApi, deliver, own_sessions, wire_workos

    sessions = own_sessions(isolated_engine)
    wired = wire_workos(api_app, sessions, EventsApi([]))
    old = datetime.now(UTC) - timedelta(minutes=20)
    async with sessions() as seed, seed.begin():
        seed.add(IdentityEventCursor(provider=wired.provider, checked_at=old))

    async def same_database():
        """People reads the database the webhook wrote, not the suite's transaction."""
        async with sessions() as read:
            yield read

    api_app.dependency_overrides[get_session] = same_database

    async def deletion_sync() -> dict:
        """What People tells the owner about the sync, as the page reads it."""
        listed = await client.get("/admin/people", headers=as_user(OWNER))
        return listed.json()["deletion_sync"]

    assert (await deletion_sync())["stale"] is True
    assert (await deliver(client)).status_code == 200
    assert (await deletion_sync())["stale"] is False


# --- invitations: the recorded WorkOS Staging bodies, served by method and path ---

_FIXTURES = Path(__file__).parent / "fixtures" / "workos_invitations"
_INVITE = "invitation_01TESTINVITATION0000000000"
_KEY = "sk_test_synthetic-key-never-shown"


def _recorded(name: str) -> tuple[int, dict]:
    record = json.loads((_FIXTURES / f"{name}.json").read_text())
    return record["status"], record["body"]


def _workos(api_app, routes: dict[tuple[str, str], str]) -> list[httpx.Request]:
    seen: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        status, body = _recorded(routes[(request.method, request.url.path)])
        return httpx.Response(status, json=body)

    api_app.state.workos_invitations = WorkOSInvitations(
        _KEY, transport=httpx.MockTransport(handle)
    )
    return seen


_BASE = "/user_management/invitations"


async def test_owner_sends_an_invitation_and_never_sees_its_link(
    api_app, client, users
) -> None:
    seen = _workos(api_app, {("POST", _BASE): "send"})

    response = await client.post(
        "/admin/people/invitations",
        json={"email": " friend@example.com "},
        headers=as_user(OWNER),
    )

    assert response.status_code == 201, response.text
    assert response.json()["state"] == "pending"
    assert set(response.json()) == {"id", "email", "state", "expires_at", "created_at"}
    assert json.loads(seen[0].content) == {"email": "friend@example.com"}
    assert seen[0].headers["authorization"] == f"Bearer {_KEY}"


@pytest.mark.parametrize("caller", ["dev-dev", "dev-contributor"])
async def test_only_the_owner_invites(api_app, client, users, caller) -> None:
    seen = _workos(api_app, {("POST", _BASE): "send", ("GET", _BASE): "list"})

    sent = await client.post(
        "/admin/people/invitations",
        json={"email": "friend@example.com"},
        headers=as_user(caller),
    )
    listed = await client.get("/admin/people/invitations", headers=as_user(caller))

    assert (sent.status_code, listed.status_code) == (403, 403)
    assert seen == []


async def test_the_list_shows_pending_invitations_only(api_app, client, users) -> None:
    _, listing = _recorded("list")
    _, revoked = _recorded("revoke")
    listing = {
        **listing,
        "data": [*listing["data"], {**revoked, "id": "invitation_01OTHER"}],
    }

    def handle(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=listing)

    api_app.state.workos_invitations = WorkOSInvitations(
        _KEY, transport=httpx.MockTransport(handle)
    )
    response = await client.get("/admin/people/invitations", headers=as_user(OWNER))

    assert response.status_code == 200
    assert [each["id"] for each in response.json()] == [_INVITE]


@pytest.mark.parametrize(
    ("action", "fixture"), [("resend", "resend"), ("revoke", "revoke")]
)
async def test_resend_and_revoke_call_their_workos_endpoints(
    api_app, client, users, action, fixture
) -> None:
    seen = _workos(api_app, {("POST", f"{_BASE}/{_INVITE}/{action}"): fixture})

    response = await client.post(
        f"/admin/people/invitations/{_INVITE}/{action}", headers=as_user(OWNER)
    )

    assert response.status_code == 200, response.text
    assert response.json()["state"] == _recorded(fixture)[1]["state"]
    assert len(seen) == 1


@pytest.mark.parametrize(
    ("action", "fixture", "message"),
    [
        ("revoke", "revoke_again", "Invite is not pending."),
        ("resend", "resend_revoked", "Invite has been revoked."),
    ],
)
async def test_workos_refusals_surface_as_readable_400s(
    api_app, client, users, action, fixture, message
) -> None:
    _workos(api_app, {("POST", f"{_BASE}/{_INVITE}/{action}"): fixture})

    response = await client.post(
        f"/admin/people/invitations/{_INVITE}/{action}", headers=as_user(OWNER)
    )

    assert (response.status_code, response.json()["detail"]) == (400, message)


async def test_an_invalid_email_reads_as_workos_says_it(api_app, client, users) -> None:
    _workos(api_app, {("POST", _BASE): "send_invalid_email"})

    response = await client.post(
        "/admin/people/invitations",
        json={"email": "not-an-email"},
        headers=as_user(OWNER),
    )

    assert response.status_code == 400
    assert response.json()["detail"] == "Email must be a valid email address."


async def test_a_rejected_key_is_503_and_never_echoes_the_key(
    api_app, client, users
) -> None:
    _workos(api_app, {("POST", _BASE): "send_bad_key"})

    response = await client.post(
        "/admin/people/invitations",
        json={"email": "friend@example.com"},
        headers=as_user(OWNER),
    )

    assert response.status_code == 503
    assert _KEY not in response.text and "sk_test" not in response.text


async def test_a_workos_timeout_is_503(api_app, client, users) -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=request)

    api_app.state.workos_invitations = WorkOSInvitations(
        _KEY, transport=httpx.MockTransport(handle)
    )
    response = await client.get("/admin/people/invitations", headers=as_user(OWNER))

    assert (response.status_code, response.json()["detail"]) == (
        503,
        "WorkOS did not answer",
    )


async def test_a_malformed_invitation_id_never_reaches_workos(
    api_app, client, users
) -> None:
    seen = _workos(api_app, {})

    response = await client.post(
        "/admin/people/invitations/user_01X/revoke", headers=as_user(OWNER)
    )

    assert response.status_code == 400
    assert seen == []


async def test_invitations_without_a_workos_key_are_503(api_app, client, users) -> None:
    api_app.state.api_settings = get_api_settings().model_copy(
        update={"workos_api_key": None}
    )

    response = await client.get("/admin/people/invitations", headers=as_user(OWNER))

    assert response.status_code == 503
    assert (
        response.json()["detail"]
        == "WorkOS invitations are not configured on this deployment"
    )


async def test_a_workos_body_of_the_wrong_shape_is_503_not_500(
    api_app, client, users
) -> None:
    """Review testing gap: a 2xx body that is not an invitation raised a bare 500."""

    def handle(request: httpx.Request) -> httpx.Response:
        return httpx.Response(201, json={"object": "invitation"})

    api_app.state.workos_invitations = WorkOSInvitations(
        _KEY, transport=httpx.MockTransport(handle)
    )
    response = await client.post(
        "/admin/people/invitations",
        json={"email": "friend@example.com"},
        headers=as_user(OWNER),
    )

    assert (response.status_code, response.json()["detail"]) == (
        503,
        "WorkOS returned an unreadable invitation",
    )


async def test_pending_invitations_follow_the_workos_cursor(
    api_app, client, users
) -> None:
    """Review residual: a single page of 100 dropped older pending invitations."""
    _, listing = _recorded("list")
    _, revoked = _recorded("revoke")
    first = {
        **listing,
        "data": [{**revoked, "id": "invitation_01OLDREVOKED"}],
        "list_metadata": {"before": None, "after": "invitation_01OLDREVOKED"},
    }
    pages: list[dict[str, str]] = []

    def handle(request: httpx.Request) -> httpx.Response:
        pages.append(dict(request.url.params))
        return httpx.Response(200, json=first if len(pages) == 1 else listing)

    api_app.state.workos_invitations = WorkOSInvitations(
        _KEY, transport=httpx.MockTransport(handle)
    )
    response = await client.get("/admin/people/invitations", headers=as_user(OWNER))

    assert [each["id"] for each in response.json()] == [_INVITE]
    assert pages == [
        {"limit": "100"},
        {"limit": "100", "after": "invitation_01OLDREVOKED"},
    ]


@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(302, headers={"location": "https://elsewhere.example"}),
        httpx.Response(200, content=b"x" * 1_000_001),
    ],
    ids=["redirect", "oversized"],
)
async def test_a_redirect_or_an_oversized_body_is_503(
    api_app, client, users, answer
) -> None:
    api_app.state.workos_invitations = WorkOSInvitations(
        _KEY, transport=httpx.MockTransport(lambda request: answer)
    )

    response = await client.get("/admin/people/invitations", headers=as_user(OWNER))

    assert response.status_code == 503
