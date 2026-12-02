"""Readers of `user_cli_models` (plan U7): a sign-in's group list at one version, as
the `ModelCatalog` every launcher and admission path reads; no read asks to list."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import HarnessReleaseRow
from ge_api.services.user_cli_models import (
    read_listing,
    request_sign_in_listings,
)
from ge_core.models.credential import CredentialKind, CredentialProvider
from ge_core.models.model_providers import MODEL_PROVIDERS, CatalogSource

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


async def _asks(
    session: AsyncSession, user_id: str, harness: str
) -> list[tuple[str, list[str], str]]:
    """Each listing request queued for this user's `harness`: its group, the sign-ins
    it was asked through, and the version it lists."""
    row = await read_listing(session, user_id=user_id, harness=harness)
    requested = [] if row is None else row.requested
    return [(r["kind"], r["asked"], r["version"]) for r in requested]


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
        (CredentialProvider.OPENROUTER, CredentialKind.API_KEY, False),
    ],
)
def test_settings_offers_refresh_models_only_on_a_key_a_cli_lists_with(
    provider: CredentialProvider, kind: CredentialKind, lists: bool
) -> None:
    """Settings shows Refresh models from this flag; a key no row lists models with,
    like an admin key or an OpenRouter key, has no per-key list."""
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
