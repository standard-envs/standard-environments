"""Readers of `user_cli_models` (plan U7): a sign-in's group list at one version, as
the `ModelCatalog` every launcher and admission path reads; no read asks to list."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import HarnessReleaseRow
from ge_api.services.user_cli_models import (
    request_sign_in_listings,
)
from ge_cli_core.models.model_providers import MODEL_PROVIDERS, CatalogSource
from ge_core.models.credential import CredentialKind, CredentialProvider

CODEX = MODEL_PROVIDERS["codex"]
CLAUDE = MODEL_PROVIDERS["claude-code"]


@pytest.fixture
def secret_store(tmp_path):
    """A file vault under the test's own temp dir."""
    from ge_core.adapters.local_secrets import LocalFileSecretStore

    return LocalFileSecretStore(tmp_path / "vault")


async def _release(
    session: AsyncSession, harness: str, version: str, *, age: int
) -> None:
    """Catalog `harness` `version`, published `age` days ago."""
    published = datetime.now(UTC) - timedelta(days=age)
    session.add(
        HarnessReleaseRow(
            harness=harness,
            version=version,
            published_at=published,
            source="npm",
            first_seen_at=published,
            last_seen_at=published,
        )
    )
    await session.flush()


async def _refresh(session: AsyncSession, credential) -> None:
    """Ask as Settings' Refresh models does: queue each of its groups through it."""
    await request_sign_in_listings(
        session,
        user_id=credential.user_id,
        credential_id=credential.credential_id,
        provider=credential.provider,
        kind=credential.kind,
    )


def test_the_three_cli_rows_read_user_listed_catalogs() -> None:
    """The three cli rows read user listed catalogs."""
    for provider_id in ("codex", "claude-code", "agy"):
        assert MODEL_PROVIDERS[provider_id].catalog_source is CatalogSource.USER_LISTED


def test_no_catalog_service_holds_a_source_for_a_user_listed_row() -> None:
    """No API or laptop process can run a vendor CLI for a list: the three rows
    have no adapter, so a stray `service.catalog()` answers unavailable."""
    from ge_core.adapters.model_catalogs import build_model_catalog_service

    service = build_model_catalog_service(object(), secret_store=object())

    for provider_id in ("codex", "claude-code", "agy"):
        assert provider_id not in service._sources


@pytest.mark.parametrize(
    ("provider", "kind", "lists"),
    [
        (CredentialProvider.OPENAI, CredentialKind.API_KEY, True),
        (CredentialProvider.ANTIGRAVITY, CredentialKind.OAUTH_SUBSCRIPTION, True),
        (CredentialProvider.DEEPSEEK, CredentialKind.API_KEY, True),
        (CredentialProvider.OPENAI, CredentialKind.ADMIN_KEY, False),
        (CredentialProvider.OPENROUTER, CredentialKind.API_KEY, True),
    ],
)
def test_settings_offers_refresh_models_only_on_a_key_a_cli_lists_with(
    provider: CredentialProvider, kind: CredentialKind, lists: bool
) -> None:
    """Settings shows Refresh models from this flag. An OpenRouter API key lists
    models; an admin key has no per-key list."""
    from uuid import uuid4

    from ge_api.db.tables import UserCredential
    from ge_api.routers.settings import _read

    credential = UserCredential(
        credential_id=uuid4(),
        user_id="reader",
        provider=provider,
        kind=kind,
        label="key",
        secret_ref="file:0",
        fingerprint="0",
        hint="sk-…",
        is_default=False,
        created_at=datetime.now(UTC),
    )

    assert _read(credential).lists_models is lists


async def test_a_list_saved_without_providers_reads_back_with_its_own() -> None:
    """Gradiated's list saved before rows named a provider still offers its tiers."""
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    from uuid import uuid4

    from ge_api.services.model_catalogs import _group_of, listed_catalog

    gradiated = MODEL_PROVIDERS["gradiated"]
    credential = SimpleNamespace(
        user_id=uuid4(), credential_id=uuid4(), kind=CredentialKind.API_KEY
    )
    # The shape production kept on 2026-12-19 00:20, before rows carried `provider`.
    entry = {
        "cause": None,
        "models": [
            {
                "id": "Qwen/Qwen3.8-27B",
                "efforts": ["none", "low", "medium", "xhigh"],
                "display_name": "Qwen3.8 27B",
                "context_length": 32768,
                "default_effort": "xhigh",
                "context_windows": [],
                "harbor_model_name": "openai/Qwen/Qwen3.8-27B",
            }
        ],
        "reason": None,
        "unusable": [],
        "listed_at": "2026-12-19T00:20:21.952659+00:00",
        "listed_with": str(credential.credential_id),
    }
    row = SimpleNamespace(
        versions={"*": {_group_of(gradiated, credential).key: entry}}, requested=[]
    )

    catalog = await listed_catalog(
        MagicMock(spec=AsyncSession), gradiated, credential, row, version=None
    )

    assert [model.provider for model in catalog.models] == ["gradiated"]


async def test_a_stored_cli_list_names_no_provider(monkeypatch) -> None:
    """A CLI's list reads back as the CLI wrote it, with no provider on its rows."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock
    from uuid import uuid4

    from ge_api.services import model_catalogs
    from ge_api.services.model_catalogs import _group_of, listed_catalog

    monkeypatch.setattr(model_catalogs, "listing_key", AsyncMock(return_value="*"))
    credential = SimpleNamespace(
        user_id=uuid4(), credential_id=uuid4(), kind=CredentialKind.OAUTH_SUBSCRIPTION
    )
    entry = {
        "cause": None,
        "models": [
            {
                "id": "gpt-6",
                "display_name": "gpt-6",
                "harbor_model_name": "openai/gpt-6",
            }
        ],
        "reason": None,
        "unusable": [],
        "listed_at": "2026-12-19T00:20:21.952659+00:00",
        "listed_with": str(credential.credential_id),
    }
    row = SimpleNamespace(
        versions={"*": {_group_of(CODEX, credential).key: entry}}, requested=[]
    )

    catalog = await listed_catalog(
        MagicMock(spec=AsyncSession), CODEX, credential, row, version=None
    )

    assert [model.provider for model in catalog.models] == [None]
