"""One catalog fetch path for every API surface (ticket 138.A).

The roster and the judge picker read provider catalogs here, so a provider is
listed, credential-scoped and revocation-checked identically on both.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.clock import database_now
from ge_api.db.tables import UserCredential
from ge_api.services.credentials import (
    credential_health,
    list_credentials,
    preferred_credential,
)
from ge_api.services.harness_releases import is_cataloged, newest_release
from ge_api.services.user_cli_models import last_attempt, read_listing, request_listing
from ge_core.adapters.model_catalogs import ModelCatalogService, unavailable_catalog
from ge_core.adapters.provider_http_catalogs import HTTP_CATALOG_ADAPTERS
from ge_core.cli_listing import listing_row, model_from_json
from ge_core.harbor.harness_releases import harness_release
from ge_core.models.credential import (
    RUNNABLE_HEALTH,
    credential_source_for,
)
from ge_core.models.model_providers import (
    AccessMode,
    CatalogSource,
    ModelProvider,
    ModelSurface,
    litellm_byok_provider,
)
from ge_core.ports.model_gateway import (
    CatalogFreshness,
    CatalogUnavailableReason,
    FreshnessRequirement,
    ModelCatalog,
    ModelCredentialRef,
)

logger = logging.getLogger(__name__)

__all__ = [
    "UNVERSIONED",
    "CredentialScope",
    "ListingVersionRefused",
    "listing_key",
    "user_listed_catalog",
    "enumeration_credential",
    "cancel_platform_catalog_warm",
    "credential_models_catalog",
    "credential_ref",
    "credential_scope",
    "provider_for_credential",
    "schedule_platform_catalog_warm",
    "single_provider_catalog",
    "borrowed_catalog",
    "rejected_elsewhere",
    "selected_account_catalog",
    "surface_catalogs",
]


@dataclass(frozen=True)
class CredentialScope:
    """The one runnable vault credential each API-key provider may use,
    plus which subscription-CLI providers the caller can actually launch."""

    held: Mapping[str, UserCredential]
    refs: Mapping[str, ModelCredentialRef]
    cli_ready: frozenset[str]


# An in-place edit keeps a credential's id and health, so a listing counts only
# if its key held still across the fetch; a moving key is listed again this often.
_LISTING_FOLLOWS = 3


#: The version key of a list that does not vary by CLI version (Claude's API).
UNVERSIONED = "*"


#: A stored list older than this is still read, and the main VM is asked for a fresh
#: one, so a model a provider ships appears without a manual refresh (2026-10-07).
RELIST_AFTER = timedelta(hours=6)
#: 2026-11-17: the launcher showed a stored invalid_response and refused the
#: harness before a card existed. A page read of that one reason, older than
#: this, asks again. Not a timer: the read is the page load, as RELIST_AFTER is.
#: Review (2026-11-17): credential_unusable is not retried; the user signs in.
FAILED_LIST_RETRY = timedelta(seconds=30)


class ListingVersionRefused(ValueError):
    """A picked version that is not a cataloged release of the CLI."""


async def listing_key(
    session: AsyncSession, provider: ModelProvider, version: str | None
) -> str | None:
    """The `versions` key a read of `provider` uses: `*` for an unversioned list,
    the picked version once it is a cataloged release, else the newest live one."""
    harness = provider.harness or ""
    row = listing_row(harness)
    if row is not None and not row.per_version:
        return UNVERSIONED
    if version is None:
        newest = await newest_release(session, harness)
        return None if newest is None else newest.version
    release = harness_release(harness)
    # Withdrawn releases stay readable, so a retry at its frozen version still lists.
    if (
        release is None
        or not release.admits(version)
        or not await is_cataloged(session, harness, version)
    ):
        raise ListingVersionRefused(f"{harness} has no release {version!r}")
    return version


async def _request_listing_now(
    session: AsyncSession,
    *,
    user_id: str,
    harness: str,
    credential_id: UUID,
    version: str,
) -> None:
    """Commit the request on its own, so a refusal that rolls the caller back
    still leaves the main VM asked; a borrowed connection joins by savepoint."""
    factory = async_sessionmaker(
        bind=session.bind,
        expire_on_commit=False,
        join_transaction_mode="create_savepoint",
    )
    async with factory.begin() as own:
        await request_listing(
            own,
            user_id=user_id,
            harness=harness,
            credential_id=credential_id,
            version=version,
        )


async def user_listed_catalog(
    session: AsyncSession,
    provider: ModelProvider,
    credential: UserCredential,
    *,
    version: str | None,
) -> ModelCatalog:
    """`credential`'s own list for a `USER_LISTED` row at `version` (default the newest
    release), else its newest list; with none yet, asks the main VM: `listing`."""
    harness = provider.harness or ""
    key = await listing_key(session, provider, version)
    endpoint = f"{harness} {key}" if key is not None else harness

    def unavailable(reason: CatalogUnavailableReason) -> ModelCatalog:
        """An unavailable catalog for this sign-in's list, carrying `reason`."""
        return ModelCatalog(
            provider=provider.credential_provider,
            credential_id=credential.credential_id,
            endpoint=endpoint,
            freshness=CatalogFreshness.UNAVAILABLE,
            models=(),
            observed_at=None,
            fresh_until=None,
            stale_until=None,
            reason=reason,
        )

    if key is None:
        return unavailable(CatalogUnavailableReason.LISTING_UNSUPPORTED)
    row = await read_listing(session, user_id=credential.user_id, harness=harness)
    mine = str(credential.credential_id)
    entries = {
        listed: sign_ins[mine]
        for listed, sign_ins in (row.versions.items() if row is not None else ())
        if mine in sign_ins
    }
    queued = row is not None and any(
        pending["credential_id"] == mine for pending in row.requested
    )
    listed_version, entry = key, entries.get(key)
    if (entry is None or entry["reason"] is not None) and entries:
        # The VM lists only its baked CLI; a pick with no good list reads the newest
        listed_version, entry = max(
            entries.items(), key=lambda item: item[1]["listed_at"]
        )
    if entry is None:
        if not queued:
            await _request_listing_now(
                session,
                user_id=credential.user_id,
                harness=harness,
                credential_id=credential.credential_id,
                version=key,
            )
        # Reviewed (L4 #4): a request ages out only through the sweep's lease, two
        # expired leases recording listing_timed_out; with the sweep down `listing`
        # is the truth, and a reader-side clock would duplicate that rule. The
        # launcher's poll deadline tells the user the main VM has not listed it.
        return unavailable(CatalogUnavailableReason.LISTING)
    if entry["reason"] is not None:
        if queued:
            return unavailable(CatalogUnavailableReason.LISTING)
        failed_at = datetime.fromisoformat(entry["listed_at"])
        if (
            entry["reason"] == CatalogUnavailableReason.INVALID_RESPONSE.value
            and failed_at + FAILED_LIST_RETRY < await database_now(session)
        ):
            await _request_listing_now(
                session,
                user_id=credential.user_id,
                harness=harness,
                credential_id=credential.credential_id,
                version=key,
            )
            return unavailable(CatalogUnavailableReason.LISTING)
        return unavailable(CatalogUnavailableReason(entry["reason"]))
    listed_at = datetime.fromisoformat(entry["listed_at"])
    newest = max(last_attempt(listed) for listed in entries.values())
    if not queued and newest + RELIST_AFTER < await database_now(session):
        # The sign-in's newest attempt decides: the sweep lists its baked CLI only.
        await _request_listing_now(
            session,
            user_id=credential.user_id,
            harness=harness,
            credential_id=credential.credential_id,
            version=key,
        )
    models = tuple(model_from_json(model) for model in entry["models"])
    return ModelCatalog(
        provider=provider.credential_provider,
        credential_id=credential.credential_id,
        endpoint=f"{harness} {listed_version}",
        freshness=CatalogFreshness.FRESH,
        models=models,
        observed_at=listed_at,
        fresh_until=None,
        stale_until=None,
        provider_total=len(models),
        listed_release=None if listed_version == UNVERSIONED else listed_version,
    )


