"""One catalog fetch path for every API surface (ticket 138.A).

The roster and the judge picker read provider catalogs here, so a provider is
listed, credential-scoped and revocation-checked identically on both.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.session import session_turn
from ge_api.db.tables import UserCliModels, UserCredential
from ge_api.services.api_proxy import proxy_catalog
from ge_api.services.credentials import (
    credential_health,
    list_credentials,
    preferred_credential,
)
from ge_api.services.user_cli_models import (
    UNVERSIONED,
    ListingGroup,
    ListingVersionRefused,
    group_entries,
    last_attempt,
    legacy_request_sign_ins,
    listing_key,
    listing_sign_in,
    read_listing,
    request_covers,
    unusable_sign_ins,
)
from ge_cli_core.models.credential import CredentialKind
from ge_cli_core.models.model_providers import (
    AccessMode,
    CatalogSource,
    ModelProvider,
    ModelSurface,
    litellm_byok_provider,
)
from ge_core.adapters.model_catalogs import ModelCatalogService, unavailable_catalog
from ge_core.adapters.provider_http_catalogs import HTTP_CATALOG_ADAPTERS
from ge_core.cli_listing import listing_provider_id, model_from_json
from ge_core.models.credential import (
    RUNNABLE_HEALTH,
    credential_source_for,
)
from ge_core.ports.model_gateway import (
    CatalogFreshness,
    CatalogModel,
    CatalogUnavailableReason,
    FreshnessRequirement,
    ModelCatalog,
    ModelCredentialRef,
)

__all__ = [
    "UNVERSIONED",
    "CredentialScope",
    "ListingVersionRefused",
    "StoredAccountCatalogs",
    "listing_key",
    "user_listed_catalog",
    "enumeration_credential",
    "credential_models_catalog",
    "credential_live_account_catalog",
    "credential_ref",
    "credential_scope",
    "provider_for_credential",
    "stored_key_models",
    "single_provider_catalog",
    "borrowed_catalog",
    "rejected_elsewhere",
    "selected_account_catalog",
    "surface_catalogs",
]

logger = logging.getLogger(__name__)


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


def _group_of(provider: ModelProvider, credential: UserCredential) -> ListingGroup:
    """The listing group `credential` reads: its kind's, or its own on a per-key row."""
    harness = listing_provider_id(provider)
    return ListingGroup(
        user_id=credential.user_id,
        harness=harness,
        kind=credential.kind,
        sign_in=listing_sign_in(harness, credential.credential_id),
    )


async def _group_queued(
    session: AsyncSession,
    row: UserCliModels | None,
    credential: UserCredential,
    provider: ModelProvider,
    *,
    after: datetime | None = None,
) -> bool:
    """True when the group has a pending request, optionally newer than `after`."""
    if row is None or not row.requested:
        return False
    requests = [
        request
        for request in row.requested
        if after is None or datetime.fromisoformat(request["requested_at"]) > after
    ]
    group = _group_of(provider, credential)
    if any(request_covers(pending, group) for pending in requests):
        return True
    legacy = legacy_request_sign_ins(requests)
    if not legacy:
        return False
    if credential.credential_id in legacy:
        return True
    if group.sign_in is not None:
        return False
    return bool(
        await session.scalar(
            sa.select(
                sa.exists().where(
                    UserCredential.user_id == credential.user_id,
                    UserCredential.provider == provider.credential_provider,
                    UserCredential.kind == credential.kind,
                    UserCredential.credential_id.in_(legacy),
                )
            )
        )
    )


async def user_listed_catalog(
    session: AsyncSession,
    provider: ModelProvider,
    credential: UserCredential,
    *,
    version: str | None,
) -> ModelCatalog:
    """The list of `credential`'s group (its user, CLI and kind) at `version`, default
    the newest release, else the group's newest list; no read asks for a listing."""
    if credential.kind is CredentialKind.API_PROXY:
        return proxy_catalog(credential)
    row = await read_listing(
        session, user_id=credential.user_id, harness=listing_provider_id(provider)
    )
    return await listed_catalog(session, provider, credential, row, version=version)


