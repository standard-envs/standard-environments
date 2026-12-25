"""Which of a caller's own API keys a roster read lists, and their listings (#1784)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import UserCredential
from ge_api.services.credentials import credential_health, preferred_credential
from ge_api.services.model_catalogs import StoredAccountCatalogs, credential_ref
from ge_cli_core.models.model_providers import ModelProvider, litellm_byok_provider
from ge_core.adapters.model_catalogs import ModelCatalogService
from ge_core.models.credential import (
    RUNNABLE_HEALTH,
    CredentialKind,
    CredentialProvider,
)
from ge_core.ports.model_gateway import (
    CatalogFreshness,
    FreshnessRequirement,
    ModelCatalog,
)
from ge_core.thread_work import gather_to_end

__all__ = ["lists_models", "own_key_catalogs", "routable_keys"]


def lists_models(catalog: ModelCatalog | None) -> bool:
    """True when an own key's listing is fresh and names a model its route can offer."""
    return (
        catalog is not None
        and catalog.freshness is CatalogFreshness.FRESH
        and bool(catalog.models)
    )


async def _listings(
    catalogs: ModelCatalogService,
    pairs: Sequence[tuple[UserCredential, ModelProvider]],
) -> dict[UUID, ModelCatalog]:
    """Reads each key's listing through its provider's own-key row, all keys at once."""
    listings = await gather_to_end(
        catalogs.own_key_catalog(
            row.id,
            credential=credential_ref(credential),
            freshness=FreshnessRequirement.DISPLAY_ALLOW_STALE,
        )
        for credential, row in pairs
    )
    return {
        credential.credential_id: listing
        for (credential, _row), listing in zip(pairs, listings, strict=True)
    }


def routable_keys(
    providers: Mapping[str, ModelProvider], credentials: Sequence[UserCredential]
) -> list[tuple[UserCredential, ModelProvider]]:
    """The caller's runnable API keys the gateway can call, with their provider rows."""
    return [
        (credential, row)
        for credential in credentials
        if (row := litellm_byok_provider(credential.provider)) is not None
        and row.id in providers
        and credential.kind is CredentialKind.API_KEY
        and credential_health(credential) in RUNNABLE_HEALTH
    ]


async def own_key_catalogs(
    session: AsyncSession,
    catalogs: ModelCatalogService,
    credentials: Sequence[UserCredential],
    credential_ids: frozenset[UUID],
) -> list[tuple[UserCredential, ModelCatalog | None]]:
    """Each runnable own key and its listing (None: offered, not listed), from the
    stored list if it owns it, else live. Named and default keys; others if none do."""
    catalogs = catalogs.reading(StoredAccountCatalogs(session))
    keys = routable_keys(catalogs.providers, credentials)
    by_provider: dict[CredentialProvider, list[UserCredential]] = {}
    for credential, _row in keys:
        by_provider.setdefault(credential.provider, []).append(credential)
    # Only named keys and each provider's default key (newest if none) are listed;
    # every key is still a route, and a first pick takes the newest.
    listed = credential_ids | {
        (preferred_credential(provider_keys) or provider_keys[0]).credential_id
        for provider_keys in by_provider.values()
    }
    fetched = await _listings(
        catalogs, [pair for pair in keys if pair[0].credential_id in listed]
    )
    # When none of a provider's listed keys offers a model, its other keys are
    # listed too, so a first pick still finds one if the default or newest has none.
    bare = {
        provider
        for provider, provider_keys in by_provider.items()
        if not any(
            lists_models(fetched.get(key.credential_id)) for key in provider_keys
        )
    }
    fetched |= await _listings(
        catalogs,
        [
            pair
            for pair in keys
            if pair[0].provider in bare and pair[0].credential_id not in fetched
        ],
    )
    # A pending account list keeps its named route and reason; registration queues
    # the sweep unless validation already supplied the list.
    unlisted = [
        key.credential_id for key, _row in keys if key.credential_id not in fetched
    ]
    if unlisted:
        # One query reloads every unlisted key, however many there are, so a key revoked
        # during the awaits is dropped, as a listed key is.
        await session.execute(
            select(UserCredential)
            .where(UserCredential.credential_id.in_(unlisted))
            .execution_options(populate_existing=True)
        )
    offered: list[tuple[UserCredential, ModelCatalog | None]] = []
    for credential, _row in keys:
        listing = fetched.get(credential.credential_id)
        if listing is None:
            if credential_health(credential) in RUNNABLE_HEALTH:
                offered.append((credential, None))
            continue
        await session.refresh(credential)
        if (
            credential_health(credential) in RUNNABLE_HEALTH
            and listing.credential_id == credential.credential_id
        ):
            offered.append((credential, listing))
    return offered
