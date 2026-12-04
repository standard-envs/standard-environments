"""`ApiSettings` loads correctly from `.env` (ticket 191 round-2 finding).

`env_file=".env"` only feeds pydantic-settings' own parsing; it never writes
into `os.environ`. A `catalog_keys` factory that read `os.environ` directly
missed every key the operator wrote into `.env`, the file every other secret
here (`restless_key` included) is loaded from.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from ge_api.settings import ApiSettings, resolved_catalog_keys
from ge_core.models.credential import CredentialProvider


def test_catalog_keys_load_from_the_env_file_not_just_os_environ(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("GE_API_CATALOG_KEYS__ANTHROPIC", raising=False)
    env_file = tmp_path / ".env"
    env_file.write_text("GE_API_CATALOG_KEYS__ANTHROPIC=sk-test-anthropic\n")

    settings = ApiSettings(_env_file=env_file)

    assert resolved_catalog_keys(settings) == {
        CredentialProvider.ANTHROPIC: "sk-test-anthropic"
    }


def test_a_lower_case_suffix_also_matches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pydantic's env matching is case-insensitive; the upper-case form is
    what the operator is told to use, but this must not silently regress."""
    monkeypatch.delenv("GE_API_CATALOG_KEYS__anthropic", raising=False)
    env_file = tmp_path / ".env"
    env_file.write_text("GE_API_CATALOG_KEYS__anthropic=sk-test-lower\n")

    settings = ApiSettings(_env_file=env_file)

    assert resolved_catalog_keys(settings) == {
        CredentialProvider.ANTHROPIC: "sk-test-lower"
    }


def test_an_unknown_provider_suffix_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pins pydantic's actual behaviour deterministically so it cannot drift
    into a silently-ignored key later."""
    monkeypatch.delenv("GE_API_CATALOG_KEYS__BOGUS", raising=False)
    env_file = tmp_path / ".env"
    env_file.write_text("GE_API_CATALOG_KEYS__BOGUS=whatever\n")

    with pytest.raises(ValueError, match="catalog_keys"):
        ApiSettings(_env_file=env_file)


def test_catalog_keys_are_never_in_a_dumped_settings_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("GE_API_CATALOG_KEYS__OPENAI", raising=False)
    env_file = tmp_path / ".env"
    env_file.write_text("GE_API_CATALOG_KEYS__OPENAI=sk-oai-test\n")

    settings = ApiSettings(_env_file=env_file)

    assert "catalog_keys" not in settings.model_dump()


def test_an_empty_catalog_key_value_resolves_to_no_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """192: an operator clearing `GE_API_CATALOG_KEYS__ANTHROPIC=` in `.env`
    must resolve to absent, not to a configured empty-string platform key."""
    monkeypatch.delenv("GE_API_CATALOG_KEYS__ANTHROPIC", raising=False)
    env_file = tmp_path / ".env"
    env_file.write_text("GE_API_CATALOG_KEYS__ANTHROPIC=\n")

    settings = ApiSettings(_env_file=env_file)

    assert resolved_catalog_keys(settings) == {}


def test_there_is_no_default_database_to_land_on_by_accident(monkeypatch) -> None:
    """The old default named a local `ge` database that development left for
    Cloud SQL on 2026-09-04; a process with no `.env` kept working against it."""
    from ge_api.settings import ApiSettings, DatabaseNotConfigured

    monkeypatch.delenv("GE_API_DATABASE_URL", raising=False)
    settings = ApiSettings(_env_file=None)

    assert settings.database_url == ""
    with pytest.raises(DatabaseNotConfigured, match="GE_API_DATABASE_URL"):
        settings.required_database_url()


def test_a_configured_database_url_is_returned_unchanged(monkeypatch) -> None:
    from ge_api.settings import ApiSettings

    url = "postgresql+asyncpg://ge:ge@localhost:5432/ge_test_ci"
    monkeypatch.setenv("GE_API_DATABASE_URL", url)

    assert ApiSettings(_env_file=None).required_database_url() == url


def test_the_engine_refuses_to_start_without_a_database(monkeypatch) -> None:
    """Importing the app needs no database (the OpenAPI export relies on that);
    the first thing that asks for one is where the refusal belongs."""
    from ge_api.db import session as db_session
    from ge_api.settings import ApiSettings, DatabaseNotConfigured

    monkeypatch.delenv("GE_API_DATABASE_URL", raising=False)
    monkeypatch.setattr(db_session, "_engine", None)
    monkeypatch.setattr(db_session, "_sessionmaker", None)

    with pytest.raises(DatabaseNotConfigured):
        db_session.get_engine(ApiSettings(_env_file=None))
    assert db_session._engine is None


def test_the_repo_webhook_secret_loads_from_its_documented_variable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The route's 404 depends on this alias loading the operator's variable."""
    monkeypatch.delenv("GE_API_GITHUB_APP_WEBHOOK_SECRET", raising=False)
    env_file = tmp_path / ".env"
    env_file.write_text("GE_API_GITHUB_APP_WEBHOOK_SECRET=webhook-secret\n")

    settings = ApiSettings(_env_file=env_file)

    assert settings.repo_sources_webhook_secret is not None
    assert settings.repo_sources_webhook_secret.get_secret_value() == "webhook-secret"
