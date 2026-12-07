"""The stored People list keeps a write that landed while WorkOS was answering."""

import hashlib
import hmac
import inspect
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException
from pydantic import SecretStr

from ge_api.db.tables.identity import IdentityEventCursor, PeopleDirectoryState
from ge_api.routers.workos_webhook import _drain_deletions, _Hint, workos_webhook
from ge_api.services.identity import DatabasePrincipalRepository
from ge_api.services.identity_lifecycle import IdentityLifecycle
from ge_api.services.identity_sync import sync_identities
from ge_api.services.people import (
    invitation_epoch,
    store_directory_state,
    store_invitation,
    store_pending_list,
)
from ge_api.services.workos_invitations import (
    Invitation,
    InvitationRefused,
    InvitationsUnavailable,
)
from ge_core.config import IdentitySettings

INVITE = Invitation(
    id="invitation_01TEST",
    email="friend@example.com",
    state="pending",
    expires_at=datetime(2026, 12, 3, tzinfo=UTC),
    created_at=datetime(2026, 12, 2, tzinfo=UTC),
)
IDENTITY = IdentitySettings(
    workos_client_id="client_test", oidc_issuer="https://api.workos.com/"
)


class Session:
    """A session that records statements and holds one directory row."""

    def __init__(self, epoch: int | None) -> None:
        """Hold no row when `epoch` is None."""
        self.statements: list[object] = []
        self.invitations: list[object] = []
        self.committed: PeopleDirectoryState | None = None
        self.cursor: SimpleNamespace | None = None
        self.state = (
            None
            if epoch is None
            else PeopleDirectoryState(
                state_id="directory",
                owner_key="audience:owner",
                invitation_epoch=epoch,
                interval_seconds=300,
                configured=True,
            )
        )

    async def get(self, model, key, populate_existing=False, with_for_update=False):
        """Return the locked directory row, or the cursor when that is asked."""
        del key, with_for_update
        if model is IdentityEventCursor:
            return self.cursor
        if populate_existing and self.committed is not None:
            self.state = self.committed
        return self.state

    async def execute(self, statement):
        """Remember one statement. A directory insert fills a missing row."""
        self.statements.append(statement)
        table = getattr(statement, "table", None)
        name = getattr(table, "name", None)
        if name != "people_directory_state" or self.state is not None:
            return
        params = statement.compile().params
        self.state = PeopleDirectoryState(
            state_id="directory",
            owner_key=params.get("owner_key", "audience:owner"),
            invitation_epoch=params.get("invitation_epoch", 0),
            snapshot_issued=params.get("snapshot_issued", 0),
            snapshot_stored=params.get("snapshot_stored", 0),
            interval_seconds=params.get("interval_seconds", 300),
            configured=bool(params.get("configured", False)),
            checked_at=params.get("checked_at"),
        )

    def add(self, row) -> None:
        """Accept a new directory row. Invitation rows are not the directory."""
        if isinstance(row, PeopleDirectoryState):
            self.state = row

    def add_all(self, rows) -> None:
        """Keep the invitation rows a replacement stored."""
        self.invitations = list(rows)

    async def flush(self) -> None:
        """The invitation route flushes after it stores the list."""


def _replaced(session: Session) -> bool:
    """Whether the session was asked to delete the stored invitation list."""
    return any(
        getattr(getattr(statement, "table", None), "name", None) == "people_invitations"
        for statement in session.statements
    )


async def test_a_write_during_the_fetch_is_not_replaced() -> None:
    """An invitation stored after the fetch started stays in the list."""
    session = Session(epoch=2)
    await store_directory_state(
        session,
        provider=None,
        configured=True,
        interval_seconds=300,
        pending=[INVITE],
        replace_epoch=1,
    )
    assert not _replaced(session)
    assert session.state is not None
    assert session.state.invitation_epoch == 2


async def test_a_current_fetch_replaces_the_stored_list() -> None:
    """A fetch that no write interrupted becomes the stored list."""
    session = Session(epoch=1)
    await store_directory_state(
        session,
        provider=None,
        configured=True,
        interval_seconds=300,
        pending=[INVITE],
        replace_epoch=1,
    )
    assert _replaced(session)
    assert [row.email for row in session.invitations] == [INVITE.email]


async def test_an_invitation_list_stores_without_an_oidc_issuer() -> None:
    """Listing invitations does not require the OIDC client the cursor uses."""
    session = Session(epoch=None)
    await store_pending_list(
        session, SimpleNamespace(workos_client_id="", oidc_issuer=""), 300, [INVITE]
    )
    assert _replaced(session)