def credential_ref(credential: UserCredential) -> ModelCredentialRef:
    return ModelCredentialRef(
        credential_id=credential.credential_id,
        owner_id=credential.user_id,
        provider=credential.provider,
        kind=credential.kind,
        secret_ref=credential.secret_ref,
        health=credential_health(credential),
        source=credential_source_for(credential.kind),
    )


def enumeration_credential(
    provider: ModelProvider,
    credentials: Sequence[UserCredential],
    *,
    selected: UserCredential | None = None,
) -> UserCredential | None:
    """Roster and admission share this: first preferred credential in the row's
    catalog-kind order; a selected accepted kind wins unless the pick's kind differs."""
    pick: UserCredential | None = None
    for kind in provider.catalog_credential_kinds:
        runnable = [
            credential
            for credential in credentials
            if credential.provider is provider.credential_provider
            and credential.kind is kind
            and credential_health(credential) in RUNNABLE_HEALTH
        ]
        pick = preferred_credential(runnable)
        if pick is not None:
            break
    if (
        selected is not None
        and selected.provider is provider.credential_provider
        and selected.kind in provider.catalog_credential_kinds
        and (pick is None or pick.kind is selected.kind)
    ):
        return selected
    return pick


def borrowed_catalog(
    provider: ModelProvider, catalog: ModelCatalog, selected: UserCredential
) -> bool:
    """`selected` cannot list the account API (a codex subscription) yet this list is
    another credential's; its own source answers instead, e.g. the CLI (2026-09-30)."""
    return (
        selected.kind in provider.credential_kinds
        and selected.kind not in provider.catalog_credential_kinds
        and catalog.credential_id not in (None, selected.credential_id)
    )


