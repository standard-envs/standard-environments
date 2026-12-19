"""Verify the WorkOS revocation path with a mocked database and event transport."""

import hashlib
import hmac
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
import sqlalchemy as sa
from fastapi import HTTPException
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import OperationalError

from ge_api.db.tables.identity import (
    PeopleDirectoryState,
    SessionRevocation,
    SessionRevocationCursor,
    User,
)
from ge_api.routers.workos_webhook import workos_webhook
from ge_api.services import identity as identity_service
from ge_api.services.identity import DatabasePrincipalRepository
from ge_api.services.identity_lifecycle import (
    IdentityLifecycle,
    OwnerMapping,
    SessionRevokedEvent,
    WorkOSEventFeed,
)
from ge_api.services.identity_sync import IdentitySync, sync_identities
from ge_api.services.workos_users import WorkOSUser, WorkOSUsers
from ge_api.services.workos_webhook import event_type, signature_matches
from ge_api.settings import ApiSettings
from ge_core.config import IdentitySettings
from ge_core.ports.identity import Role

IDENTITY = IdentitySettings(
    workos_client_id="client_test", oidc_issuer="https://api.workos.com/"
)
PROVIDER = "oidc:https://api.workos.com/:client_test"


def revocation(sid="session_a", event_id="event_a", client_id="client_test"):
    """Build a minimal WorkOS revocation delivery."""
    return {
        "event": "session.revoked",
        "id": event_id,
        "data": {"id": sid, "object": "session", "user_id": "user_alice"},
        "context": {"client_id": client_id},
    }


def mock_database():
    """Supply an async session context and recorded SQL calls."""
    session = MagicMock()
    session.__aenter__.return_value = session
    session.get = AsyncMock(return_value=None)
    session.execute = AsyncMock(return_value=MagicMock())
    session.scalar = AsyncMock(return_value=None)
    return MagicMock(return_value=session), session


def test_session_revocation_has_server_created_at():
    """Every insert receives a durable timezone-aware database timestamp."""
    assert "created_at" in SessionRevocation.__table__.c
    column = SessionRevocation.__table__.c.created_at
    assert isinstance(column.type, sa.DateTime)
    assert column.type.timezone
    assert not column.nullable
    assert str(column.server_default.arg) == "now()"
    assert {c.name for c in SessionRevocation.__table__.primary_key} == {
        "provider",
        "session_id",
    }


def test_revocation_timestamp_migration_preserves_existing_rows(monkeypatch):
    """The upgrade adds one server-defaulted column and downgrade removes only it."""
    path = (
        Path(__file__).resolve().parents[1]
        / "migrations/versions/20261205_session_revocation_created_at.py"
    )
    assert path.is_file()
    spec = importlib.util.spec_from_file_location("revocation_created_at", path)
    assert spec is not None and spec.loader is not None
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    op = MagicMock()
    monkeypatch.setattr(migration, "op", op)
    migration.upgrade()
    op.add_column.assert_called_once()
    table, column = op.add_column.call_args.args
    assert table == "session_revocations"
    assert column.name == "created_at"
    assert isinstance(column.type, sa.DateTime) and column.type.timezone
    assert not column.nullable
    assert str(column.server_default.arg) == "now()"
    assert len(op.mock_calls) == 1
    op.reset_mock()
    migration.downgrade()
    op.drop_column.assert_called_once_with("session_revocations", "created_at")
    assert len(op.mock_calls) == 1


def test_revocation_event_accepts_provider_identifiers_without_local_length_caps():
    """Preserve identifiers from WorkOS rather than truncating or dropping a page."""
    sid, event_id, client_id = (
        "session_" + "a" * 260,
        "event_" + "b" * 260,
        "client_" + "c" * 260,
    )
    event = SessionRevokedEvent.model_validate(revocation(sid, event_id, client_id))
    assert event.id == event_id
    assert event.data.id == sid
    assert event.may_match_application(client_id)


async def test_deletion_feed_accepts_provider_identifiers_without_local_length_caps():
    """A long event or user id must reach the cursor path, not fail the whole page."""
    event_id, user_id = "event_" + "b" * 260, "user_" + "c" * 260
    row = {
        "id": event_id,
        "event": "user.deleted",
        "data": {"id": user_id},
        "created_at": "2026-12-01T00:00:00+00:00",
    }
    feed = WorkOSEventFeed(
        "synthetic",
        transport=httpx.MockTransport(
            lambda _: httpx.Response(200, json={"data": [row]})
        ),
    )

    (event,) = await feed.fetch(None)

    assert (event.id, event.data.id) == (event_id, user_id)


