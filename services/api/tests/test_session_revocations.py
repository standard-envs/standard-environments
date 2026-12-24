"""A revoked session is refused at every read and write of a sign-in."""

import importlib.util
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from ge_api.db.tables.identity import SessionRevocation, User
from ge_api.services import identity as identity_service
from ge_api.services.identity import DatabasePrincipalRepository
from ge_core.ports.identity import ProfileSource, Role

PROVIDER = "oidc:https://api.workos.com/:client_test"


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
        """Let the revocation commit while the provider prepares its answer."""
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
        sessions, profiles=SimpleNamespace(get=get_profile)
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
    profile = SimpleNamespace(
        first_name="Alice", last_name="Example", verified_email=None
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
    source = MagicMock(spec=ProfileSource)
    source.get.return_value = profile
    repo = DatabasePrincipalRepository(
        sessions, profiles=source if write == "profile" else None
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
    source = MagicMock(spec=ProfileSource)
    source.get.return_value = None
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
        sessions, profiles=source if write_target == "identities" else None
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
    source.get.assert_not_awaited()