def rejected_elsewhere(catalog: ModelCatalog, selected: UserCredential) -> bool:
    """True when the catalog is unavailable through a credential other than the one
    launching, for any reason; that key's failure must not hide `selected`'s list."""
    return (
        catalog.freshness is CatalogFreshness.UNAVAILABLE
        and catalog.credential_id is not None
        and catalog.credential_id != selected.credential_id
    )


async def selected_account_catalog(
    session: AsyncSession,
    service: ModelCatalogService,
    provider: ModelProvider,
    selected: UserCredential,
    *,
    version: str | None = None,
) -> ModelCatalog:
    """`selected`'s own list for this row, rechecked for revocation (391 r3); a
    `USER_LISTED` row reads that sign-in's stored list at `version` instead."""
    if provider.catalog_source is CatalogSource.USER_LISTED:
        return await user_listed_catalog(session, provider, selected, version=version)
    catalog = await service.catalog(
        provider.id,
        credential=credential_ref(selected),
        freshness=FreshnessRequirement.DISPLAY_ALLOW_STALE,
    )
    # Same recheck as surface_catalogs: provider I/O held no DB lock, so a
    # revocation during the fetch must not surface through this catalog.
    await session.refresh(selected)
    if credential_health(selected) in RUNNABLE_HEALTH or provider.catalog_public:
        return catalog
    return replace(
        catalog,
        freshness=CatalogFreshness.UNAVAILABLE,
        models=(),
        fresh_until=None,
        stale_until=None,
        reason=CatalogUnavailableReason.CREDENTIAL_UNUSABLE,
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
            if provider.catalog_credential_kinds:
                # A subscription-CLI row with a live HTTP catalog (191/192)
                # enumerates with the one credential `enumeration_credential` picks.
                picked = enumeration_credential(provider, credentials)
                if picked is not None:
                    held[provider.id] = picked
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
        refs={key: credential_ref(value) for key, value in held.items()},
        cli_ready=frozenset(cli_ready),
    )


async def surface_catalogs(
    session: AsyncSession,
    service: ModelCatalogService,
    surface: ModelSurface,
    *,
    scope: CredentialScope,
    freshness: FreshnessRequirement = FreshnessRequirement.DISPLAY_ALLOW_STALE,
    exclude: frozenset[str] = frozenset(),
) -> tuple[dict[str, ModelCatalog], frozenset[str]]:
    """Catalogs by provider id, plus ids revoked while the fetch was in flight;
    `exclude` names rows the caller serves from elsewhere, so none is fetched."""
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
        and not service.has_platform_key(provider.id)
    }
    # Stored lists are read here, never fetched: no CLI runs in an API process.
    listed = {
        provider.id: (
            await user_listed_catalog(
                session, provider, scope.held[provider.id], version=None
            )
            if provider.id in scope.held
            else unavailable_catalog(
                provider, provider.id, CatalogUnavailableReason.CREDENTIAL_UNUSABLE
            )
        )
        for provider in service.providers_for(surface)
        if provider.catalog_source is CatalogSource.USER_LISTED
        and provider.id not in exclude
    }
    catalogs = await service.catalogs(
        surface,
        credentials=scope.refs,
        freshness=freshness,
        only=frozenset(
            provider.id
            for provider in service.providers_for(surface)
            if provider.id not in skipped
            and provider.id not in exclude
            and provider.id not in listed
            and provider.catalog_source is not CatalogSource.USER_LISTED
        ),
    )
    catalogs.update(skipped)
    catalogs.update(listed)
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
        if service.providers[provider_id].catalog_public:
            continue  # 193: a revoked key changes launch identity, not the public list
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
    if ref is None and not service.has_platform_key(provider_id):
        return unavailable_catalog(
            provider, provider_id, CatalogUnavailableReason.CREDENTIAL_UNUSABLE
        )
    held = scope.held.get(provider_id)
    if held is None:
        # A platform-key fetch has no per-user credential to revoke.
        return await service.catalog(provider_id, credential=ref, freshness=freshness)
    for _ in range(_LISTING_FOLLOWS):
        listed = held.secret_ref
        catalog = await service.catalog(
            provider_id, credential=ref, freshness=freshness
        )
        # Same revocation-safety window as `surface_catalogs`: provider I/O holds
        # no DB lock, so health is re-read after the await, not before it.
        await session.refresh(held)
        if held.secret_ref == listed:
            break
        ref = credential_ref(held)
    if held.secret_ref == listed and (
        credential_health(held) in RUNNABLE_HEALTH or provider.catalog_public
    ):
        return catalog
    return replace(
        catalog,
        freshness=CatalogFreshness.UNAVAILABLE,
        models=(),
        fresh_until=None,
        stale_until=None,
        reason=CatalogUnavailableReason.CREDENTIAL_UNUSABLE,
    )