def test_owner_mapping_accepts_a_workos_subject_of_any_length():
    """The mapping file must not drop a WorkOS user id for its length."""
    subject = "user_" + "c" * 260
    assert OwnerMapping(subject=subject, user_id="ge-alice").subject == subject


async def test_revocation_query_rides_with_the_existing_principal_lookup():
    """Assert one lookup contains both identity and revocation predicates."""
    sessions, session = mock_database()
    session.execute.return_value.one.return_value = ("ge-alice", True)
    repo = DatabasePrincipalRepository(sessions)

    assert await repo.resolve(PROVIDER, "user_alice", session_id="session_a") is None
    session.execute.assert_awaited_once()
    request = session.execute.await_args.args[0].compile(dialect=postgresql.dialect())
    assert "identities.subject" in str(request)
    assert "session_revocations.provider" in str(request)
    assert "session_revocations.session_id" in str(request)
    assert "session_a" in request.params.values()

    session.get.assert_not_awaited()


async def test_first_sign_in_refuses_a_revocation_committed_at_the_subject_lock(
    monkeypatch,
):
    """A revoked first sign-in cannot create an account or identity."""
    sessions, session = mock_database()
    revoked = False

    async def lock(db, key):
        """Commit the revocation as the first sign-in acquires its subject lock."""
        nonlocal revoked
        assert db is session
        assert key == f"{PROVIDER}\nuser_alice"
        revoked = True

    async def execute(statement):
        """Return the revocation only if the query checks the signed session."""
        query = statement.compile(dialect=postgresql.dialect())
        reads_sid = "session_revocations" in str(query) and {
            "session_a",
            PROVIDER,
        } <= set(query.params.values())
        result = MagicMock()
        result.one.return_value = (None, revoked and reads_sid)
        return result

    create = AsyncMock(return_value=None)
    monkeypatch.setattr(identity_service, "identity_lock", lock)
    monkeypatch.setattr(identity_service, "_create_identity", create)
    session.execute.side_effect = execute

    repo = DatabasePrincipalRepository(sessions)
    assert await repo.resolve(PROVIDER, "user_alice", session_id="session_a") is None
    assert revoked
    assert session.execute.await_count == 2
    create.assert_not_awaited()


@pytest.mark.parametrize("stream", [False, True])
async def test_session_revoked_while_waiting_for_identity_locks_is_refused(
    monkeypatch, stream
):
    """Use the revocation state after the identity locks have been acquired."""
    sessions, session = mock_database()
    user = SimpleNamespace(
        user_id="ge-alice",
        is_active=True,
        role=Role.CONTRIBUTOR,
        email=None,
        display_name=None,
        first_name=None,
        last_name=None,
        linkedin_url=None,
    )
    session.get.return_value = user
    session.scalars = AsyncMock(return_value=[])
    session.scalar.side_effect = ["ge-alice", False]
    revoked = False

    async def lock(*_):
        """Let the revocation commit while the request waits for the lock."""
        nonlocal revoked
        revoked = True

    async def execute(statement):
        """Return the account only if the query allows the current session."""
        checked = "session_a" in statement.compile().params.values()
        rows = [] if revoked and checked else [(user, None)]
        return MagicMock(one=lambda: ("ge-alice", revoked), all=lambda: rows)

    monkeypatch.setattr(identity_service, "lock_user_identities", lock)
    session.execute.side_effect = execute
    repo = DatabasePrincipalRepository(sessions)
    authenticate = repo.principal_for_identity if stream else repo.resolve

    assert await authenticate(PROVIDER, "user_alice", session_id="session_a") is None
    assert revoked


