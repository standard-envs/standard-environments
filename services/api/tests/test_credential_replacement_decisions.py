"""Replacing a saved key's material and revoking it: the locks an edit takes, what a
replacement swaps or leaves, and how a revoke treats active jobs and a refused write."""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, call
from uuid import uuid4

import pytest
import sqlalchemy as sa
from credential_vault_support import Vault, stored_key
from selected_reads_support import bound
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from ge_api.db.tables import JobSubmission, TaskQaSession, UserCredential
from ge_api.services import credentials
from ge_api.services.credentials import (
    CredentialConflict,
    fingerprint,
    hint,
    replace_credential_secret,
    revoke_credential,
)
from ge_api.services.gateway_cleanup import CLEANUP_KEY
from ge_cli_core.scrubber import CredentialTooShort
from ge_core.adapters.local_secrets import LocalFileSecretStore
from ge_core.models.credential import CredentialKind, CredentialProvider

NOW = datetime(2026, 12, 8, 12, tzinfo=UTC)
EARLIER = NOW - timedelta(hours=1)
SALT = "made-up-salt"
OLD = "made-up-old-key-0123456789"
NEW = "made-up-new-key-9876543210"


class LockingVault(Vault):
    """The vault behind a session that also takes advisory locks, recording them with
    its row locks in one order, holds commit hooks, and can fail its next flush."""

    def __init__(self, *rows: UserCredential) -> None:
        """Store *rows* as the vault does, with no lock taken and no flush failing."""
        super().__init__(*rows)
        #: Each advisory lock as `(function, key)` and each row locked FOR UPDATE.
        self.steps: list[tuple[str, Any]] = []
        #: What the next flush raises, as a racing write's unique violation would.
        self.flush_error: BaseException | None = None
        self.sync_session = SimpleNamespace(info={})

    async def execute(self, statement: Any, params: Any = None) -> Any:
        """Take an advisory lock on its key, or apply an UPDATE as the vault does."""
        if isinstance(statement, sa.TextClause):
            function = str(statement).removeprefix("SELECT ").split("(", 1)[0]
            (key,) = params.values()
            self.steps.append((function, key))
            return None
        return await super().execute(statement)

    async def scalar(self, statement: Any) -> Any:
        """The vault's first selected row, each row it locked recorded as a step."""
        held = len(self.locked)
        found = await super().scalar(statement)
        self.steps.extend(("row", row) for row in self.locked[held:])
        return found

    async def flush(self) -> None:
        """Raise the queued error once, else send nothing, as the vault does."""
        error, self.flush_error = self.flush_error, None
        if error is not None:
            raise error


@pytest.fixture
def store(tmp_path: Path) -> LocalFileSecretStore:
    """A file vault in this test's own folder."""
    return LocalFileSecretStore(tmp_path / "vault")