async def test_a_stored_invitation_advances_the_epoch() -> None:
    """A send or revoke moves the count a fetch in flight has to match."""
    session = Session(epoch=1)
    await store_invitation(session, INVITE, identity=IDENTITY, interval_seconds=300)
    assert session.state is not None
    assert session.state.invitation_epoch == 2


async def test_a_fetch_sees_an_epoch_committed_on_the_cached_row() -> None:
    """The list store reads the committed count, not the row it loaded earlier."""
    session = Session(epoch=1)
    assert await invitation_epoch(session) == 1
    session.committed = PeopleDirectoryState(
        state_id="directory",
        owner_key="audience:owner",
        invitation_epoch=2,
        interval_seconds=300,
        configured=True,
    )
    await store_directory_state(
        session,
        provider=None,
        configured=True,
        interval_seconds=300,
        pending=[INVITE],
        replace_epoch=1,
    )
    assert not _replaced(session)


async def test_a_first_invitation_is_kept_when_the_list_arrives() -> None:
    """A send before any directory row exists still blocks that fetch's replace."""
    session = Session(epoch=None)
    await store_invitation(session, INVITE, identity=IDENTITY, interval_seconds=300)
    assert session.state is not None
    assert session.state.invitation_epoch == 1
    assert session.state.configured is True
    session.statements.clear()
    await store_directory_state(
        session,
        provider=None,
        configured=True,
        interval_seconds=300,
        pending=[],
        replace_epoch=0,
    )
    assert not _replaced(session)


@pytest.mark.parametrize(
    "error",
    [InvitationRefused("no"), InvitationsUnavailable("timeout")],
    ids=["refused", "unavailable"],
)
async def test_a_refused_invitation_fetch_keeps_the_stored_list(
    monkeypatch,
    caplog: pytest.LogCaptureFixture,
    error: InvitationRefused | InvitationsUnavailable,
) -> None:
    """A WorkOS refusal or outage stores the cursor, leaves the list, and raises."""
    session = MagicMock()
    session.__aenter__.return_value = session
    session.begin.return_value = session
    session.get = AsyncMock(
        return_value=PeopleDirectoryState(
            state_id="directory",
            owner_key="audience:owner",
            invitation_epoch=1,
            interval_seconds=300,
            configured=True,
        )
    )
    session.execute = AsyncMock()
    sessions = MagicMock(return_value=session)
    monkeypatch.setattr(IdentityLifecycle, "drain", AsyncMock(return_value=0))
    monkeypatch.setattr(
        IdentityLifecycle, "drain_revocations", AsyncMock(return_value=0)
    )
    monkeypatch.setattr(
        DatabasePrincipalRepository,
        "recover_missing_profiles",
        AsyncMock(return_value=0),
    )
    failed = AsyncMock(side_effect=error)
    invitations = SimpleNamespace(pending=failed)
    with caplog.at_level("WARNING"), pytest.raises(type(error)):
        await sync_identities(sessions, IDENTITY, "synthetic", invitations=invitations)
    tables = [
        getattr(getattr(call.args[0], "table", None), "name", None)
        for call in session.execute.await_args_list
    ]
    assert "people_invitations" not in tables
    assert "left the stored invitation list" in caplog.text


async def test_a_deletion_webhook_copies_the_cursor_onto_the_directory() -> None:
    """A webhook catch-up moves the directory timestamp with the deletion cursor."""
    checked = datetime(2026, 12, 2, tzinfo=UTC)
    session = Session(epoch=1)
    cursor = SimpleNamespace(checked_at=checked)

    async def get(model, key, **_kwargs):
        """Return the cursor or the directory row, whichever was asked."""
        del key
        if model is IdentityEventCursor:
            return cursor
        return session.state

    session.get = get
    holder = MagicMock()
    holder.__aenter__.return_value = session
    session.begin = lambda: holder
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace()))
    hint = _Hint(
        request=request,
        body=b"",
        client_id="client_test",
        lifecycle=SimpleNamespace(drain=AsyncMock(return_value=1)),
        feed=SimpleNamespace(fetch=AsyncMock()),
        sessions=MagicMock(return_value=holder),
        provider="oidc:https://api.workos.com/:client_test",
        configured=True,
        interval_seconds=300,
    )
    assert await _drain_deletions(hint) == 200
    assert session.state is not None
    assert session.state.checked_at == checked