@pytest.mark.parametrize("profile", [None, object()])
async def test_session_revoked_during_profile_recovery_is_refused(monkeypatch, profile):
    """Refuse a revoked session and discard any profile fetched for it."""
    sessions, session = mock_database()
    user = SimpleNamespace(
        user_id="ge-alice",
        is_active=True,
        role=Role.CONTRIBUTOR,
        email=None,
        display_name=None,
        first_name=None,
        last_name=None,
        linkedin_url=None,
    )
    session.get.side_effect = lambda model, _: user if model is User else None
    session.scalars = AsyncMock(return_value=[])
    session.scalar.side_effect = lambda statement: (
        "ge-alice" if statement.selected_columns.keys() == ["user_id"] else False
    )
    revoked = False

    async def get_profile(*_):
        """Let the revocation commit while WorkOS is preparing its response."""
        nonlocal revoked
        revoked = True
        return profile

    async def execute(statement):
        """Return the account only if the query allows the current session."""
        checked = "session_a" in statement.compile().params.values()
        rows = [] if revoked and checked else [(user, None)]
        return MagicMock(one=lambda: ("ge-alice", revoked), all=lambda: rows)

    monkeypatch.setattr(identity_service, "lock_user_identities", AsyncMock())
    monkeypatch.setattr(
        identity_service, "claim_profile_lookup", AsyncMock(return_value=True)
    )
    apply_profile = AsyncMock()
    monkeypatch.setattr(identity_service, "apply_workos_profile", apply_profile)
    session.execute.side_effect = execute
    repo = DatabasePrincipalRepository(
        sessions, workos_users=SimpleNamespace(get=get_profile)
    )

    assert await repo.resolve(PROVIDER, "user_alice", session_id="session_a") is None
    assert revoked
    apply_profile.assert_not_awaited()


@pytest.mark.parametrize("write", ["account", "profile"])
@pytest.mark.parametrize(
    "revocation", ["before_write", "during_write", "other_session"]
)
async def test_identity_write_uses_its_own_revocation_snapshot(
    monkeypatch, write, revocation
):
    """Accept or refuse both writes using their own snapshots."""
    # A PostgreSQL 18 probe checked persistence on both sides of the revocation commit.
    # Tests rule 9 requires mocked interleavings in this suite.
    sessions, session = mock_database()
    session.flush = AsyncMock()
    session.scalar.return_value = True
    user = User(user_id="ge-alice", role=Role.CONTRIBUTOR, is_active=True)
    profile = WorkOSUser(
        id="user_alice", email="a@b.c", first_name="Alice", last_name="Example"
    )
    revoked_sid = "session_b" if revocation == "other_session" else None
    state_reads = 0
    guarded_writes = []
    stored_writes = []
    ensure_profile = AsyncMock()
    ensure_organization = AsyncMock()
    project_profile = AsyncMock()
    notify_pages = AsyncMock()

    def add_account(row):
        """Record an ORM account insert that bypasses the statement guard."""
        assert isinstance(row, User)
        stored_writes.append("account")

    async def execute(statement):
        """Model revocation visibility at the write's snapshot."""
        nonlocal revoked_sid, state_reads
        query = statement.compile(dialect=postgresql.dialect())
        sql = " ".join(str(query).lower().split())
        checks_sid = "session_revocations" in sql and {
            PROVIDER,
            "session_a",
        } <= set(query.params.values())
        if sql.startswith("select (select identities.user_id"):
            state_reads += 1
            result = (None if write == "account" else user.user_id, False)
            if state_reads == 2 and revocation == "before_write":
                revoked_sid = "session_a"
            return MagicMock(one=lambda: result)
        if "left outer join user_capabilities" in sql:
            rows = [] if checks_sid and revoked_sid == "session_a" else [(user, None)]
            return MagicMock(all=lambda: rows)
        if sql.startswith(("insert into users", "update users")):
            guarded = checks_sid and "not (exists" in sql
            if guarded:
                guarded_writes.append(write)
            blocked = guarded and revoked_sid == "session_a"
            if revocation == "during_write":
                revoked_sid = "session_a"
            result = MagicMock()
            result.scalar_one_or_none.return_value = None if blocked else user
            result.one_or_none.return_value = (
                None if blocked else ("Alice", "Example", None, True, True)
            )
            result.rowcount = int(not blocked)
            result.scalars.return_value.all.return_value = (
                [] if blocked else ["Alice Example"]
            )
            if not blocked:
                stored_writes.append(write)
            return result
        assert sql.startswith("select users.first_name"), sql
        return MagicMock(one=lambda: ("Alice", "Example", None))

    session.add.side_effect = add_account
    session.execute.side_effect = execute
    monkeypatch.setattr(identity_service, "identity_lock", AsyncMock())
    monkeypatch.setattr(identity_service, "lock_user_identities", AsyncMock())
    monkeypatch.setattr(
        identity_service, "claim_profile_lookup", AsyncMock(return_value=True)
    )
    monkeypatch.setattr(identity_service, "ensure_account_profile", ensure_profile)
    monkeypatch.setattr(
        identity_service, "ensure_personal_organization", ensure_organization
    )
    monkeypatch.setattr(identity_service, "write_account_profile", project_profile)
    monkeypatch.setattr(
        "ge_api.services.live_changes.notify_leaderboard_pages", notify_pages
    )
    workos = MagicMock(spec=WorkOSUsers)
    workos.get.return_value = profile
    repo = DatabasePrincipalRepository(
        sessions, workos_users=workos if write == "profile" else None
    )

    principal = await repo.resolve(PROVIDER, "user_alice", session_id="session_a")

    assert state_reads == 2
    allowed = revocation != "before_write"
    assert stored_writes == ([write] if allowed else [])
    assert guarded_writes == [write]
    assert (principal is not None) == (revocation == "other_session")
    assert session.add_all.call_count == int(allowed and write == "account")
    assert ensure_organization.await_count == int(allowed and write == "account")
    assert ensure_profile.await_count == int(allowed and write == "account")
    assert project_profile.await_count == int(allowed and write == "profile")
    assert notify_pages.await_count == int(allowed and write == "profile")