@pytest.fixture
def forget(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    """`forget_sign_in`, recording each sign-in a replacement asks to list again."""
    recorder = AsyncMock()
    monkeypatch.setattr(credentials, "forget_sign_in", recorder)
    return recorder


@pytest.fixture
def requests(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    """`request_sign_in_listings`, recording each listing a replacement queues."""
    recorder = AsyncMock()
    monkeypatch.setattr(credentials, "request_sign_in_listings", recorder)
    return recorder


async def _saved(
    store: LocalFileSecretStore, secret: str = OLD, **values: Any
) -> UserCredential:
    """An OpenAI key as registration stores it, its material in *store*."""
    row = stored_key(secret_ref=await store.put(secret), **values)
    row.fingerprint = fingerprint(secret, salt=SALT)
    row.hint = hint(secret)
    return row


async def _material(store: LocalFileSecretStore) -> dict[str, str]:
    """Every reference *store* holds, with its secret."""
    return {ref: await store.get(ref) async for ref in store.iter_refs()}


async def test_a_new_secret_is_stored_behind_the_same_row(
    store: LocalFileSecretStore, forget: AsyncMock, requests: AsyncMock
) -> None:
    """After the admission, refresh, registry and row locks, the row names the new
    material and print, the old ref is returned for deletion, and listings restart."""
    key = await _saved(store, expires_at=NOW)
    old_ref, old_print = key.secret_ref, key.fingerprint
    vault = LockingVault(key)

    row, replaced = await replace_credential_secret(
        vault.session,
        store,
        credential_id=key.credential_id,
        user_id="owner",
        secret=NEW,
        salt=SALT,
    )

    held = vault.stored[key.credential_id]
    assert replaced == old_ref
    assert row.secret_ref != old_ref and row.fingerprint != old_print
    assert (row.fingerprint, row.hint) == (
        fingerprint(NEW, salt=SALT),
        hint(NEW),
    )
    assert row.expires_at is None
    assert await _material(store) == {old_ref: OLD, row.secret_ref: NEW}
    assert held["secret_ref"] == old_ref, "the vault sees the edit only at its flush"
    assert vault.steps == [
        (
            "pg_advisory_xact_lock",
            json.dumps(
                ["credential-admission", str(key.credential_id)], separators=(",", ":")
            ),
        ),
        ("pg_advisory_xact_lock", f"ge:credential-refresh:{key.credential_id}"),
        ("pg_advisory_xact_lock", "ge:secret-reference-registry"),
        ("row", key.credential_id),
    ]
    sign_in = {
        "user_id": "owner",
        "credential_id": key.credential_id,
        "provider": CredentialProvider.OPENAI,
        "kind": CredentialKind.API_KEY,
    }
    assert forget.await_args_list == [call(vault.session, **sign_in)]
    assert requests.await_args_list == [call(vault.session, **sign_in)]
    assert vault.sync_session.info[CLEANUP_KEY] is True


async def test_the_same_secret_again_changes_nothing(
    store: LocalFileSecretStore, forget: AsyncMock, requests: AsyncMock
) -> None:
    """Sending the stored secret back is a no-op: no new material, no ref to delete,
    the sign-in kept and no cleanup asked."""
    key = await _saved(store)
    old_ref = key.secret_ref
    vault = LockingVault(key)

    row, replaced = await replace_credential_secret(
        vault.session,
        store,
        credential_id=key.credential_id,
        user_id="owner",
        secret=OLD,
        salt=SALT,
    )

    assert (row.secret_ref, replaced) == (old_ref, None)
    assert await _material(store) == {old_ref: OLD}
    assert (forget.await_count, requests.await_count) == (0, 0)
    assert CLEANUP_KEY not in vault.sync_session.info


async def test_a_revoke_that_commits_while_the_edit_waits_is_a_conflict(
    store: LocalFileSecretStore, forget: AsyncMock
) -> None:
    """The row reread under its lock carries a revoke that landed meanwhile, so the
    edit is refused and stores nothing."""
    key = await _saved(store)
    vault = LockingVault(key)
    vault.edits = [(key.credential_id, {"revoked_at": NOW})]

    with pytest.raises(CredentialConflict, match="was revoked"):
        await replace_credential_secret(
            vault.session,
            store,
            credential_id=key.credential_id,
            user_id="owner",
            secret=NEW,
            salt=SALT,
        )

    assert await _material(store) == {key.secret_ref: OLD}
    assert forget.await_count == 0


async def test_a_secret_another_live_key_holds_is_refused(
    store: LocalFileSecretStore, forget: AsyncMock
) -> None:
    """The owner's other live key with the same print refuses the edit by its name;
    a revoked one or another user's does not count."""
    key = await _saved(store)
    twin = await _saved(store, NEW, label="Twin key")
    gone = await _saved(store, NEW, label="Gone key", revoked_at=EARLIER)
    theirs = await _saved(store, NEW, label="Their key", user_id="other")
    vault = LockingVault(key, gone, theirs, twin)

    with pytest.raises(CredentialConflict, match="already registered as 'Twin key'"):
        await replace_credential_secret(
            vault.session,
            store,
            credential_id=key.credential_id,
            user_id="owner",
            secret=NEW,
            salt=SALT,
        )

    assert vault.stored[key.credential_id]["secret_ref"] == key.secret_ref
    assert forget.await_count == 0


async def test_a_secret_too_short_to_scrub_is_refused_before_it_is_stored(
    store: LocalFileSecretStore, forget: AsyncMock
) -> None:
    """Material the artifact scrubber cannot safely replace never reaches the vault."""
    key = await _saved(store)
    vault = LockingVault(key)

    with pytest.raises(CredentialTooShort):
        await replace_credential_secret(
            vault.session,
            store,
            credential_id=key.credential_id,
            user_id="owner",
            secret="short",
            salt=SALT,
        )

    assert await _material(store) == {key.secret_ref: OLD}
    assert forget.await_count == 0


async def test_a_failed_flush_deletes_the_new_material_and_keeps_the_old(
    store: LocalFileSecretStore, forget: AsyncMock, requests: AsyncMock
) -> None:
    """A write that fails at its flush leaves no material its row never named, and the
    secret the row still names stays readable."""
    key = await _saved(store)
    vault = LockingVault(key)
    vault.flush_error = sa.exc.IntegrityError("UPDATE", {}, Exception("duplicate"))

    with pytest.raises(sa.exc.IntegrityError):
        await replace_credential_secret(
            vault.session,
            store,
            credential_id=key.credential_id,
            user_id="owner",
            secret=NEW,
            salt=SALT,
        )

    assert await _material(store) == {key.secret_ref: OLD}


def _revoking_session(
    row: UserCredential, jobs: list[JobSubmission], monkeypatch: pytest.MonkeyPatch
) -> Any:
    """A session holding *row* whose route query returns *jobs*, with the revoke's
    other writers recorded."""
    session = AsyncMock(spec=AsyncSession)
    session.get.return_value = row
    session.scalar.return_value = row
    session.scalars.return_value = jobs
    session.sync_session = SimpleNamespace(info={})
    for name in ("lock_credential_admission_scope", "lock_secret_registry"):
        monkeypatch.setattr(credentials, name, AsyncMock())
    for name in ("mark_access_looks", "forget_sign_in"):
        monkeypatch.setattr(credentials, name, AsyncMock())
    monkeypatch.setattr(credentials, "wake_dispatcher_on_commit", MagicMock())
    return session


async def test_revoking_a_revoked_key_returns_it_and_cancels_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A retry after a timeout gets the revoked row back as it was, its first moment
    kept and no job asked to cancel again."""
    row = stored_key(secret_ref="file:" + "1" * 32, revoked_at=EARLIER)
    job = JobSubmission(job_id=uuid4(), cancel_requested_at=None)
    session = _revoking_session(row, [job], monkeypatch)

    again = await revoke_credential(
        session, credential_id=row.credential_id, user_id="owner"
    )

    assert again is row and row.revoked_at == EARLIER
    assert job.cancel_requested_at is None
    session.flush.assert_not_awaited()


async def test_revoking_asks_each_active_job_to_cancel_keeping_an_earlier_ask(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each job a live route of the key funds is asked to cancel at the revocation's
    moment, unless it was already asked earlier."""
    row = stored_key(secret_ref="file:" + "1" * 32, is_default=True)
    fresh = JobSubmission(job_id=uuid4(), cancel_requested_at=None)
    asked = JobSubmission(job_id=uuid4(), cancel_requested_at=EARLIER)
    session = _revoking_session(row, [fresh, asked], monkeypatch)

    await revoke_credential(session, credential_id=row.credential_id, user_id="owner")

    assert row.revoked_at is not None and row.is_default is False
    assert fresh.cancel_requested_at == row.revoked_at
    assert asked.cancel_requested_at == EARLIER
    session.flush.assert_awaited_once()


async def test_a_revocation_inside_a_tests_transaction_writes_only_through_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With no engine behind the session, the runs and chats spending the key are
    marked and its queued analyses cancelled in the caller's own transaction."""
    session = AsyncMock(spec=AsyncSession)
    session.bind = None
    session.sync_session = MagicMock()
    looks = AsyncMock()
    wake = MagicMock()
    monkeypatch.setattr(credentials, "mark_access_looks", looks)
    monkeypatch.setattr(credentials, "wake_dispatcher_on_commit", wake)
    credential_id = uuid4()

    persisted = await credentials._persist_revocation(session, credential_id, NOW)

    assert persisted == (False, None)
    ((args, marked),) = [(c.args, c.kwargs) for c in looks.await_args_list]
    assert args == (session,)
    assert [credential_id] in bound(marked["runs"])
    assert marked["chats"].compare(TaskQaSession.credential_id == credential_id)
    ((cancel,), _) = session.execute.await_args
    assert cancel.table.name == "analyses"
    assert [credential_id] in bound(cancel) and NOW in bound(cancel)
    wake.assert_called_once_with(session.sync_session)


async def test_a_revocation_its_own_connection_cannot_write_is_rolled_back(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A lock timeout on the independent write rolls that connection back and reports
    nothing persisted, so no run is cut and no gateway cleanup starts."""
    connection = AsyncMock()
    connection.execute.side_effect = [
        None,
        sa.exc.DBAPIError("UPDATE", {}, Exception("lock timeout")),
    ]
    engine = MagicMock(spec=AsyncEngine)
    engine.connect.return_value.__aenter__.return_value = connection
    session = AsyncMock(spec=AsyncSession)
    session.bind = engine
    cut, cleanup = AsyncMock(), MagicMock()
    monkeypatch.setattr(credentials, "_cut_runs", cut)
    monkeypatch.setattr(credentials, "start_gateway_cleanup", cleanup)
    credential_id = uuid4()

    with caplog.at_level(logging.WARNING, logger=credentials.logger.name):
        persisted = await credentials._persist_revocation(session, credential_id, NOW)

    assert persisted == (False, None)
    assert str(connection.execute.await_args_list[0].args[0]) == (
        "SET LOCAL lock_timeout = '2s'"
    )
    connection.rollback.assert_awaited_once()
    connection.commit.assert_not_awaited()
    assert (cut.await_count, cleanup.call_count) == (0, 0)
    assert f"revocation of {credential_id} not persisted independently: DBAPIError" in (
        caplog.text
    )