async def test_a_bad_oidc_config_answers_503_for_a_signed_webhook() -> None:
    """A signed hint with a bad OIDC config is the logged 503, not an open 500."""
    body = b'{"event":"user.deleted"}'
    secret = "synthetic"
    signed = b"1." + body
    digest = hmac.new(secret.encode(), signed, hashlib.sha256).hexdigest()
    request = MagicMock()
    request.body = AsyncMock(return_value=body)
    request.headers = {"workos-signature": f"t=1, v1={digest}"}
    request.app.state = SimpleNamespace()
    api = SimpleNamespace(
        workos_webhook_secret=SecretStr(secret),
        workos_api_key=SecretStr("sk_test"),
        identity_sync_interval_seconds=300,
    )
    identity = IdentitySettings(workos_client_id="bad", oidc_issuer="http://insecure")
    services = SimpleNamespace(settings=SimpleNamespace(identity=identity))
    with pytest.raises(HTTPException) as caught:
        await workos_webhook(request, api, services)
    assert caught.value.status_code == 503


async def test_an_unversioned_read_does_not_replace_a_stored_snapshot() -> None:
    """A page read, which carries no token, does not replace a stored snapshot."""
    session = Session(epoch=1)
    session.state.snapshot_stored = 2
    await store_directory_state(
        session,
        provider=None,
        configured=True,
        interval_seconds=300,
        pending=[INVITE],
        replace_epoch=1,
    )
    assert not _replaced(session)


async def test_a_page_read_after_a_send_keeps_the_stored_invitation() -> None:
    """A send's row stays when a later page read has no snapshot token."""
    session = Session(epoch=1)
    session.state.snapshot_stored = 1
    await store_invitation(session, INVITE, identity=IDENTITY, interval_seconds=300)
    written = len(session.statements)
    await store_directory_state(
        session,
        provider=None,
        configured=True,
        interval_seconds=300,
        pending=[],
        replace_epoch=session.state.invitation_epoch,
    )
    assert not any(
        getattr(getattr(statement, "table", None), "name", None) == "people_invitations"
        for statement in session.statements[written:]
    )


async def test_an_older_snapshot_does_not_replace_a_newer_list() -> None:
    """A fetch that started first cannot put its list back after a later one stored."""
    session = Session(epoch=1)
    session.state.snapshot_stored = 2
    await store_directory_state(
        session,
        provider=None,
        configured=True,
        interval_seconds=300,
        pending=[INVITE],
        replace_epoch=1,
        snapshot_token=1,
    )
    assert not _replaced(session)


async def test_a_later_snapshot_replaces_the_list_and_keeps_its_token() -> None:
    """The fetch that started later becomes the stored list."""
    session = Session(epoch=1)
    session.state.snapshot_stored = 1
    await store_directory_state(
        session,
        provider=None,
        configured=True,
        interval_seconds=300,
        pending=[INVITE],
        replace_epoch=1,
        snapshot_token=2,
    )
    assert _replaced(session)
    assert session.state.snapshot_stored == 2


async def test_an_older_cursor_does_not_move_the_sync_time_backward() -> None:
    """A directory write keeps a sync time that is already newer than its cursor."""
    session = Session(epoch=1)
    newer = datetime(2026, 12, 2, 12, tzinfo=UTC)
    session.state.checked_at = newer
    session.cursor = SimpleNamespace(checked_at=datetime(2026, 12, 2, 11, tzinfo=UTC))
    await store_directory_state(
        session,
        provider="workos",
        configured=True,
        interval_seconds=300,
        pending=None,
    )
    assert session.state.checked_at == newer


def test_a_user_row_update_does_not_write_has_identity() -> None:
    """The identity trigger owns `has_identity` after the directory row exists."""
    path = (
        Path(__file__).parents[1]
        / "migrations"
        / "versions"
        / "20261202_people_snapshot_order.py"
    )
    text = path.read_text()
    update = text.split("ON CONFLICT", 1)[1].split("RETURN NEW", 1)[0]
    assert "has_identity" not in update
    assert "EXISTS" in text.split("ON CONFLICT", 1)[0]
    upgrade = text.split("def upgrade", 1)[1].split("def downgrade", 1)[0]
    assert "UPDATE people_directory_rows" in upgrade
    assert "EXISTS (SELECT 1 FROM identities" in upgrade
    lock = "LOCK TABLE people_directory_rows IN SHARE ROW EXCLUSIVE MODE"
    assert lock in upgrade
    assert upgrade.index(lock) < upgrade.index("UPDATE people_directory_rows")