@pytest.mark.parametrize(
    "write_target", ["users", "identities"], ids=["email", "claim"]
)
@pytest.mark.parametrize("revoked", [True, False], ids=["revoked", "active"])
async def test_guarded_sign_in_distinguishes_revocation_from_a_noop(
    monkeypatch, write_target, revoked
):
    """Refuse a revocation after the principal read and allow a legitimate no-op."""
    sessions, session = mock_database()
    user = User(user_id="ge-alice", role=Role.CONTRIBUTOR, is_active=True)
    workos = MagicMock(spec=WorkOSUsers)
    workos.get.return_value = None
    attempted_writes = []
    stored_writes = []

    def write(statement):
        """Model the write result after revocation or an intervening update."""
        query = statement.compile(dialect=postgresql.dialect())
        sql = str(query)
        guard = "NOT (EXISTS"
        table = "users" if "UPDATE users" in sql else "identities"
        if statement.is_select:
            assert f"UPDATE {table}" in sql
            assert "THEN NULL" in sql
            guard = "NOT (SELECT identity_write_session.revoked"
        attempted_writes.append(table)
        if not revoked:
            # The email already matches or the lookup claim is inside its cooldown.
            return False
        if guard in sql and {PROVIDER, "session_a"} <= set(query.params.values()):
            return None
        stored_writes.append(table)
        return True

    async def execute(statement):
        """The principal query takes its snapshot before either write's outcome."""
        if statement.is_update:
            write(statement)
            return MagicMock()
        return MagicMock(one=lambda: (user.user_id, False), all=lambda: [(user, None)])

    session.execute.side_effect = execute
    session.scalar.side_effect = write
    monkeypatch.setattr(identity_service, "lock_user_identities", AsyncMock())

    repo = DatabasePrincipalRepository(
        sessions, workos_users=workos if write_target == "identities" else None
    )
    email = "signed@example.com" if write_target == "users" else None
    principal = await repo.resolve(
        PROVIDER, "user_alice", email=email, session_id="session_a"
    )

    assert attempted_writes == [write_target]
    assert stored_writes == []
    if revoked:
        assert principal is None
    else:
        assert principal is not None
        assert principal.user_id == user.user_id
    workos.get.assert_not_awaited()


