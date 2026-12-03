"""Credential display fields are written with their owning metadata changes."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession

from ge_api.db.tables import UserCredential
from ge_api.services.credentials import (
    CredentialUnusable,
    _starts_machines,
    assert_usable_for_run,
    credential_requirements_for_agents,
    preflight_probe,
    refresh_due,
)
from ge_core.credentials.live_probe import ProbeResult, ProbeVerdict
from ge_core.models.credential import (
    CredentialHealth,
    CredentialKind,
    CredentialProvider,
    CredentialRole,
)

NOW = datetime(2026, 12, 2, 12, tzinfo=UTC)


def credential_row() -> UserCredential:
    """Return a detached, runnable credential with an existing display projection."""
    return UserCredential(
        credential_id=uuid4(),
        user_id="owner",
        provider=CredentialProvider.OPENAI,
        kind=CredentialKind.API_KEY,
        label="OpenAI key",
        secret_ref="secret:synthetic",
        expires_at=NOW + timedelta(days=3),
        revoked_at=None,
        display_health=CredentialHealth.VALID,
        display_unusable_reason=None,
        display_next_at=NOW + timedelta(days=2),
        display_generation=uuid4(),
    )


class ReturningResult:
    """Expose the row returned by a mocked SQLAlchemy update."""

    def __init__(self, row: dict[str, object] | None) -> None:
        """Store the mocked RETURNING row."""
        self.row = row

    def mappings(self) -> ReturningResult:
        """Match SQLAlchemy's result mapping interface."""
        return self

    def one_or_none(self) -> dict[str, object] | None:
        """Return a row only when the conditional update won."""
        return self.row


def mocked_connection(
    rows: list[dict[str, object] | None], events: list[object]
) -> AsyncMock:
    """Build a context-managed connection that records updates and commit order."""
    connection = AsyncMock(spec=AsyncConnection)
    connection.__aenter__.return_value = connection

    async def execute(statement: object) -> ReturningResult:
        """Record each statement and return its scripted result."""
        events.append(statement)
        return ReturningResult(rows.pop(0))

    async def commit() -> None:
        """Record the independent transaction commit."""
        events.append("commit")

    connection.execute.side_effect = execute
    connection.commit.side_effect = commit
    return connection


