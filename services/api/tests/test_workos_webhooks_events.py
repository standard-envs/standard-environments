"""Mocked <1s unit tests for STA-577 WorkOS profile/invitation webhooks and expiry."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import importlib.util
import json
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from fastapi import HTTPException
from pydantic import SecretStr
from sqlalchemy.dialects import postgresql

from ge_api.db.tables.identity import (
    Identity,
    IdentityDeletion,
    PeopleDirectoryState,
    User,
)
from ge_api.routers.workos_webhook import workos_webhook
from ge_api.services import identity as identity_service
from ge_api.services import identity_sync
from ge_api.services.identity import DatabasePrincipalRepository
from ge_api.services.identity_lifecycle import IdentityLifecycle
from ge_api.services.identity_sync import InvitationSnapshotStale, sync_identities
from ge_api.services.invitation_expiry import (
    expire_due_invitations,
    invitation_expiries,
)
from ge_api.services.people import store_invitation
from ge_api.services.worker_wakes import worker_wakes
from ge_api.services.workos_http import WorkOSUnavailable
from ge_api.services.workos_invitations import Invitation
from ge_api.services.workos_users import WorkOSUsers
from ge_core.config import IdentitySettings

IDENTITY = IdentitySettings(
    workos_client_id="client_test", oidc_issuer="https://api.workos.com/"
)
PROVIDER = "oidc:https://api.workos.com/:client_test"
SECRET = "whsec_test_sta577"
API_KEY = "sk_test_sta577"

INVITE = Invitation(
    id="invitation_01STA577",
    email="friend@example.com",
    state="pending",
    expires_at=datetime(2026, 12, 10, tzinfo=UTC),
    created_at=datetime(2026, 12, 7, tzinfo=UTC),
)


def _signed_request(
    payload: dict[str, object],
    *,
    sessions: object,
    transport: httpx.AsyncBaseTransport | None = None,
) -> MagicMock:
    """Build a FastAPI-like request carrying a valid WorkOS signature."""
    body = json.dumps(payload).encode()
    digest = hmac.new(SECRET.encode(), b"1." + body, hashlib.sha256).hexdigest()
    request = MagicMock()
    request.body = AsyncMock(return_value=body)
    request.headers = {"workos-signature": f"t=1, v1={digest}"}
    request.app.state = SimpleNamespace(
        sessionmaker=sessions, workos_events_transport=transport
    )
    return request


def _deps() -> tuple[SimpleNamespace, SimpleNamespace]:
    """Build API and core settings for webhook handler calls."""
    api = SimpleNamespace(
        workos_webhook_secret=SecretStr(SECRET),
        workos_api_key=SecretStr(API_KEY),
        identity_sync_interval_seconds=300,
    )
    services = SimpleNamespace(settings=SimpleNamespace(identity=IDENTITY))
    return api, services


def _session_holder(session: object) -> MagicMock:
    """Wrap *session* as an async sessionmaker whose `begin()` re-yields it."""
    holder = MagicMock()
    holder.__aenter__ = AsyncMock(return_value=session)
    holder.__aexit__ = AsyncMock(return_value=None)
    session.begin = lambda: holder  # type: ignore[attr-defined]
    return MagicMock(return_value=holder)


async def test_user_updated_webhook_refreshes_existing_account_with_pre_fetch_email(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`user.updated` fetches WorkOS authoritatively and passes pre-fetch email."""
    session = MagicMock()
    user = SimpleNamespace(user_id="ge-alice", email="old@example.com")
    identity_row = SimpleNamespace(user_id="ge-alice")

    async def get(model, key, **_kwargs):
        """Return mapped identity and user, with no deletion tombstone."""
        if model is Identity:
            assert key == (PROVIDER, "user_alice")
            return identity_row
        if model is IdentityDeletion:
            return None
        if model is User:
            assert key == "ge-alice"
            return user
        return None

    session.get = AsyncMock(side_effect=get)
    sessions = _session_holder(session)
    applied: list[dict[str, object]] = []

    async def fake_apply(
        _session, user_id, profile, *, token_email, lookup_email, **_kw
    ):
        """Record the email guard and authoritative profile passed to apply."""
        applied.append(
            {
                "user_id": user_id,
                "email": profile.email,
                "first_name": profile.first_name,
                "token_email": token_email,
                "lookup_email": lookup_email,
            }
        )
        user.email = profile.email
        return True

    def respond(request: httpx.Request) -> httpx.Response:
        """Serve the authoritative WorkOS user profile."""
        assert request.url.path == "/user_management/users/user_alice"
        return httpx.Response(
            200,
            json={
                "id": "user_alice",
                "email": "workos-updated@example.com",
                "email_verified": True,
                "first_name": "Alice",
                "last_name": "Updated",
            },
        )

    monkeypatch.setattr(identity_service, "identity_lock", AsyncMock())
    monkeypatch.setattr(identity_service, "apply_workos_profile", fake_apply)
    api, services = _deps()
    request = _signed_request(
        {
            "id": "event_u1",
            "event": "user.updated",
            "data": {"id": "user_alice", "email": "untrusted-payload@example.com"},
        },
        sessions=sessions,
        transport=httpx.MockTransport(respond),
    )

    response = await workos_webhook(request, api, services)

    assert response.status_code == 200
    assert applied == [
        {
            "user_id": "ge-alice",
            "email": "workos-updated@example.com",
            "first_name": "Alice",
            "token_email": None,
            "lookup_email": "old@example.com",
        }
    ]