async def listed_catalog(
    session: AsyncSession,
    provider: ModelProvider,
    credential: UserCredential,
    row: UserCliModels | None,
    *,
    version: str | None,
) -> ModelCatalog:
    """`user_listed_catalog` from the group row already read, so a caller that judged
    that row (its owner) answers from the same snapshot."""
    catalog = await _release_catalog(
        session, provider, credential, row, version=version
    )
    if (
        not provider.models_follow_account
        or version is None
        or catalog.freshness is not CatalogFreshness.FRESH
    ):
        return catalog
    current = await _release_catalog(session, provider, credential, row, version=None)
    if current.freshness is not CatalogFreshness.FRESH:
        return catalog
    models = _with_current(catalog.models, current.models)
    return replace(catalog, models=models, provider_total=len(models))


def _with_current(
    pinned: tuple[CatalogModel, ...], current: tuple[CatalogModel, ...]
) -> tuple[CatalogModel, ...]:
    """The pinned release's models with each current model and tier added, since the
    account and not the release sets them (`models_follow_account`)."""
    by_id = {model.provider_model_id: model for model in current}
    merged = [
        replace(
            model,
            efforts=model.efforts
            + tuple(
                tier
                for tier in by_id[model.provider_model_id].efforts
                if tier not in model.efforts
            ),
        )
        if model.provider_model_id in by_id
        else model
        for model in pinned
    ]
    held = {model.provider_model_id for model in pinned}
    return tuple(merged) + tuple(m for m in current if m.provider_model_id not in held)


async def _release_catalog(
    session: AsyncSession,
    provider: ModelProvider,
    credential: UserCredential,
    row: UserCliModels | None,
    *,
    version: str | None,
) -> ModelCatalog:
    """The group's list at `version` alone, or its newest list when that release
    has no good one."""
    harness = listing_provider_id(provider)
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
    group = _group_of(provider, credential).key
    versions = row.versions if row is not None else {}
    entries = group_entries(versions, group)
    queued = await _group_queued(session, row, credential, provider)
    if str(credential.credential_id) in unusable_sign_ins(versions, group):
        # This sign-in was refused. Other sign-ins can use the group's good list.
        # With only a refusal recorded, an untried sign-in reads `listing`.
        return unavailable(
            CatalogUnavailableReason.LISTING
            if queued
            else CatalogUnavailableReason.CREDENTIAL_UNUSABLE
        )
    listed_version, entry = key, entries.get(key)
    if (entry is None or entry["reason"] is not None) and entries:
        # The VM lists only its baked CLI; a pick with no good list reads the newest
        listed_version, entry = max(
            entries.items(), key=lambda item: item[1]["listed_at"]
        )
    if entry is None:
        # Reviewed (L4 #4): a request ages out only through the sweep's lease, two
        # expired leases recording listing_timed_out; with the sweep down `listing`
        # is the truth, and a reader-side clock would duplicate that rule. The
        # launcher's poll deadline tells the user the main VM has not listed it.
        return unavailable(CatalogUnavailableReason.LISTING)
    failure = entry.get("checked_reason") or entry["reason"]
    transient = failure is not None and CatalogUnavailableReason(failure).transient
    if transient and not entry["models"]:
        if queued and await _group_queued(
            session, row, credential, provider, after=last_attempt(entry)
        ):
            return unavailable(CatalogUnavailableReason.LISTING)
        return unavailable(CatalogUnavailableReason(failure))
    if entry["reason"] is not None and not transient:
        return unavailable(
            CatalogUnavailableReason.LISTING
            if queued or entry["reason"] == CatalogUnavailableReason.CREDENTIAL_UNUSABLE
            else CatalogUnavailableReason(entry["reason"])
        )
    listed_at = datetime.fromisoformat(entry["listed_at"])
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
        reason=CatalogUnavailableReason(failure) if transient else None,
        listed_release=None if listed_version == UNVERSIONED else listed_version,
    )