def provider_for_credential(
    service: ModelCatalogService, credential: UserCredential
) -> ModelProvider | None:
    """The live-HTTP-catalog row this credential can enumerate (424), or
    `None` when its provider has no such adapter. A direct HTTP adapter row
    wins over a CLI row sharing the credential provider (`openai` over `codex`)."""
    own_key = litellm_byok_provider(credential.provider, service.providers.values())
    if own_key is not None and credential.kind in own_key.catalog_credential_kinds:
        # The launcher asks this listing only for own-key routes (2026-10-22).
        return own_key
    matching = [
        provider
        for provider in service.providers.values()
        if provider.credential_provider is credential.provider
        and credential.kind in provider.catalog_credential_kinds
    ]
    direct = [provider for provider in matching if provider.id in HTTP_CATALOG_ADAPTERS]
    chosen = direct or matching
    return chosen[0] if chosen else None


async def credential_models_catalog(
    session: AsyncSession,
    service: ModelCatalogService,
    credential: UserCredential,
    *,
    freshness: FreshnessRequirement = FreshnessRequirement.ADMISSION_FRESH,
) -> ModelCatalog:
    """One credential's own priced account catalog (424): fetched once per
    credential, independent of the roster's per-agent `choices` embedding.
    Admission-fresh so a listing never shows prices launch would re-price."""
    provider = provider_for_credential(service, credential)
    # An unusable credential is refused before its key goes anywhere.
    reason = (
        CatalogUnavailableReason.LISTING_UNSUPPORTED
        if provider is None
        else CatalogUnavailableReason.CREDENTIAL_UNUSABLE
        if credential_health(credential) not in RUNNABLE_HEALTH
        else None
    )
    if provider is None or reason is not None:
        return ModelCatalog(
            provider=credential.provider,
            credential_id=credential.credential_id,
            endpoint=f"{credential.provider.value} (no live catalog)",
            freshness=CatalogFreshness.UNAVAILABLE,
            models=(),
            observed_at=None,
            fresh_until=None,
            stale_until=None,
            reason=reason,
        )
    if provider.catalog_source is CatalogSource.USER_LISTED:
        return await user_listed_catalog(session, provider, credential, version=None)
    for _ in range(_LISTING_FOLLOWS):
        listed = credential.secret_ref
        catalog = (
            await service.own_key_catalog(
                provider.id, credential=credential_ref(credential), freshness=freshness
            )
            if litellm_byok_provider(credential.provider, service.providers.values())
            is provider
            else await service.account_catalog(
                provider.id, credential=credential_ref(credential), freshness=freshness
            )
        )
        # Same revocation-safety window as `single_provider_catalog`: provider I/O
        # holds no DB lock, so health is re-read after the await, not before it.
        await session.refresh(credential)
        if credential.secret_ref == listed:
            break
    if (
        credential.secret_ref == listed
        and credential_health(credential) in RUNNABLE_HEALTH
    ):
        return catalog
    return replace(
        catalog,
        freshness=CatalogFreshness.UNAVAILABLE,
        models=(),
        fresh_until=None,
        stale_until=None,
        reason=CatalogUnavailableReason.CREDENTIAL_UNUSABLE,
    )


def schedule_platform_catalog_warm(
    service: ModelCatalogService,
) -> list[asyncio.Task[None]]:
    """191: warm every platform-keyed catalog on API start, best-effort."""
    return [
        asyncio.create_task(_warm_one_platform_catalog(service, provider_id))
        for provider_id in service.platform_keyed_provider_ids()
    ]


async def cancel_platform_catalog_warm(tasks: Sequence[asyncio.Task[None]]) -> None:
    """Shutdown: cancel and await the warm-up tasks so no HTTP cleanup outlives
    the loop (Codex, PR 262)."""
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


async def _warm_one_platform_catalog(
    service: ModelCatalogService, provider_id: str
) -> None:
    try:
        await service.catalog(provider_id)
    except Exception:  # noqa: BLE001 -- a broken key must not block boot
        logger.warning("platform catalog warm-up failed for %s", provider_id)