async def test_scheduled_sync_applies_the_revocation_feed_and_reports_its_count(
    monkeypatch,
):
    """Apply a missed revocation from the scheduled feed and report its count."""
    sessions, session = mock_database()
    directory: dict[str, PeopleDirectoryState | None] = {"row": None}

    async def get(model, key, populate_existing=False, with_for_update=False):
        """The directory row is visible after its insert, as the database would show."""
        del key, populate_existing, with_for_update
        if model is PeopleDirectoryState:
            return directory["row"]
        return None

    async def execute(statement):
        """Keep a directory insert so the following lock can read it."""
        table = getattr(statement, "table", None)
        if getattr(table, "name", None) == "people_directory_state":
            params = statement.compile().params
            directory["row"] = PeopleDirectoryState(
                state_id=params["state_id"],
                owner_key=params["owner_key"],
                invitation_epoch=params["invitation_epoch"],
                interval_seconds=params["interval_seconds"],
                configured=params["configured"],
                checked_at=params.get("checked_at"),
            )
        return MagicMock()

    session.get.side_effect = get
    session.execute.side_effect = execute

    async def fetch(_, event, after):
        """Provide the revocation on the revocation feed's first page only."""
        assert after is None
        return {"user.deleted": [], "session.revoked": [revocation()]}[event]

    monkeypatch.setattr(WorkOSEventFeed, "_fetch", fetch)
    monkeypatch.setattr(
        DatabasePrincipalRepository,
        "recover_missing_profiles",
        AsyncMock(return_value=0),
    )

    assert await sync_identities(sessions, IDENTITY, "synthetic") == IdentitySync(
        0, 1, 0
    )
    insert = next(
        stmt
        for call in session.execute.await_args_list
        if (stmt := call.args[0]).is_insert and stmt.table.name == "session_revocations"
    )
    assert list(insert.compile().params.values()) == [PROVIDER, "session_a"]


@pytest.mark.parametrize(
    ("event_client", "request_sid", "blocked"),
    [
        (None, "session_a", True),
        (None, "session_b", False),
        ("client_other", "session_a", False),
    ],
)
async def test_feed_revocation_affects_only_the_matching_session(
    event_client, request_sid, blocked, monkeypatch
):
    """An unattributed revocation blocks its exact session, not another client."""
    sessions, session = mock_database()
    stored = set()
    event = revocation(client_id=event_client)
    if event_client is None:
        del event["context"]

    async def execute(statement):
        """Persist inserted session IDs and answer identity checks from that store."""
        query = statement.compile(dialect=postgresql.dialect())
        if statement.is_insert:
            if statement.table.name == SessionRevocation.__tablename__:
                stored.update(
                    value
                    for key, value in query.params.items()
                    if key.startswith("session_id")
                )
            return MagicMock()
        assert "session_revocations.session_id" in str(query)
        assert request_sid in query.params.values()
        return MagicMock(one=lambda: ("ge-alice", request_sid in stored))

    session.execute.side_effect = execute
    user = SimpleNamespace(user_id="ge-alice", email=None)
    principal = object()
    monkeypatch.setattr(identity_service, "lock_user_identities", AsyncMock())
    monkeypatch.setattr(
        identity_service,
        "_account_with_principal",
        AsyncMock(return_value=(user, principal)),
    )
    await IdentityLifecycle(sessions, PROVIDER).drain_revocations(
        AsyncMock(return_value=[SessionRevokedEvent.model_validate(event)])
    )
    result = await DatabasePrincipalRepository(sessions).resolve(
        PROVIDER, "user_alice", session_id=request_sid
    )
    assert result is (None if blocked else principal)