def mock_preflight_dependencies(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the refusal test on the mocked database path without side effects."""
    from ge_api.services import credentials as service

    monkeypatch.setattr(service, "_mark_chats_on", AsyncMock(return_value=False))
    monkeypatch.setattr(service, "_cut_runs", AsyncMock(return_value=False))
    monkeypatch.setattr(service, "wake_dispatcher", MagicMock())
    monkeypatch.setattr(service, "start_gateway_cleanup", MagicMock())


@pytest.mark.anyio
async def test_probe_refusal_commits_revoked_display_on_independent_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The refusal commits revoked health and reason before the request rolls back."""
    from ge_api.services import credentials as service

    row = credential_row()
    original_generation = row.display_generation
    events: list[object] = []
    returned = {
        "provider": row.provider,
        "kind": row.kind,
        "label": row.label,
        "expires_at": row.expires_at,
        "revoked_at": NOW,
    }
    connection = mocked_connection([None, returned, None], events)
    engine = MagicMock(spec=AsyncEngine)
    engine.connect.return_value = connection
    session = AsyncMock(spec=AsyncSession)
    session.bind = engine
    session.get.return_value = row
    store = AsyncMock()
    store.get.return_value = "synthetic-secret"
    monkeypatch.setattr(
        service,
        "probe_credential",
        AsyncMock(return_value=ProbeResult(ProbeVerdict.REJECTED, "401")),
    )
    mock_preflight_dependencies(monkeypatch)

    with pytest.raises(CredentialUnusable, match="was rejected"):
        await preflight_probe(
            session,
            store,
            user_id="owner",
            credential_ids=[row.credential_id],
            now=NOW,
            http=AsyncMock(),
        )

    statements = events[:-1]
    assert len(statements) == 3
    display_write = statements[2]
    assert isinstance(display_write, sa.Update)
    params = display_write.compile().params
    assert params["display_health"] == "revoked"
    assert params["display_unusable_reason"] == (
        f"credential 'OpenAI key' was revoked at {NOW.isoformat()}"
    )
    assert params["display_next_at"] is None
    assert isinstance(params["display_generation"], UUID)
    assert events[-2] is display_write
    assert events[-1] == "commit"
    connection.commit.assert_awaited_once()
    connection.rollback.assert_not_awaited()
    assert row.revoked_at == NOW
    assert row.display_health == "revoked"
    assert row.display_unusable_reason == params["display_unusable_reason"]
    assert row.display_next_at is None
    assert row.display_generation != original_generation
    session.flush.assert_awaited_once()


@pytest.mark.anyio
async def test_probe_refusal_does_not_write_stale_display_after_concurrent_revoke(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A conditional update loser leaves the stale identity-map projection untouched."""
    from ge_api.services import credentials as service

    row = credential_row()
    original_generation = row.display_generation
    events: list[object] = []
    connection = mocked_connection([None, None], events)
    engine = MagicMock(spec=AsyncEngine)
    engine.connect.return_value = connection
    session = AsyncMock(spec=AsyncSession)
    session.bind = engine
    session.get.return_value = row
    store = AsyncMock()
    store.get.return_value = "synthetic-secret"
    monkeypatch.setattr(
        service,
        "probe_credential",
        AsyncMock(return_value=ProbeResult(ProbeVerdict.REJECTED, "401")),
    )
    mock_preflight_dependencies(monkeypatch)

    with pytest.raises(CredentialUnusable, match="was rejected"):
        await preflight_probe(
            session,
            store,
            user_id="owner",
            credential_ids=[row.credential_id],
            now=NOW,
            http=AsyncMock(),
        )

    statements = events[:-1]
    assert len(statements) == 2
    assert isinstance(statements[1], sa.Update)
    assert "revoked_at IS NULL" in str(statements[1])
    assert events[-1] == "commit"
    connection.commit.assert_awaited_once()
    assert row.revoked_at is None
    assert row.display_health == "valid"
    assert row.display_unusable_reason is None
    assert row.display_next_at == NOW + timedelta(days=2)
    assert row.display_generation == original_generation
    session.flush.assert_awaited_once()


@pytest.mark.anyio
async def test_rename_recomputes_health_and_next_transition(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A label edit refreshes stored display fields using the service's write seam."""
    from ge_api.services import credentials as service

    class FrozenDateTime(datetime):
        """Return the test clock to the credential writer."""

        @classmethod
        def now(cls, tz: object = None) -> datetime:
            """Keep deadline calculation deterministic."""
            return NOW if tz is not None else NOW.replace(tzinfo=None)

    row = credential_row()
    original_generation = row.display_generation
    session = AsyncMock(spec=AsyncSession)
    session.get.return_value = row
    monkeypatch.setattr(service, "datetime", FrozenDateTime)
    monkeypatch.setattr(service, "lock_secret_registry", AsyncMock())
    monkeypatch.setattr(service, "_reject_taken_name", AsyncMock())

    renamed = await service.rename_credential(
        session,
        credential_id=row.credential_id,
        user_id="owner",
        label="Renamed OpenAI key",
    )

    assert renamed is row
    assert row.label == "Renamed OpenAI key"
    assert row.display_health == "valid"
    assert row.display_unusable_reason is None
    assert row.display_next_at == NOW + timedelta(days=2)
    assert row.display_generation != original_generation
    session.refresh.assert_awaited_once_with(row, with_for_update=True)
    session.flush.assert_awaited_once()


@pytest.mark.anyio
async def test_registration_projects_display_before_owning_flush(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A new row reaches its flush with health and the next boundary stored."""
    from ge_api.services import credentials as service

    expiry = datetime.now(UTC) + timedelta(days=3)
    session = AsyncMock(spec=AsyncSession)
    session.add = MagicMock()

    async def check_flush() -> None:
        """Assert projection fields exist at the writer's flush boundary."""
        row = session.add.call_args.args[0]
        assert row.display_health == "valid"
        assert row.display_unusable_reason is None
        assert row.display_next_at == expiry - timedelta(days=1)
        assert isinstance(row.display_generation, UUID)

    session.flush.side_effect = check_flush
    store = AsyncMock()
    store.put.return_value = "secret:registered"
    monkeypatch.setattr(service, "lock_secret_registry", AsyncMock())
    monkeypatch.setattr(
        service, "reject_duplicate_credential", AsyncMock(return_value="fingerprint")
    )
    monkeypatch.setattr(service, "_reject_taken_name", AsyncMock())
    monkeypatch.setattr(service, "_store_or_request_listings", AsyncMock())

    row = await service.register_credential(
        session,
        store,
        user_id="owner",
        provider=CredentialProvider.OPENAI,
        kind=CredentialKind.API_KEY,
        secret="synthetic-key",
        salt="test-salt",
        label="OpenAI key",
        expires_at=expiry,
    )

    assert row is session.add.call_args.args[0]
    session.flush.assert_awaited_once()


@pytest.mark.anyio
async def test_explicit_revoke_projects_revoked_before_owning_flush(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Explicit revocation writes its projection with the revocation flush."""
    from ge_api.services import credentials as service

    row = credential_row()
    old_generation = row.display_generation
    session = AsyncMock(spec=AsyncSession)
    session.get.return_value = row
    session.scalar.return_value = row
    session.scalars.return_value = []
    session.sync_session = MagicMock()

    async def check_flush() -> None:
        """Assert revocation and display fields are ready at the owning flush."""
        assert row.revoked_at is not None
        assert row.display_health == "revoked"
        assert row.display_unusable_reason is not None
        assert row.display_unusable_reason.startswith(
            "credential 'OpenAI key' was revoked"
        )
        assert row.display_next_at is None
        assert row.display_generation != old_generation

    session.flush.side_effect = check_flush
    monkeypatch.setattr(service, "lock_credential_admission_scope", AsyncMock())
    monkeypatch.setattr(service, "lock_secret_registry", AsyncMock())
    monkeypatch.setattr(service, "mark_access_looks", AsyncMock())
    monkeypatch.setattr(service, "forget_sign_in", AsyncMock())
    monkeypatch.setattr(service, "wake_dispatcher_on_commit", MagicMock())
    monkeypatch.setattr(service, "request_gateway_cleanup", MagicMock())

    revoked = await service.revoke_credential(
        session, credential_id=row.credential_id, user_id="owner"
    )

    assert revoked is row
    session.flush.assert_awaited_once()


@pytest.mark.anyio
async def test_reimport_backfills_expiry_and_display_in_the_same_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A matching import backfills expiry and its display transition together."""
    from ge_api.services import credential_import as importer
    from ge_api.services.credentials import CredentialConflict

    row = credential_row()
    row.kind = CredentialKind.OAUTH_SUBSCRIPTION
    row.expires_at = None
    row.display_health = CredentialHealth.UNKNOWN
    row.display_next_at = None
    expiry = datetime.now(UTC) + timedelta(days=3)
    candidate = importer.Discovered(
        provider=row.provider,
        kind=row.kind,
        label=row.label,
        secret="synthetic-sign-in",
        source="synthetic",
        expires_at=expiry,
    )
    session = AsyncMock(spec=AsyncSession)
    session.scalar.return_value = row
    monkeypatch.setattr(importer, "discover", lambda **_: [candidate])
    monkeypatch.setattr(
        importer, "register_credential", AsyncMock(side_effect=CredentialConflict())
    )
    monkeypatch.setattr(
        importer, "mark_expiring_sessions", AsyncMock(return_value=False)
    )

    report = await importer.import_credentials(
        session, AsyncMock(), user_id="owner", salt="test-salt"
    )

    assert report.outcomes[0].status == "already-present"
    assert row.expires_at == expiry
    assert row.display_health == "valid"
    assert row.display_next_at == expiry - timedelta(days=1)
    assert "FOR UPDATE" in str(session.scalar.await_args.args[0])


# Review note: these decisions stay in this file. The STA-272A ruling says to
# add them where credentials.py is already covered, not in a new test module.
_WITHIN = timedelta(hours=1)


def decision_row(**overrides: object) -> UserCredential:
    """A detached credential with unknown expiry, runnable without the wall clock."""
    row = credential_row()
    row.expires_at = None
    for key, value in overrides.items():
        setattr(row, key, value)
    return row


def test_refresh_due_is_false_when_revoked() -> None:
    """A revoked refreshable sign-in is not due, even with no expiry."""
    row = decision_row(
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        revoked_at=NOW,
        expires_at=None,
    )
    assert refresh_due(row, within=_WITHIN, now=NOW) is False


def test_refresh_due_is_false_for_an_api_key() -> None:
    """An API key is not a refreshable sign-in."""
    row = decision_row(expires_at=None)
    assert refresh_due(row, within=_WITHIN, now=NOW) is False


def test_refresh_due_is_true_when_expiry_is_unknown() -> None:
    """A refreshable sign-in with no expiry is due."""
    row = decision_row(kind=CredentialKind.OAUTH_SUBSCRIPTION, expires_at=None)
    assert refresh_due(row, within=_WITHIN, now=NOW) is True


def test_refresh_due_is_true_at_the_window_boundary() -> None:
    """Expiry equal to now plus within is due."""
    row = decision_row(kind=CredentialKind.OAUTH_SUBSCRIPTION, expires_at=NOW + _WITHIN)
    assert refresh_due(row, within=_WITHIN, now=NOW) is True


def test_refresh_due_is_false_past_the_window() -> None:
    """Expiry beyond now plus within is not due."""
    row = decision_row(
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        expires_at=NOW + _WITHIN + timedelta(seconds=1),
    )
    assert refresh_due(row, within=_WITHIN, now=NOW) is False


def test_credential_requirements_for_no_agents_are_empty() -> None:
    """An empty roster snapshot asks for no credentials."""
    assert credential_requirements_for_agents([]) == []


def test_huggingface_key_starts_machines() -> None:
    """A Hugging Face key is a compute credential."""
    row = decision_row(provider=CredentialProvider.HUGGINGFACE, label="HF token")
    assert _starts_machines(row) is True


def test_openai_key_does_not_start_machines() -> None:
    """An OpenAI API key is not a compute credential."""
    assert _starts_machines(credential_row()) is False


def _patch_read(monkeypatch: pytest.MonkeyPatch, row: UserCredential) -> None:
    """Return this row from the one read assert_usable_for_run performs."""
    from ge_api.services import credentials as service

    monkeypatch.setattr(service, "read_credential", AsyncMock(return_value=row))


@pytest.mark.anyio
async def test_revoked_credential_is_refused_for_a_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A revoked row is refused with the revocation time."""
    row = decision_row(revoked_at=NOW)
    _patch_read(monkeypatch, row)
    with pytest.raises(CredentialUnusable, match="was revoked at 2026-12-02"):
        await assert_usable_for_run(
            AsyncMock(), credential_id=row.credential_id, user_id=row.user_id
        )


@pytest.mark.anyio
async def test_compute_credential_is_refused_for_a_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A compute credential cannot run an agent or a judge."""
    row = decision_row(provider=CredentialProvider.HUGGINGFACE, label="HF token")
    _patch_read(monkeypatch, row)
    with pytest.raises(CredentialUnusable, match="is a compute credential"):
        await assert_usable_for_run(
            AsyncMock(), credential_id=row.credential_id, user_id=row.user_id
        )


@pytest.mark.anyio
async def test_xai_session_cannot_judge(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An xAI sign-in is run-only, so a judge role is refused."""
    row = decision_row(
        provider=CredentialProvider.XAI,
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        label="xAI session",
    )
    _patch_read(monkeypatch, row)
    with pytest.raises(CredentialUnusable, match="cannot judge this run"):
        await assert_usable_for_run(
            AsyncMock(),
            credential_id=row.credential_id,
            user_id=row.user_id,
            role=CredentialRole.JUDGE,
        )


@pytest.mark.anyio
async def test_google_key_judges_only_as_the_task_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A Google key is refused when the job names a judge selector."""
    row = decision_row(provider=CredentialProvider.GOOGLE, label="Google key")
    _patch_read(monkeypatch, row)
    with pytest.raises(CredentialUnusable, match="names no judge selector"):
        await assert_usable_for_run(
            AsyncMock(),
            credential_id=row.credential_id,
            user_id=row.user_id,
            role=CredentialRole.JUDGE,
        )


@pytest.mark.anyio
async def test_google_key_is_usable_as_the_task_default_judge(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A Google key is accepted when the job names no judge selector."""
    row = decision_row(provider=CredentialProvider.GOOGLE, label="Google key")
    _patch_read(monkeypatch, row)
    usable = await assert_usable_for_run(
        AsyncMock(),
        credential_id=row.credential_id,
        user_id=row.user_id,
        role=CredentialRole.JUDGE,
        task_default_judge=True,
    )
    assert usable is row


@pytest.mark.anyio
async def test_openai_key_is_usable_for_an_agent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A live OpenAI API key is returned for the agent role."""
    row = decision_row()
    _patch_read(monkeypatch, row)
    usable = await assert_usable_for_run(
        AsyncMock(), credential_id=row.credential_id, user_id=row.user_id
    )
    assert usable is row