def test_a_seeded_directory_keeps_its_cursor_check_time() -> None:
    """A configured install keeps the deletion warning from its cursor."""
    path = (
        Path(__file__).parents[1]
        / "migrations"
        / "versions"
        / "20261202_people_snapshot_order.py"
    )
    upgrade = path.read_text().split("def upgrade", 1)[1].split("def downgrade", 1)[0]
    assert "SET configured = false" not in upgrade
    assert "SET checked_at = cursor.checked_at" in upgrade
    assert "HAVING count(*) = 1" in upgrade
    assert "ORDER BY checked_at DESC" not in upgrade
    assert "state.checked_at IS NULL" in upgrade
    assert "cursor.checked_at IS NOT NULL" in upgrade
    assert upgrade.index("SET checked_at = cursor.checked_at") < upgrade.index(
        "LOCK TABLE"
    )


def test_a_downgrade_does_not_mark_an_unchecked_directory_configured() -> None:
    """A page read can store an unconfigured directory with no check time.

    Downgrade must not turn that row into a never-run deletion warning.
    """
    path = (
        Path(__file__).parents[1]
        / "migrations"
        / "versions"
        / "20261202_people_snapshot_order.py"
    )
    downgrade = path.read_text().split("def downgrade", 1)[1]
    assert "SET configured = true" not in downgrade


async def test_a_page_read_does_not_issue_a_snapshot_token(monkeypatch) -> None:
    """Opening the invitation list does not advance the sync's snapshot token."""
    issued: list[object] = []

    async def begin(session: object) -> tuple[int, int]:
        """Record a token the page read must not ask for."""
        issued.append(session)
        return 1, 1

    monkeypatch.setattr("ge_api.services.people.begin_invitation_snapshot", begin)
    import ge_api.routers.people as people_router

    if hasattr(people_router, "begin_invitation_snapshot"):
        monkeypatch.setattr(people_router, "begin_invitation_snapshot", begin)
    session = Session(epoch=1)
    invitations = SimpleNamespace(pending=AsyncMock(return_value=[]))
    services = SimpleNamespace(settings=SimpleNamespace(identity=IDENTITY))
    api = SimpleNamespace(identity_sync_interval_seconds=300)
    await people_router.read_invitations(None, invitations, session, services, api)
    assert issued == []
    assert "snapshot_token" not in inspect.signature(store_pending_list).parameters
    assert session.state is not None
    assert (session.state.snapshot_issued or 0) == 0


async def test_a_sync_that_calls_workos_issues_a_snapshot_token(monkeypatch) -> None:
    """The identity sync takes the next token only because it asks WorkOS."""
    session = Session(epoch=1)
    holder = MagicMock()
    holder.__aenter__.return_value = session
    holder.__aexit__ = AsyncMock(return_value=None)
    session.begin = lambda: holder
    sessions = MagicMock(return_value=holder)
    monkeypatch.setattr(IdentityLifecycle, "drain", AsyncMock(return_value=0))
    monkeypatch.setattr(
        IdentityLifecycle, "drain_revocations", AsyncMock(return_value=0)
    )
    monkeypatch.setattr(
        DatabasePrincipalRepository,
        "recover_missing_profiles",
        AsyncMock(return_value=0),
    )
    asked = SimpleNamespace(pending=AsyncMock(return_value=[INVITE]))
    await sync_identities(sessions, IDENTITY, "synthetic", invitations=asked)
    assert session.state is not None
    assert session.state.snapshot_issued == 1
    assert session.state.snapshot_stored == 1
    # Review finding (concurrent sessions should prove the row lock), left as is:
    # a mock session cannot take PostgreSQL's FOR UPDATE, and this suite does not
    # build a database row. begin_invitation_snapshot locks the directory row
    # before it increments snapshot_issued.
    await sync_identities(sessions, IDENTITY, "synthetic", invitations=asked)
    assert session.state.snapshot_issued == 2
    assert session.state.snapshot_stored == 2
    skipped = Session(epoch=1)
    holder.__aenter__.return_value = skipped
    skipped.begin = lambda: holder
    await sync_identities(sessions, IDENTITY, "synthetic", invitations=None)
    assert (skipped.state.snapshot_issued or 0) == 0