async def test_restored_cursor_replays_later_revocations_without_replacing_denials(
    monkeypatch,
):
    """An earlier snapshot catches up and refuses the newly revoked session."""
    sessions, session = mock_database()
    other_provider = PROVIDER.replace("client_test", "client_other")
    original_time = object()
    replay_time = object()
    stored = {
        (PROVIDER, "session_old"): original_time,
        (other_provider, "session_later"): original_time,
    }
    session.get.return_value = SimpleNamespace(event_id="event_restore")
    fetch = AsyncMock(
        return_value=[
            SessionRevokedEvent.model_validate(revocation("session_old", "event_old")),
            SessionRevokedEvent.model_validate(
                revocation("session_later", "event_later")
            ),
        ]
    )

    async def execute(statement):
        """Apply only the real insert and answer provider-scoped revocation checks."""
        query = statement.compile(dialect=postgresql.dialect())
        params = query.params
        if statement.is_insert:
            if statement.table.name == SessionRevocation.__tablename__:
                assert str(query).endswith("ON CONFLICT DO NOTHING")
                assert "created_at" not in str(query)
                for key, sid in params.items():
                    if key.startswith("session_id"):
                        stored.setdefault(
                            (params[key.replace("session_id", "provider")], sid),
                            replay_time,
                        )
            else:
                assert statement.table.name == SessionRevocationCursor.__tablename__
                assert params["event_id"] == "event_later"
            return MagicMock()
        assert "session_revocations.provider" in str(query)
        assert "session_revocations.session_id" in str(query)
        assert {PROVIDER, "session_later"} <= set(params.values())
        return MagicMock(
            one=lambda: ("ge-alice", (PROVIDER, "session_later") in stored)
        )

    session.execute.side_effect = execute
    principal = object()
    monkeypatch.setattr(identity_service, "lock_user_identities", AsyncMock())
    monkeypatch.setattr(
        identity_service,
        "_account_with_principal",
        AsyncMock(
            return_value=(SimpleNamespace(user_id="ge-alice", email=None), principal)
        ),
    )
    repo = DatabasePrincipalRepository(sessions)
    assert (
        await repo.resolve(PROVIDER, "user_alice", session_id="session_later")
        is principal
    )
    await IdentityLifecycle(sessions, PROVIDER).drain_revocations(fetch)
    fetch.assert_awaited_once_with("event_restore")
    assert stored == {
        (PROVIDER, "session_old"): original_time,
        (other_provider, "session_later"): original_time,
        (PROVIDER, "session_later"): replay_time,
    }
    assert (
        await repo.resolve(PROVIDER, "user_alice", session_id="session_later") is None
    )


async def test_unattributed_webhook_requires_the_revocation_to_be_durable():
    """An unattributed hint retries when its session is not in the feed yet."""
    payload = revocation()
    del payload["context"]
    body = json.dumps(payload).encode()
    lifecycle = SimpleNamespace(
        drain_revocations=AsyncMock(), session_is_revoked=AsyncMock(return_value=False)
    )
    hint = SimpleNamespace(
        body=body,
        client_id="client_test",
        lifecycle=lifecycle,
        feed=SimpleNamespace(fetch_revocations=AsyncMock()),
    )
    from ge_api.routers.workos_webhook import _drain_revocations

    assert await _drain_revocations(hint) == 503


async def test_feed_uses_client_scoped_idempotent_inserts_and_its_own_cursor():
    """Store unattributed sessions, skip foreign clients, and advance the cursor."""

    def respond(request):
        """Check the authenticated feed request and serve a mixed event page."""
        assert request.url.host == "api.workos.com"
        assert request.url.path == "/events"
        assert request.headers["authorization"] == "Bearer synthetic"
        assert dict(request.url.params) == {
            "events": "session.revoked",
            "limit": "100",
            "order": "asc",
            "after": "event_previous",
        }
        unscoped = revocation("session_unscoped", "event_unscoped")
        del unscoped["context"]
        return httpx.Response(
            200,
            json={
                "data": [
                    unscoped,
                    revocation("session_null", "event_null", None),
                    revocation(),
                    revocation(event_id="event_duplicate"),
                    revocation("session_other", "event_last", "client_other"),
                ]
            },
        )

    sessions, session = mock_database()
    session.get.return_value = SimpleNamespace(event_id="event_previous")
    feed = WorkOSEventFeed("synthetic", transport=httpx.MockTransport(respond))

    await IdentityLifecycle(sessions, PROVIDER).drain_revocations(
        feed.fetch_revocations
    )

    session.get.assert_awaited_once_with(SessionRevocationCursor, PROVIDER)
    insert, advance = (
        call.args[0].compile(dialect=postgresql.dialect())
        for call in session.execute.await_args_list
    )
    assert str(insert).startswith("INSERT INTO session_revocations")
    assert list(insert.params.values()) == [
        PROVIDER,
        "session_a",
        PROVIDER,
        "session_null",
        PROVIDER,
        "session_unscoped",
    ]
    assert str(insert).endswith("ON CONFLICT DO NOTHING")
    assert "event_last" in advance.params.values()
    assert "event_previous" in advance.params.values()
    assert "WHERE session_revocation_cursors.event_id" in str(advance)
    session.begin.assert_called_once()
    session.begin.return_value.__aexit__.assert_awaited_once_with(None, None, None)


