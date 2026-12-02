"""Moving every secret between vault backends with no loss: copy,
read back, and only then rewrite the references in one transaction."""

from __future__ import annotations

import pytest

from ge_api.services.credentials import (
    register_credential,
)
from ge_core.config import get_settings
from ge_core.models.credential import CredentialKind, CredentialProvider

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
