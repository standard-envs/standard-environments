"""One catalog fetch path for every API surface (ticket 138.A).

The roster and the judge picker read provider catalogs here, so a provider is
listed, credential-scoped and revocation-checked identically on both.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace

from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import UserCredential
from ge_api.services.credentials import (
    credential_health,
    list_credentials,
    preferred_credential,
)
from ge_core.adapters.model_catalogs import ModelCatalogService, unavailable_catalog
from ge_core.adapters.provider_http_catalogs import HTTP_CATALOG_ADAPTERS
from ge_core.models.credential import (
    RUNNABLE_HEALTH,
    CredentialKind,
    credential_source_for,
)
from ge_core.models.model_providers import (
    AccessMode,
    CatalogSource,
    ModelProvider,
    ModelSurface,
)
from ge_core.ports.model_gateway import (
    CatalogFreshness,
    CatalogUnavailableReason,
    FreshnessRequirement,
    ModelCatalog,
    ModelCredentialRef,
)

__all__ = [
    "CredentialScope",
    "credential_scope",
    "single_provider_catalog",
    "surface_catalogs",
]


@dataclass(frozen=True)
class CredentialScope:
    """The one runnable vault credential each API-key provider may use,
    plus which subscription-CLI providers the caller can actually launch."""

    held: Mapping[str, UserCredential]
    refs: Mapping[str, ModelCredentialRef]
    cli_ready: frozenset[str]


def _ref(credential: UserCredential) -> ModelCredentialRef:
    return ModelCredentialRef(
        credential_id=credential.credential_id,
        owner_id=credential.user_id,
        provider=credential.provider,
        kind=credential.kind,
        secret_ref=credential.secret_ref,
        health=credential_health(credential),
        source=credential_source_for(credential.kind),
    )


def credential_scope(
    providers: Mapping[str, ModelProvider],
    credentials: Sequence[UserCredential],
) -> CredentialScope:
    """Bind each credential-scoped provider to its unique runnable credential."""
    held: dict[str, UserCredential] = {}
    cli_ready: set[str] = set()
    for provider in providers.values():
        if provider.access_mode is not AccessMode.API_KEY:
            if any(
                credential.provider is provider.credential_provider
                and credential.kind in provider.credential_kinds
                and credential_health(credential) in RUNNABLE_HEALTH
                for credential in credentials
            ):
                cli_ready.add(provider.id)
            if provider.id in HTTP_CATALOG_ADAPTERS and (
                CredentialKind.API_KEY in provider.credential_kinds
            ):
                # A subscription-CLI provider whose catalog is a direct HTTP
                # fetch (191, e.g. `claude-code`) needs its own API-key
                # credential for that fetch, never the CLI's subscription
                # auth -- and only providers wired to that fetcher, so a
                # codex-only credential churn cannot zero codex's catalog.
                runnable_api_key = [
                    credential
                    for credential in credentials
                    if credential.provider is provider.credential_provider
                    and credential.kind is CredentialKind.API_KEY
                    and credential_health(credential) in RUNNABLE_HEALTH
                ]
                selected = preferred_credential(runnable_api_key)
                if selected is not None:
                    held[provider.id] = selected
            continue
        runnable = [
            credential
            for credential in credentials
            if credential.provider is provider.credential_provider
            and credential.kind in provider.credential_kinds
            and credential_health(credential) in RUNNABLE_HEALTH
        ]
        selected = preferred_credential(runnable)
        if selected is not None:
            held[provider.id] = selected
    return CredentialScope(
        held=held,
        refs={key: _ref(value) for key, value in held.items()},
        cli_ready=frozenset(cli_ready),
    )


async def surface_catalogs(
    session: AsyncSession,
    service: ModelCatalogService,
    surface: ModelSurface,
    *,
    scope: CredentialScope,
    freshness: FreshnessRequirement = FreshnessRequirement.DISPLAY_ALLOW_STALE,
) -> tuple[dict[str, ModelCatalog], frozenset[str]]:
    """Catalogs by provider id, plus ids revoked while the fetch was in flight."""
    # A live CLI enumeration is host I/O; never spawn it for a caller who
    # holds no runnable credential for that path (Devin, PR 103).
    skipped = {
        provider.id: unavailable_catalog(
            provider, provider.id, CatalogUnavailableReason.CREDENTIAL_UNUSABLE
        )
        for provider in service.providers_for(surface)
        if provider.access_mode is not AccessMode.API_KEY
        and provider.catalog_source is CatalogSource.LIVE_ENUMERATED
        and provider.id not in scope.cli_ready
    }
    catalogs = await service.catalogs(
        surface,
        credentials=scope.refs,
        freshness=freshness,
        only=frozenset(
            provider.id
            for provider in service.providers_for(surface)
            if provider.id not in skipped
        ),
    )
    catalogs.update(skipped)
    revoked: set[str] = set()
    for provider_id, credential in scope.held.items():
        if provider_id not in catalogs:
            continue
        # Provider I/O holds no DB lock. Re-read health after the await so a
        # concurrent revocation cannot become reachable through a cache fill.
        await session.refresh(credential)
        if credential_health(credential) in RUNNABLE_HEALTH:
            continue
        revoked.add(provider_id)
        catalogs[provider_id] = replace(
            catalogs[provider_id],
            freshness=CatalogFreshness.UNAVAILABLE,
            models=(),
            fresh_until=None,
            stale_until=None,
            reason=CatalogUnavailableReason.CREDENTIAL_UNUSABLE,
        )
    return catalogs, frozenset(revoked)


async def single_provider_catalog(
    session: AsyncSession,
    service: ModelCatalogService,
    provider_id: str,
    *,
    user_id: str,
    freshness: FreshnessRequirement = FreshnessRequirement.DISPLAY_ALLOW_STALE,
) -> ModelCatalog:
    """One provider's catalog, credential-scoped and revocation-checked --
    `surface_catalogs`'s single-provider sibling (ticket 169)."""
    provider = service.providers[provider_id]
    credentials = await list_credentials(session, user_id=user_id)
    scope = credential_scope({provider_id: provider}, credentials)
    ref = scope.refs.get(provider_id)
    if ref is None:
        return unavailable_catalog(
            provider, provider_id, CatalogUnavailableReason.CREDENTIAL_UNUSABLE
        )
    catalog = await service.catalog(provider_id, credential=ref, freshness=freshness)
    # Same revocation-safety window as `surface_catalogs`: provider I/O holds
    # no DB lock, so health is re-read after the await, not before it.
    held = scope.held[provider_id]
    await session.refresh(held)
    if credential_health(held) in RUNNABLE_HEALTH:
        return catalog
    return replace(
        catalog,
        freshness=CatalogFreshness.UNAVAILABLE,
        models=(),
        fresh_until=None,
        stale_until=None,
        reason=CatalogUnavailableReason.CREDENTIAL_UNUSABLE,
    )