class StoredAccountCatalogs:
    """Each credential's own list as `user_cli_models` holds it, read on a request's
    own session, one read at a time since a session runs one statement at once."""

    def __init__(self, session: AsyncSession) -> None:
        """Read the lists on *session*."""
        self._session = session

    async def read(
        self, provider: ModelProvider, credential: ModelCredentialRef
    ) -> ModelCatalog | None:
        """The key's stored result, or None if the key is gone; a row stored without
        a provider takes the list's, as a live listing names it."""
        async with session_turn(self._session):
            row = await self._session.get(UserCredential, credential.credential_id)
            if row is None:
                return None
            stored = await read_listing(
                self._session,
                user_id=row.user_id,
                harness=listing_provider_id(provider),
            )
            catalog = await listed_catalog(
                self._session, provider, row, stored, version=None
            )
        # Review finding (`user_listed_catalog` keeps None), shown invalid: it serves
        # CLI sign-ins, and only a gateway pick, read here, is matched by provider.
        return replace(
            catalog,
            models=tuple(
                model
                if model.provider is not None
                else replace(model, provider=provider.credential_provider)
                for model in catalog.models
            ),
        )


async def stored_key_models(
    session: AsyncSession,
    user_id: str,
    keys: Sequence[tuple[UserCredential, ModelProvider]],
) -> dict[UUID, tuple[CatalogModel, ...]]:
    """The models in each of *user_id*'s keys' stored lists, from one query; a key whose
    list cannot be read is left out, so its caller treats the models as unlisted."""
    harnesses = sorted({listing_provider_id(provider) for _, provider in keys})
    try:
        found = await session.scalars(
            sa.select(UserCliModels)
            .where(
                UserCliModels.user_id == user_id,
                UserCliModels.harness.in_(harnesses),
            )
            .execution_options(populate_existing=True)
        )
        rows = {row.harness: row for row in found}
    # Review (narrow these catches, quote no fallback) does not hold: no unread list may
    # fail a preview. Lists with prices of their own (CheaperInference, Gradiated) have
    # no fallback: unpriced. DeepSeek's list holds its row price; Anthropic's and
    # OpenAI's hold none. The loop below runs no SQL for a saved-key row: no rollback.
    except Exception:  # noqa: BLE001 -- lists that cannot be read are absent ones
        logger.exception("stored model lists were not read")
        await session.rollback()
        return {}
    listed: dict[UUID, tuple[CatalogModel, ...]] = {}
    for credential, provider in keys:
        row = rows.get(listing_provider_id(provider))
        try:
            catalog = await listed_catalog(
                session, provider, credential, row, version=None
            )
        except Exception:  # noqa: BLE001 -- one bad list must not cost the others
            logger.exception("no stored list for key %s", credential.credential_id)
            continue
        listed[credential.credential_id] = catalog.models
    return listed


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
    catalog = await service.reading(StoredAccountCatalogs(session)).catalog(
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
    catalogs = await service.reading(StoredAccountCatalogs(session)).catalogs(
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
    service = service.reading(StoredAccountCatalogs(session))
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


def credential_live_account_catalog(
    session: AsyncSession, service: ModelCatalogService, credential: UserCredential
) -> bool:
    """Whether this credential reads a configured live account source.
    Read mode is independent of a pending retry or a successful response."""
    provider = provider_for_credential(service, credential)
    if provider is None or provider.catalog_source is not CatalogSource.LIVE_ENUMERATED:
        return False
    service = service.reading(StoredAccountCatalogs(session))
    own_key = (
        litellm_byok_provider(credential.provider, service.providers.values())
        is provider
    )
    return service.can_read_account_catalog(
        provider.id, own_key=own_key
    ) and not service.reads_stored_account(provider.id)


async def credential_models_catalog(
    session: AsyncSession,
    service: ModelCatalogService,
    credential: UserCredential,
    *,
    freshness: FreshnessRequirement | None = None,
) -> ModelCatalog:
    """One credential's own priced account catalog (424), read from its group's stored
    list where its source has one, independent of the roster's `choices` embedding."""
    if (
        credential.kind is CredentialKind.API_PROXY
        and credential_health(credential) in RUNNABLE_HEALTH
    ):
        return proxy_catalog(credential)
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
    service = service.reading(StoredAccountCatalogs(session))
    if freshness is None:
        freshness = (
            FreshnessRequirement.DISPLAY_ALLOW_STALE
            if service.reads_stored_account(provider.id)
            else FreshnessRequirement.ADMISSION_FRESH
        )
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
