"""A reader holding a replaced sign-in's deleted ref reads what replaced it."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import sqlalchemy as sa

from ge_api.services import credential_usage, credentials, job_logs
from ge_core.ports.secrets import SecretNotFound

#: No key shape matches this, so only a scrubber holding it masks it.
CURRENT = "CurrentOpaque7xZ9N2pQ6rT4uV8wA1bC5dE3fG0hJ"


class Vault:
    """A secret store holding *blobs*, which refuses every other ref."""

    def __init__(self, blobs: Mapping[str, str]) -> None:
        """Hold these blobs."""
        self.blobs = dict(blobs)

    async def get(self, ref: str) -> str:
        """The blob behind *ref*, or the port's refusal."""
        if ref not in self.blobs:
            raise SecretNotFound(ref)
        return self.blobs[ref]


def _loaded(stored_ref: str | None) -> tuple[SimpleNamespace, SimpleNamespace]:
    """A credential loaded at `file:old`, and a session whose row now names
    *stored_ref*."""
    credential = SimpleNamespace(
        credential_id=uuid4(), user_id="owner", secret_ref="file:old", revoked_at=None
    )

    async def scalar(statement: sa.Select[tuple[str]]) -> str | None:
        """The stored ref, the only column the reader may ask for."""
        assert statement.selected_columns.keys() == ["secret_ref"]
        return stored_ref

    session = SimpleNamespace(
        scalar=scalar,
        get=AsyncMock(return_value=credential),
        execute=AsyncMock(return_value=SimpleNamespace(all=lambda: [])),
    )
    return credential, session


async def test_an_owners_replaced_sign_in_is_still_masked(monkeypatch) -> None:
    """The owner's list was read before the replacement deleted the ref it names."""
    credential, session = _loaded("file:new")
    monkeypatch.setattr(
        credentials, "list_credentials", AsyncMock(return_value=[credential])
    )

    masked = await credentials.live_secrets(
        session, Vault({"file:new": CURRENT}), user_id="owner"
    )

    assert masked == [CURRENT]


@pytest.mark.parametrize("stored_ref", ["file:old", None])
async def test_a_destroyed_sign_in_is_skipped(monkeypatch, stored_ref) -> None:
    """A ref that holds still with nothing behind it, or a row since deleted."""
    credential, session = _loaded(stored_ref)
    monkeypatch.setattr(
        credentials, "list_credentials", AsyncMock(return_value=[credential])
    )

    assert await credentials.live_secrets(session, Vault({}), user_id="owner") == []


async def test_a_revoked_sign_in_is_skipped_without_another_read(monkeypatch) -> None:
    """Nothing replaces a revoked credential's secret, so its row is not read again."""
    credential, session = _loaded("file:old")
    credential.revoked_at = datetime(2026, 12, 7, tzinfo=UTC)
    session.scalar = AsyncMock()
    monkeypatch.setattr(
        credentials, "list_credentials", AsyncMock(return_value=[credential])
    )

    assert await credentials.live_secrets(session, Vault({}), user_id="owner") == []
    session.scalar.assert_not_awaited()


async def test_a_runs_replaced_sign_in_is_still_masked(monkeypatch) -> None:
    """The run's own credential is followed too, whoever's list it is missing from."""
    _, session = _loaded("file:new")
    monkeypatch.setattr(
        job_logs, "load_job_log_redaction_materials", AsyncMock(return_value=None)
    )
    job = SimpleNamespace(
        job_id=uuid4(),
        submitted_by=None,
        gateway_route=None,
        log_redaction_by_pattern=True,
        credential_for=lambda role: uuid4(),
    )

    scrubber, _ = await job_logs.credential_scrubber(
        session, Vault({"file:new": CURRENT}), job
    )

    assert CURRENT not in scrubber(f"the agent printed {CURRENT}")


@pytest.mark.parametrize("refreshed_here", [True, False])
async def test_a_usage_check_reads_a_sign_in_replaced_after_its_lock_was_freed(
    monkeypatch, refreshed_here
) -> None:
    """The ref it committed, or found stored, was replaced before it read the vault."""
    credential, session = _loaded("file:new")
    session.commit = AsyncMock()
    refreshed = AsyncMock(return_value=credential if refreshed_here else None)
    monkeypatch.setattr(
        credential_usage, "refresh_subscription_credential_if_due", refreshed
    )
    monkeypatch.setattr(
        credential_usage, "read_credential", AsyncMock(return_value=credential)
    )

    read = await credential_usage._secret_for_read(
        session,
        Vault({"file:new": CURRENT}),
        credential_id=credential.credential_id,
        user_id="owner",
        http=AsyncMock(),
    )

    assert read == CURRENT


async def test_a_launch_claims_again_when_its_claimed_sign_in_was_deleted(
    monkeypatch,
) -> None:
    """Each new claim names the ref that vanished, so it gates the replacement."""
    claims = AsyncMock(side_effect=["file:newer", "file:newest"])
    monkeypatch.setattr(credentials, "claim_credential_use", claims)
    credential_id = uuid4()

    read = await credentials.claimed_secret(
        _sessions, Vault({"file:newest": CURRENT}), credential_id, "file:old"
    )

    assert read == ("file:newest", CURRENT)
    assert [call.kwargs for call in claims.await_args_list] == [
        {"prepared_ref": "file:old"},
        {"prepared_ref": "file:newer"},
    ]


async def test_a_launch_fails_when_its_current_sign_in_has_no_secret(
    monkeypatch,
) -> None:
    """A claim that names the missing ref again leaves nothing to follow."""
    monkeypatch.setattr(
        credentials, "claim_credential_use", AsyncMock(return_value="file:old")
    )

    with pytest.raises(SecretNotFound):
        await credentials.claimed_secret(_sessions, Vault({}), uuid4(), "file:old")


class _Session:
    """A session and its transaction, as `sessions() as session, session.begin()`."""

    async def __aenter__(self) -> _Session:
        """Open."""
        return self

    async def __aexit__(self, *exc: object) -> None:
        """Close."""

    def begin(self) -> _Session:
        """The transaction, which this object also stands for."""
        return self


def _sessions() -> _Session:
    """A new session."""
    return _Session()
