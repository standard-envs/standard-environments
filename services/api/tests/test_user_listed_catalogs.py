"""Readers of `user_cli_models` (plan U7): a sign-in's group list at one version, as
the `ModelCatalog` every launcher and admission path reads; no read asks to list."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import HarnessReleaseRow
from ge_api.services.credentials import register_credential
from ge_api.services.model_catalogs import ListingVersionRefused, user_listed_catalog
from ge_api.services.user_cli_models import (
    LISTING_TIMED_OUT,
    claim_listings,
    read_listing,
    request_listing,
    request_sign_in_listings,
)
from ge_api.testing import as_user, seed_cli_listing
from ge_core.models.credential import CredentialKind, CredentialProvider
from ge_core.models.model_providers import MODEL_PROVIDERS, CatalogSource
from ge_core.ports.model_gateway import CatalogFreshness, CatalogUnavailableReason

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


async def _codex_key(session, secret_store, users, index: int = 0):
    """Register one of the contributor's OpenAI API keys; every one joins the same
    codex group."""
    return await register_credential(
        session,
        secret_store,
        user_id=users["contributor"],
        provider=CredentialProvider.OPENAI,
        kind=CredentialKind.API_KEY,
        secret="sk-proj-" + ("Q4mZ7pL" if index == 0 else f"Q{index:02d}mZ7p") * 7,
        salt="listing-readers",
        label="codex_key" if index == 0 else f"codex_key_{index}",
    )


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


async def _age_entries(
    session: AsyncSession, user_id: str, harness: str, *, age: timedelta
) -> None:
    """Move every stored entry of `harness` back by `age`."""
    row = await read_listing(session, user_id=user_id, harness=harness)
    assert row is not None
    aged = (datetime.now(UTC) - age).isoformat()
    row.versions = {
        version: {kind: {**entry, "listed_at": aged} for kind, entry in groups.items()}
        for version, groups in row.versions.items()
    }
    await session.flush()


def test_the_three_cli_rows_read_user_listed_catalogs() -> None:
    """The three cli rows read user listed catalogs."""
    for provider_id in ("codex", "claude-code", "agy"):
        assert MODEL_PROVIDERS[provider_id].catalog_source is CatalogSource.USER_LISTED




























async def _new_release_queued(session, secret_store, users):
    """A good 0.159.3 list, and a listing of 0.161.0 queued as the start pass queues
    one once the main VM's CLI moved to that release."""
    credential = await _codex_key(session, secret_store, users)
    await _release(session, "codex", "0.159.3", age=20)
    await _release(session, "codex", "0.161.0", age=15)
    await seed_cli_listing(
        session, credential, harness="codex", version="0.159.3", slugs=["gpt-6.1-sol"]
    )
    await request_listing(
        session,
        user_id=users["contributor"],
        harness="codex",
        kind=CredentialKind.API_KEY,
        version="0.161.0",
    )
    return credential






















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


async def _codex_key_via_api(client, users, index: int = 0) -> str:
    """Register the contributor's OpenAI key through the API; returns its id."""
    created = await client.post(
        "/settings/credentials",
        json={
            "provider": "openai",
            "kind": "api_key",
            "label": "picker_key" if index == 0 else f"picker_key_{index}",
            "secret": "sk-proj-"
            + ("P1ck3rK" if index == 0 else f"P{index:02d}ck3r") * 7,
        },
        headers=as_user(users["contributor"]),
    )
    assert created.status_code == 201, created.text
    return created.json()["credential_id"]


































async def _agy_sign_in(session, secret_store, users):
    """Register the contributor's Antigravity sign-in."""
    import json

    token = {
        "access_token": "placeholder-not-a-real-access-token",
        "refresh_token": "placeholder-not-a-real-refresh-token",
        "scope": "https://www.googleapis.com/auth/cloud-platform openid",
        "token_type": "Bearer",
    }
    return await register_credential(
        session,
        secret_store,
        user_id=users["contributor"],
        provider=CredentialProvider.ANTIGRAVITY,
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        secret=json.dumps(token),
        salt="listing-readers",
        label="agy_1",
    )