async def test_retry_reads_same_cursor_if_insert_fails():
    """A failed write leaves the event position available for retry."""
    sessions, session = mock_database()
    session.execute.side_effect = [
        OperationalError(None, None, RuntimeError("write failed")),
        None,
        None,
    ]
    fetch = AsyncMock(return_value=[SessionRevokedEvent.model_validate(revocation())])
    lifecycle = IdentityLifecycle(sessions, PROVIDER)

    with pytest.raises(OperationalError):
        await lifecycle.drain_revocations(fetch)
    session.execute.assert_awaited_once()
    await lifecycle.drain_revocations(fetch)

    assert [call.args for call in fetch.await_args_list] == [(None,), (None,)]
    assert session.execute.await_count == 3


@pytest.mark.parametrize("initial_cursor", [None, "event_before"])
async def test_overlapping_revocation_pages_preserve_the_newer_cursor(initial_cursor):
    """A late page with a duplicate session neither rewinds nor duplicates state."""
    sessions, session = mock_database()
    cursor = initial_cursor
    revoked = set()
    lifecycle = IdentityLifecycle(sessions, PROVIDER)

    async def get_cursor(model, provider):
        """Allow only the page cursor read, never a sid existence check."""
        assert (model, provider) == (SessionRevocationCursor, PROVIDER)
        return SimpleNamespace(event_id=cursor) if cursor is not None else None

    async def execute(statement):
        """Apply the actual statements' conflict clauses to the mocked store."""
        nonlocal cursor
        query = statement.compile(dialect=postgresql.dialect())
        params = query.params
        if statement.table.name == SessionRevocation.__tablename__:
            assert "ON CONFLICT DO NOTHING" in str(query)
            revoked.update(
                (params[key.replace("session_id", "provider")], value)
                for key, value in params.items()
                if key.startswith("session_id")
            )
            return
        operator = "IS NULL" if initial_cursor is None else "="
        assert f"WHERE session_revocation_cursors.event_id {operator}" in str(query)
        if cursor is None or params.get("event_id_1") == cursor:
            cursor = params["event_id"]

    async def newer_page(after):
        """Finish a newer page before the older catch-up can apply its response."""
        assert after == initial_cursor
        return [
            SessionRevokedEvent.model_validate(revocation("session_a", "event_b")),
            SessionRevokedEvent.model_validate(revocation("session_b", "event_c")),
        ]

    async def older_page(after):
        """Return an older page after the concurrent catch-up commits."""
        assert after == initial_cursor
        await lifecycle.drain_revocations(newer_page)
        return [SessionRevokedEvent.model_validate(revocation("session_a", "event_a"))]

    session.get.side_effect = get_cursor
    session.execute.side_effect = execute
    await lifecycle.drain_revocations(older_page)

    assert cursor == "event_c"
    assert revoked == {(PROVIDER, "session_a"), (PROVIDER, "session_b")}
    assert session.get.await_count == 2
    assert session.execute.await_count == 4


async def test_recovery_reads_past_a_full_page_of_other_applications(monkeypatch):
    """Recovery reaches a matching revocation on a later page."""
    monkeypatch.setattr("ge_api.services.identity_lifecycle.PAGE_SIZE", 2)
    sessions, session = mock_database()
    session.get.side_effect = [None, SimpleNamespace(event_id="event_second")]
    fetch = AsyncMock(
        side_effect=[
            [
                SessionRevokedEvent.model_validate(
                    revocation("session_other", "event_first", "client_other")
                ),
                SessionRevokedEvent.model_validate(
                    revocation("session_another", "event_second", "client_other")
                ),
            ],
            [SessionRevokedEvent.model_validate(revocation())],
        ]
    )

    assert await IdentityLifecycle(sessions, PROVIDER).drain_revocations(fetch) == 1
    assert [call.args for call in fetch.await_args_list] == [(None,), ("event_second",)]
    assert [call.args[0].table.name for call in session.execute.await_args_list] == [
        "session_revocation_cursors",
        "session_revocations",
        "session_revocation_cursors",
    ]