@pytest.mark.parametrize("case", ["unmapped", "tombstoned", "upstream_404"])
async def test_user_updated_never_creates_or_resurrects(
    monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """Unmapped, tombstoned, or 404 subjects return 200 and write nothing."""
    session = MagicMock()

    async def get(model, _key, **_kwargs):
        """Return the identity/tombstone state for *case*."""
        if model is Identity:
            return None if case == "unmapped" else SimpleNamespace(user_id="ge-alice")
        if model is IdentityDeletion:
            return SimpleNamespace() if case == "tombstoned" else None
        if model is User:
            return SimpleNamespace(user_id="ge-alice", email="a@example.com")
        return None

    session.get = AsyncMock(side_effect=get)
    sessions = _session_holder(session)
    fetched: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        """Record upstream lookup and answer 404."""
        fetched.append(request.url.path)
        return httpx.Response(404, json={})

    apply_mock = AsyncMock()
    monkeypatch.setattr(identity_service, "identity_lock", AsyncMock())
    monkeypatch.setattr(identity_service, "apply_workos_profile", apply_mock)
    api, services = _deps()
    request = _signed_request(
        {"id": "event_u2", "event": "user.updated", "data": {"id": "user_alice"}},
        sessions=sessions,
        transport=httpx.MockTransport(respond),
    )

    response = await workos_webhook(request, api, services)

    assert response.status_code == 200
    assert fetched == (
        ["/user_management/users/user_alice"] if case == "upstream_404" else []
    )
    apply_mock.assert_not_awaited()
    session.add.assert_not_called()


async def test_user_updated_returns_503_when_workos_lookup_fails() -> None:
    """A 5xx from WorkOS user lookup answers 503 so WorkOS retries."""
    session = MagicMock()
    session.get = AsyncMock(
        side_effect=lambda model, *_a, **_k: (
            SimpleNamespace(user_id="ge-alice")
            if model is Identity
            else SimpleNamespace(user_id="ge-alice", email="a@example.com")
            if model is User
            else None
        )
    )
    sessions = _session_holder(session)
    api, services = _deps()
    request = _signed_request(
        {"id": "event_u3", "event": "user.updated", "data": {"id": "user_alice"}},
        sessions=sessions,
        transport=httpx.MockTransport(lambda _req: httpx.Response(503, json={})),
    )

    with pytest.raises(HTTPException) as caught:
        await workos_webhook(request, api, services)
    assert caught.value.status_code == 503


async def test_user_updated_rejects_malformed_body() -> None:
    """A signed `user.updated` without `data.id` returns 400."""
    api, services = _deps()
    request = _signed_request(
        {"id": "event_u4", "event": "user.updated", "data": {}},
        sessions=_session_holder(MagicMock()),
    )

    with pytest.raises(HTTPException) as caught:
        await workos_webhook(request, api, services)
    assert caught.value.status_code == 400


@pytest.mark.parametrize(
    ("concurrent_email", "expected_status"),
    [
        ("changed-during-fetch@example.com", 503),
        ("workos-new@example.com", 200),
    ],
)
async def test_user_updated_guards_email_update_and_retries_on_concurrent_change(
    monkeypatch: pytest.MonkeyPatch, concurrent_email: str, expected_status: int
) -> None:
    """Moved email writes nothing and returns 503; equal email returns 200."""
    session = MagicMock()
    user_row = SimpleNamespace(user_id="ge-alice", email="old@example.com")

    async def get(model, _key, **_kwargs):
        """Return existing identity and current user row."""
        if model is Identity:
            return SimpleNamespace(user_id="ge-alice")
        if model is User:
            return user_row
        return None

    compiled_queries: list[tuple[str, dict[str, object]]] = []

    async def execute(stmt):
        """Capture the real `apply_workos_profile` UPDATE SQL and params."""
        compiled = stmt.compile(dialect=postgresql.dialect())
        compiled_queries.append((str(compiled), dict(compiled.params)))
        return SimpleNamespace(one_or_none=lambda: None)

    session.get = AsyncMock(side_effect=get)
    session.execute = AsyncMock(side_effect=execute)
    sessions = _session_holder(session)

    def respond(_request: httpx.Request) -> httpx.Response:
        """Simulate a concurrent email write while the WorkOS fetch is in flight."""
        user_row.email = concurrent_email
        return httpx.Response(
            200,
            json={
                "id": "user_alice",
                "email": "workos-new@example.com",
                "email_verified": True,
                "first_name": "Alice",
                "last_name": "Example",
            },
        )

    monkeypatch.setattr(identity_service, "identity_lock", AsyncMock())
    api, services = _deps()
    request = _signed_request(
        {"id": "event_u5", "event": "user.updated", "data": {"id": "user_alice"}},
        sessions=sessions,
        transport=httpx.MockTransport(respond),
    )

    response = await workos_webhook(request, api, services)

    assert response.status_code == expected_status
    if expected_status == 503:
        assert compiled_queries == []
    else:
        assert len(compiled_queries) == 1
        sql, params = compiled_queries[0]
        assert "IS NOT DISTINCT FROM" in sql
        assert "old@example.com" in params.values()


@pytest.mark.parametrize(
    ("concurrent_email", "expected_status"),
    [
        ("old@example.com", 200),
        (None, 200),
        ("verified-elsewhere@example.com", 503),
    ],
)
async def test_user_updated_unverified_email_clears_and_checks_verified(
    monkeypatch: pytest.MonkeyPatch,
    concurrent_email: str | None,
    expected_status: int,
) -> None:
    """Unverified WorkOS email clears stale email and checks `verified_email`."""
    session = MagicMock()
    user_row = SimpleNamespace(user_id="ge-alice", email="old@example.com")

    async def get(model, _key, **_kwargs):
        """Return existing identity and current user row."""
        if model is Identity:
            return SimpleNamespace(user_id="ge-alice")
        if model is User:
            return user_row
        return None

    compiled_queries: list[tuple[str, dict[str, object]]] = []

    async def execute(stmt):
        """Capture the real `apply_workos_profile` UPDATE SQL and params."""
        compiled = stmt.compile(dialect=postgresql.dialect())
        compiled_queries.append((str(compiled), dict(compiled.params)))
        return SimpleNamespace(one_or_none=lambda: None)

    session.get = AsyncMock(side_effect=get)
    session.execute = AsyncMock(side_effect=execute)
    sessions = _session_holder(session)

    def respond(_request: httpx.Request) -> httpx.Response:
        """Return an unverified WorkOS user and simulate concurrent email change."""
        user_row.email = concurrent_email
        return httpx.Response(
            200,
            json={
                "id": "user_alice",
                "email": "unverified@example.com",
                "email_verified": False,
                "first_name": "Alice",
                "last_name": "Example",
            },
        )

    monkeypatch.setattr(identity_service, "identity_lock", AsyncMock())
    api, services = _deps()
    request = _signed_request(
        {"id": "event_u6", "event": "user.updated", "data": {"id": "user_alice"}},
        sessions=sessions,
        transport=httpx.MockTransport(respond),
    )

    response = await workos_webhook(request, api, services)

    assert response.status_code == expected_status
    if expected_status == 503:
        assert compiled_queries == []
    else:
        assert len(compiled_queries) == 1
        sql, params = compiled_queries[0]
        assert "unverified@example.com" not in sql
        assert "unverified@example.com" not in params.values()
        assert "THEN NULL ELSE users.email END" in sql


async def test_recover_missing_profiles_releases_failed_claim_and_continues(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """503 releases its claim, fills other subjects, and raises; 404 does not raise."""
    users = {
        "ge-alice": SimpleNamespace(
            user_id="ge-alice", email="a@example.com", first_name=None, last_name="A"
        ),
        "ge-bob": SimpleNamespace(
            user_id="ge-bob", email="b@example.com", first_name=None, last_name="B"
        ),
        "ge-carol": SimpleNamespace(
            user_id="ge-carol", email="c@example.com", first_name=None, last_name="C"
        ),
    }
    identities = {
        (PROVIDER, "user_alice"): SimpleNamespace(user_id="ge-alice"),
        (PROVIDER, "user_bob"): SimpleNamespace(user_id="ge-bob"),
        (PROVIDER, "user_carol"): SimpleNamespace(user_id="ge-carol"),
    }
    session = MagicMock()
    session.scalars = AsyncMock(return_value=["user_alice", "user_bob", "user_carol"])

    async def get(model, key, **_kwargs):
        """Return test identity and user rows."""
        if model is Identity:
            return identities.get(key)
        if model is User:
            return users.get(key)
        return None

    released: list[tuple[str, dict[str, object]]] = []

    async def execute(stmt):
        """Capture UPDATE statements releasing failed lookup claims."""
        compiled = stmt.compile(dialect=postgresql.dialect())
        released.append((str(compiled), dict(compiled.params)))
        return SimpleNamespace()

    session.get = AsyncMock(side_effect=get)
    session.execute = AsyncMock(side_effect=execute)
    sessions = _session_holder(session)
    applied: list[str] = []
    claimed: dict[str, datetime] = {}

    async def fake_claim(_session, _provider, subject, now):
        """Record each claimed subject and timestamp."""
        claimed[subject] = now
        return True

    async def fake_apply(_session, user_id, _profile, **_kw):
        """Record which users had profiles applied."""
        applied.append(user_id)
        return True

    def respond(request: httpx.Request) -> httpx.Response:
        """Fail Alice (503), 404 Carol, succeed Bob."""
        if request.url.path.endswith("/user_alice"):
            return httpx.Response(503, json={})
        if request.url.path.endswith("/user_carol"):
            return httpx.Response(404, json={})
        return httpx.Response(
            200,
            json={
                "id": "user_bob",
                "email": "b@example.com",
                "email_verified": True,
                "first_name": "Bob",
                "last_name": "B",
            },
        )

    monkeypatch.setattr(identity_service, "claim_profile_lookup", fake_claim)
    monkeypatch.setattr(identity_service, "apply_workos_profile", fake_apply)
    repo = DatabasePrincipalRepository(
        sessions,
        workos_users=WorkOSUsers(
            API_KEY, PROVIDER, transport=httpx.MockTransport(respond)
        ),
    )

    with pytest.raises(WorkOSUnavailable):
        await repo.recover_missing_profiles()

    assert applied == ["ge-bob"]
    assert len(released) == 1
    sql, params = released[0]
    assert "UPDATE identities SET profile_lookup_at=" in sql
    assert "user_alice" in params.values()
    assert claimed["user_alice"] in params.values()

    released.clear()
    session.scalars = AsyncMock(return_value=["user_carol"])
    assert await repo.recover_missing_profiles() == 0
    assert released == []


async def test_sync_identities_persists_cursor_before_raising_profile_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`sync_identities` runs invitations and stores cursor before raising."""
    state = PeopleDirectoryState(
        state_id="directory",
        owner_key="audience:owner",
        invitation_epoch=1,
        snapshot_issued=0,
        snapshot_stored=0,
        interval_seconds=300,
        configured=True,
    )
    session = MagicMock()
    session.get = AsyncMock(
        side_effect=lambda model, *_a, **_k: (
            state if model is PeopleDirectoryState else None
        )
    )
    session.execute = AsyncMock()
    sessions = _session_holder(session)
    drain_mock = AsyncMock(return_value=0)
    revocations_mock = AsyncMock(return_value=0)
    pending_mock = AsyncMock(return_value=[INVITE])
    monkeypatch.setattr(IdentityLifecycle, "drain", drain_mock)
    monkeypatch.setattr(IdentityLifecycle, "drain_revocations", revocations_mock)
    monkeypatch.setattr(
        DatabasePrincipalRepository,
        "recover_missing_profiles",
        AsyncMock(side_effect=WorkOSUnavailable("users 503")),
    )
    store_mock = AsyncMock(return_value=identity_sync.InvitationSnapshotOutcome.STORED)
    monkeypatch.setattr(identity_sync, "store_directory_state", store_mock)

    with pytest.raises(WorkOSUnavailable):
        await sync_identities(
            sessions,
            IDENTITY,
            API_KEY,
            invitations=SimpleNamespace(pending=pending_mock),
        )

    drain_mock.assert_awaited_once()
    revocations_mock.assert_awaited_once()
    pending_mock.assert_awaited_once()
    store_mock.assert_awaited_once()


@pytest.mark.parametrize(
    "event_name",
    [
        "invitation.created",
        "invitation.accepted",
        "invitation.resent",
        "invitation.revoked",
    ],
)
async def test_invitation_webhooks_refresh_pending_list_and_return_200(
    event_name: str,
) -> None:
    """Every invitation webhook fetches authoritative pending() under a token."""
    state = PeopleDirectoryState(
        state_id="directory",
        owner_key="audience:owner",
        invitation_epoch=1,
        snapshot_issued=0,
        snapshot_stored=0,
        interval_seconds=300,
        configured=True,
    )
    session = MagicMock()
    session.get = AsyncMock(
        side_effect=lambda model, *_a, **_k: (
            state if model is PeopleDirectoryState else None
        )
    )
    session.execute = AsyncMock()
    added: list[object] = []
    session.add_all = lambda rows: added.extend(rows)
    sessions = _session_holder(session)

    def respond(request: httpx.Request) -> httpx.Response:
        """Serve the authoritative pending invitation list."""
        assert request.url.path == "/user_management/invitations"
        return httpx.Response(
            200,
            json={
                "data": [
                    {
                        "id": INVITE.id,
                        "email": INVITE.email,
                        "state": "pending",
                        "expires_at": INVITE.expires_at.isoformat(),
                        "created_at": INVITE.created_at.isoformat(),
                    }
                ],
                "list_metadata": {"after": None},
            },
        )

    api, services = _deps()
    request = _signed_request(
        {"id": "event_i1", "event": event_name, "data": {"id": INVITE.id}},
        sessions=sessions,
        transport=httpx.MockTransport(respond),
    )

    response = await workos_webhook(request, api, services)

    assert response.status_code == 200
    assert state.snapshot_issued == 1
    assert state.snapshot_stored == 1
    assert [row.invitation_id for row in added] == [INVITE.id]


@pytest.mark.parametrize(
    ("move_epoch", "newer_token", "expected_status"),
    [
        (True, False, 503),
        (False, True, 200),
    ],
)
async def test_invitation_webhook_returns_503_on_epoch_move_and_200_on_newer_token(
    move_epoch: bool, newer_token: bool, expected_status: int
) -> None:
    """A moved epoch drops the list and returns 503; a newer token returns 200."""
    state = PeopleDirectoryState(
        state_id="directory",
        owner_key="audience:owner",
        invitation_epoch=1,
        snapshot_issued=1,
        snapshot_stored=1,
        interval_seconds=300,
        configured=True,
    )
    session = MagicMock()
    session.get = AsyncMock(
        side_effect=lambda model, *_a, **_k: (
            state if model is PeopleDirectoryState else None
        )
    )
    session.execute = AsyncMock()
    sessions = _session_holder(session)

    def respond(_request: httpx.Request) -> httpx.Response:
        """Simulate a concurrent owner write or newer snapshot during the fetch."""
        if move_epoch:
            state.invitation_epoch += 1
        if newer_token:
            state.snapshot_stored = 99
        return httpx.Response(200, json={"data": [], "list_metadata": {"after": None}})

    api, services = _deps()
    request = _signed_request(
        {"id": "event_i2", "event": "invitation.accepted", "data": {"id": INVITE.id}},
        sessions=sessions,
        transport=httpx.MockTransport(respond),
    )

    response = await workos_webhook(request, api, services)
    assert response.status_code == expected_status


async def test_sync_identities_raises_when_invitation_epoch_moves(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The startup sync retries on backoff when a concurrent write drops its list."""
    state = PeopleDirectoryState(
        state_id="directory",
        owner_key="audience:owner",
        invitation_epoch=1,
        snapshot_issued=0,
        snapshot_stored=0,
        interval_seconds=300,
        configured=True,
    )
    session = MagicMock()
    session.get = AsyncMock(
        side_effect=lambda model, *_a, **_k: (
            state if model is PeopleDirectoryState else None
        )
    )
    session.execute = AsyncMock()
    sessions = _session_holder(session)
    monkeypatch.setattr(IdentityLifecycle, "drain", AsyncMock(return_value=0))
    monkeypatch.setattr(
        IdentityLifecycle, "drain_revocations", AsyncMock(return_value=0)
    )
    monkeypatch.setattr(
        DatabasePrincipalRepository,
        "recover_missing_profiles",
        AsyncMock(return_value=0),
    )

    async def pending_while_write_lands() -> list[Invitation]:
        """Advance invitation_epoch mid-fetch."""
        state.invitation_epoch += 1
        return [INVITE]

    with pytest.raises(InvitationSnapshotStale):
        await sync_identities(
            sessions,
            IDENTITY,
            API_KEY,
            invitations=SimpleNamespace(pending=pending_while_write_lands),
        )


async def test_store_invitation_notifies_expiry_and_expiry_keeps_epoch() -> None:
    """Pending writes notify `queue:invitation-expiry`; expiry leaves epoch intact."""
    state = PeopleDirectoryState(
        state_id="directory",
        owner_key="audience:owner",
        invitation_epoch=4,
        snapshot_issued=1,
        snapshot_stored=1,
        interval_seconds=300,
        configured=True,
    )
    statements: list[str] = []
    session = MagicMock()
    session.get = AsyncMock(return_value=state)

    async def execute(stmt):
        """Record compiled SQL and return a delete rowcount."""
        statements.append(str(stmt.compile(dialect=postgresql.dialect())))
        return SimpleNamespace(rowcount=1)

    session.execute = AsyncMock(side_effect=execute)
    session.add = MagicMock()

    await store_invitation(session, INVITE, identity=IDENTITY, interval_seconds=300)
    assert any("pg_notify" in sql for sql in statements)
    assert state.invitation_epoch == 5

    statements.clear()
    removed = await expire_due_invitations(
        session, now=datetime(2026, 12, 11, tzinfo=UTC)
    )
    assert removed == 1
    assert state.invitation_epoch == 5
    assert any("DELETE FROM people_invitations" in sql for sql in statements)


async def test_invitation_expiries_sleeps_until_earliest_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The consumer waits on the exact stored deadline and sleeps idle when empty."""
    stop = asyncio.Event()
    waits: list[float | None] = []
    delays = iter([42.5, None])
    now = datetime(2026, 12, 7, 12, 0, tzinfo=UTC)

    session = MagicMock()
    session.get = AsyncMock(return_value=None)
    session.execute = AsyncMock(return_value=SimpleNamespace(rowcount=0))
    session.commit = AsyncMock()
    session.scalar = AsyncMock(side_effect=lambda _s: next(delays))
    holder = MagicMock()
    holder.__aenter__ = AsyncMock(return_value=session)
    holder.__aexit__ = AsyncMock(return_value=None)
    factory = MagicMock(return_value=holder)

    async def fake_wait(_changed, _stop, delay: float | None) -> None:
        """Record each requested wait delay and stop once idle."""
        waits.append(delay)
        if delay is None:
            stop.set()

    monkeypatch.setattr(
        "ge_api.services.invitation_expiry.database_now", AsyncMock(return_value=now)
    )
    monkeypatch.setattr("ge_api.services.invitation_expiry.wait_for_change", fake_wait)
    worker_wakes.resync()
    await invitation_expiries(factory, stop)

    assert waits == [42.5, None]


async def test_reconcile_workos_identities_script_passes_api_interval(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`services/api/scripts/reconcile_workos_identities.py` runs one sync pass."""
    script_path = (
        Path(__file__).resolve().parents[3]
        / "services/api/scripts/reconcile_workos_identities.py"
    )
    spec = importlib.util.spec_from_file_location(
        "reconcile_workos_identities", script_path
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    sync_mock = AsyncMock(return_value=SimpleNamespace(deleted=1, revoked=2, filled=3))
    dispose_mock = AsyncMock()
    monkeypatch.setenv("WORKOS_API_KEY", API_KEY)
    monkeypatch.setattr(
        module,
        "get_api_settings",
        lambda: SimpleNamespace(identity_sync_interval_seconds=450),
    )
    monkeypatch.setattr(module, "get_sessionmaker", lambda: object())
    monkeypatch.setattr(module, "Settings", lambda: SimpleNamespace(identity=IDENTITY))
    monkeypatch.setattr(module, "sync_identities", sync_mock)
    monkeypatch.setattr(module, "dispose_engine", dispose_mock)

    await module.run()

    assert sync_mock.await_args is not None
    assert sync_mock.await_args.kwargs["interval_seconds"] == 450
    dispose_mock.assert_awaited_once()
