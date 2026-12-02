"""Moving every secret between vault backends with no loss: copy,
read back, and only then rewrite the references in one transaction."""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path

import pytest
import sqlalchemy as sa
from kms_fakes import kms_store

from ge_api.db.tables import UserCredential
from ge_api.services.credentials import (
    collect_orphaned_secrets,
    migrate_secret_store,
    register_credential,
)
from ge_core.adapters.local_secrets import LocalFileSecretStore
from ge_core.config import get_settings
from ge_core.models.credential import CredentialKind, CredentialProvider
from ge_core.run_plugins import DEFAULT_ROLE

SALT = "migrate-test-salt"


async def _credential(session, store, users, label: str, secret: str) -> str:
    row = await register_credential(
        session,
        store,
        user_id=users["contributor"],
        provider=CredentialProvider.ANTHROPIC,
        kind=CredentialKind.API_KEY,
        label=label,
        secret=secret,
        salt=SALT,
    )
    return row.secret_ref
















@pytest.fixture(autouse=True)
def _fresh_settings():
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _wire_cli(monkeypatch, session, stores: dict[str, object]) -> None:
    import ge_api.cli as api_cli

    @asynccontextmanager
    async def scope(settings=None):
        yield session

    monkeypatch.setattr(api_cli, "session_scope", scope)
    monkeypatch.setattr(
        api_cli, "build_secret_store", lambda s: stores[s.secrets.backend.value]
    )


async def test_the_cli_refuses_the_same_backend_twice(capsys) -> None:
    import ge_api.cli as api_cli

    args = api_cli.build_parser().parse_args(
        ["credentials", "migrate-store", "--from", "file", "--to", "file"]
    )

    assert await api_cli._run_credentials_migrate_store(args) == 2
    assert "must differ" in capsys.readouterr().err


async def test_the_cli_refuses_kms_without_its_key_and_bucket(
    monkeypatch, capsys
) -> None:
    import ge_api.cli as api_cli

    monkeypatch.delenv("GE_SECRETS__KMS_KEY", raising=False)
    monkeypatch.delenv("GE_SECRETS__VAULT_BUCKET", raising=False)
    get_settings.cache_clear()
    args = api_cli.build_parser().parse_args(
        ["credentials", "migrate-store", "--from", "file", "--to", "kms"]
    )

    assert await api_cli._run_credentials_migrate_store(args) == 2
    assert "kms_key and vault_bucket" in capsys.readouterr().err