async def test_full_revocation_page_at_the_current_cursor_stops_the_drain(monkeypatch):
    """A full page whose last event repeats the cursor ends this catch-up."""
    monkeypatch.setattr("ge_api.services.identity_lifecycle.PAGE_SIZE", 2)
    sessions, session = mock_database()
    session.get.return_value = SimpleNamespace(event_id="event_previous")
    rows = [
        SessionRevokedEvent.model_validate(revocation("session_a", "event_a")),
        SessionRevokedEvent.model_validate(revocation("session_b", "event_previous")),
    ]
    fetch = AsyncMock(side_effect=[rows])

    assert await IdentityLifecycle(sessions, PROVIDER).drain_revocations(fetch) == 2
    fetch.assert_awaited_once_with("event_previous")


@pytest.mark.parametrize(
    ("client_id", "valid_signature", "persisted", "malformed", "expected"),
    [
        ("client_test", True, True, None, 200),
        ("client_test", True, False, None, 503),
        ("client_test", False, False, None, 401),
        ("client_other", True, False, None, 200),
        (None, True, False, None, 503),
        (None, True, True, None, 200),
        ("client_test", True, False, "event", 400),
        ("client_test", True, False, "session", 400),
    ],
)
async def test_webhook_acks_matching_revocation_only_after_it_is_durable(
    client_id,
    valid_signature,
    persisted,
    malformed,
    expected,
    monkeypatch,
):
    """Signed matching or unattributed deliveries require durable revocations."""
    payload = revocation(client_id=client_id)
    if malformed == "event":
        del payload["id"]
    elif malformed == "session":
        payload["data"]["id"] = "invalid"
    body = json.dumps(payload).encode()
    stamp = "1700000000000"
    signature = hmac.new(b"synthetic", stamp.encode() + b"." + body, hashlib.sha256)
    header = f"t={stamp},v1={signature.hexdigest() if valid_signature else 'bad'}"
    storage, session = mock_database()
    session.get.side_effect = [None, object() if persisted else None]
    fetch = AsyncMock(return_value=[])
    monkeypatch.setattr(WorkOSEventFeed, "fetch_revocations", fetch)
    request = SimpleNamespace(
        body=AsyncMock(return_value=body),
        headers={"workos-signature": header},
        app=SimpleNamespace(state=SimpleNamespace(sessionmaker=storage)),
    )
    api = ApiSettings(workos_webhook_secret="synthetic", workos_api_key="synthetic")
    services = SimpleNamespace(settings=SimpleNamespace(identity=IDENTITY))

    if expected in (400, 401):
        with pytest.raises(HTTPException) as failure:
            await workos_webhook(request, api, services)
        response = failure.value
    else:
        response = await workos_webhook(request, api, services)
    assert response.status_code == expected
    assert not hasattr(request.app.state, "workos_webhook_lock")
    if expected == 503 or (expected == 200 and client_id in ("client_test", None)):
        fetch.assert_awaited_once_with(None)
        session.get.assert_awaited_with(SessionRevocation, (PROVIDER, "session_a"))
    else:
        fetch.assert_not_awaited()
        session.get.assert_not_awaited()


@pytest.mark.parametrize(
    "header",
    [
        "",
        "v1=abc",
        "t=not-digits,v1=abc",
        "t=1700000000000,v1=",
        "t=\u0663\u0664,v1=abc",
        "t=1700000000000,v1=\u00e9",
    ],
)
def test_workos_signature_rejects_malformed_headers(header: str) -> None:
    """Malformed or non-ASCII timestamp/signature headers fail verification."""
    assert signature_matches("synthetic-secret", header, b'{"event":"x"}') is False


def test_workos_signature_rejects_non_ascii_digits_with_matching_hmac() -> None:
    """A non-ASCII digit timestamp still fails even if v1 matches its HMAC."""
    body = b'{"event":"x"}'
    stamp = "\u0663\u0664"
    digest = hmac.new(b"synthetic-secret", f"{stamp}.".encode() + body, hashlib.sha256)
    header = f"t={stamp},v1={digest.hexdigest()}"
    assert signature_matches("synthetic-secret", header, body) is False


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        (b"not-json", None),
        (b"[]", None),
        (b'{"event": 123}', None),
        (b"{}", None),
        (b'{"event": "session.revoked"}', "session.revoked"),
    ],
)
def test_workos_event_type_handles_invalid_and_valid_payloads(
    body: bytes, expected: str | None
) -> None:
    """event_type returns the event string only when the JSON object carries one."""
    assert event_type(body) == expected
