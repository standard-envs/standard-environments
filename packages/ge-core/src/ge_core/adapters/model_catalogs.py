"""One catalog service over per-provider adapters (ticket 138.A).

Every surface that lists models -- agent roster, judge picker, submit
validation -- reads catalogs from here, in the port's ``ModelCatalog`` shape,
with reasons only from ``CatalogUnavailableReason``.
"""

from __future__ import annotations

import asyncio
import copy
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any, Protocol, cast

from ge_cli_core.models.model_providers import (
    MODEL_PROVIDERS,
    AccessMode,
    CatalogSource,
    ModelProvider,
    ModelSurface,
    litellm_byok_provider,
)
from ge_cli_core.models.platform_gateway_providers import PLATFORM_GATEWAY_PROVIDERS
from ge_cli_core.models.provider_upstreams import OpenRouterModelIndex, ProviderUpstream
from ge_core.adapters.cheaperinference_catalog import current_price
from ge_core.adapters.provider_http_catalogs import (
    DEFAULT_REFRESH_SECONDS,
    HTTP_CATALOG_ADAPTERS,
    row_priced,
)
from ge_core.models.credential import CredentialProvider
from ge_core.ports.model_gateway import (
    CatalogFreshness,
    CatalogModel,
    CatalogUnavailableReason,
    FreshnessRequirement,
    ModelCatalog,
    ModelCatalogSource,
    ModelCredentialRef,
    ModelGateway,
    ModelPrice,
)
from ge_core.ports.secrets import SecretStore

__all__ = [
    "FrozenProviderCatalog",
    "GatewayCatalogSource",
    "ModelCatalogService",
    "OpenRouterPriceIndex",
    "StoredAccountCatalog",
    "StoredCatalog",
    "build_model_catalog_service",
    "rank_and_filter_models",
    "unavailable_catalog",
]


class StoredCatalog(Protocol):
    """A public catalog a database row owns: a display read takes it, no fetch."""

    async def read(self) -> ModelCatalog | None:
        """The stored snapshot, or None before the first sync wrote it."""
        ...


class _StoredListSource(ModelCatalogSource, Protocol):
    """A source whose public list is a stored row, as `has_stored_list` says."""

    def reading_public(self, stored: StoredCatalog) -> ModelCatalogSource:
        """A copy of this source whose page reads of the public list take *stored*."""
        ...


class StoredAccountCatalog(Protocol):
    """A credential's own account list, kept in a database row; page reads take it."""

    async def read(
        self, provider: ModelProvider, credential: ModelCredentialRef
    ) -> ModelCatalog | None:
        """The credential's stored list, or None to list live: another key of its
        group took the list, or the credential is gone."""
        ...


def unavailable_catalog(
    provider: ModelProvider, endpoint: str, reason: CatalogUnavailableReason
) -> ModelCatalog:
    """An empty catalog carrying only its reason — the honest absent state."""
    return ModelCatalog(
        provider=provider.credential_provider,
        credential_id=None,
        endpoint=endpoint,
        freshness=CatalogFreshness.UNAVAILABLE,
        models=(),
        observed_at=None,
        fresh_until=None,
        stale_until=None,
        reason=reason,
    )


def _rank(model: CatalogModel, needle: str) -> int:
    """0 exact, 1 prefix, 2 substring -- over id and display name."""
    haystacks = (model.provider_model_id.lower(), model.display_name.lower())
    if any(haystack == needle for haystack in haystacks):
        return 0
    if any(haystack.startswith(needle) for haystack in haystacks):
        return 1
    return 2


def rank_and_filter_models(
    models: Sequence[CatalogModel],
    *,
    query: str | None = None,
    free_only: bool = False,
) -> list[CatalogModel]:
    """Search a retained snapshot (ticket 169): id/display name, exact then
    prefix then substring; ``models`` is expected pre-sorted by id."""
    needle = query.strip().lower() if query else ""
    matched = [
        model
        for model in models
        if (not free_only or model.is_free)
        and (
            not needle
            or needle in model.provider_model_id.lower()
            or needle in model.display_name.lower()
        )
    ]
    if not needle:
        return matched
    return sorted(
        matched, key=lambda model: (_rank(model, needle), model.provider_model_id)
    )


class FrozenProviderCatalog:
    """The provider row's measured enumeration, served as a catalog."""

    def __init__(self, provider: ModelProvider, endpoint: str | None = None) -> None:
        self._provider = provider
        self._endpoint = endpoint or f"{provider.id} (frozen, probed)"

    async def list_models(
        self,
        credential: ModelCredentialRef | None,
        freshness: FreshnessRequirement,
    ) -> ModelCatalog:
        del credential, freshness  # a probed record is not credential-scoped
        provider = self._provider
        return ModelCatalog(
            provider=provider.credential_provider,
            credential_id=None,
            endpoint=self._endpoint,
            freshness=CatalogFreshness.FRESH,
            models=tuple(
                CatalogModel(
                    provider_model_id=model.slug,
                    harbor_model_name=provider.harbor_model_name(model.slug),
                    display_name=model.display_name,
                    efforts=tuple(sorted(model.efforts)),
                )
                for model in provider.frozen_models
            ),
            observed_at=None,
            fresh_until=None,
            stale_until=None,
            provider_total=len(provider.frozen_models),
        )


class GatewayCatalogSource:
    """A ``ModelGateway`` served as a catalog source, credential-scoped unless
    the row's own ``catalog_public`` fact says the list endpoint needs none (193)."""

    def __init__(
        self,
        provider: ModelProvider,
        gateway: ModelGateway,
        stored: StoredCatalog | None = None,
    ) -> None:
        """Serve *gateway* as *provider*'s catalog, display reads from *stored*."""
        self._provider = provider
        self._gateway = gateway
        self._stored = stored
        self._stored_account: StoredAccountCatalog | None = None

    @property
    def has_stored_account(self) -> bool:
        """Whether this source reads a key's account list from storage."""
        return self._stored_account is not None

    def reading(self, stored_account: StoredAccountCatalog) -> GatewayCatalogSource:
        """Bind a request-local account reader, leaving the public source unchanged."""
        view = copy.copy(self)
        view._stored_account = stored_account
        return view

    def reading_public(self, stored: StoredCatalog) -> GatewayCatalogSource:
        """A copy of this source whose page reads of the public list take *stored*."""
        view = copy.copy(self)
        view._stored = stored
        return view

    @property
    def has_platform_key(self) -> bool:
        return self._provider.catalog_public

    @property
    def has_stored_list(self) -> bool:
        """Whether this row's display reads take a stored snapshot."""
        return self._stored is not None

    def clear_cache(self) -> None:
        clear = getattr(self._gateway, "clear_cache", None)
        if callable(clear):
            clear()

    async def list_models(
        self,
        credential: ModelCredentialRef | None,
        freshness: FreshnessRequirement,
    ) -> ModelCatalog:
        """List the models: given a store, a public provider's display read takes the
        stored row; without one, or for admission, it goes live; others read by key."""
        if self._provider.catalog_public:
            # 193: one shared anonymous catalog; a caller's key adds nothing.
            if (
                self._stored is not None
                and freshness is FreshnessRequirement.DISPLAY_ALLOW_STALE
            ):
                # Display reads take the stored row; admission stays live. Review
                # (no admission or rate limit before this read) does not hold: Code
                # rule 12 bars a cap with no incident; rule 13 bars holding the list.
                return await self._stored.read() or unavailable_catalog(
                    self._provider,
                    self._provider.harbor_model_prefix,
                    CatalogUnavailableReason.PROVIDER_UNAVAILABLE,
                )
            return await self._gateway.list_models(None, freshness)
        if credential is None:
            return unavailable_catalog(
                self._provider,
                self._provider.harbor_model_prefix,
                CatalogUnavailableReason.CREDENTIAL_UNUSABLE,
            )
        return await self._gateway.list_models(credential, freshness)

    async def list_account_models(
        self,
        credential: ModelCredentialRef,
        freshness: FreshnessRequirement,
    ) -> ModelCatalog:
        """Use the account row for display; admission still forces the caller's key."""
        if (
            self._stored_account is not None
            and freshness is FreshnessRequirement.DISPLAY_ALLOW_STALE
        ):
            catalog = await self._stored_account.read(self._provider, credential)
            if catalog is not None:
                return catalog
            return replace(
                unavailable_catalog(
                    self._provider,
                    self._provider.harbor_model_prefix,
                    CatalogUnavailableReason.CREDENTIAL_UNUSABLE,
                ),
                credential_id=credential.credential_id,
            )
        return await self._gateway.list_models(credential, freshness)


#: The provider row whose public catalog prices an unpriced own-key listing.
OPENROUTER_PROVIDER_ID = "openrouter"


class ModelCatalogService:
    """Catalogs for every provider row, from that row's adapter."""

    def __init__(
        self,
        sources: Mapping[str, ModelCatalogSource],
        providers: Mapping[str, ModelProvider] = MODEL_PROVIDERS,
    ) -> None:
        self._sources = dict(sources)
        self._providers = dict(providers)

    @property
    def providers(self) -> Mapping[str, ModelProvider]:
        return self._providers

    def providers_for(self, surface: ModelSurface) -> tuple[ModelProvider, ...]:
        return tuple(
            provider
            for provider in self._providers.values()
            if provider.serves(surface)
        )

    def provider_for_harness(self, harness: str) -> ModelProvider | None:
        for provider in self._providers.values():
            if provider.harness == harness and provider.serves(ModelSurface.RUN):
                return provider
        return None

    def has_platform_key(self, provider_id: str) -> bool:
        return bool(getattr(self._sources.get(provider_id), "has_platform_key", False))

    def platform_keyed_provider_ids(self) -> tuple[str, ...]:
        """191: providers whose live catalog the operator's key enumerates."""
        return tuple(pid for pid in self._sources if self.has_platform_key(pid))

    def stored_provider_ids(self) -> tuple[str, ...]:
        """The providers whose list is a stored row a sync keeps: public lists and
        direct providers that have a platform key."""
        return tuple(
            pid
            for pid, source in self._sources.items()
            if getattr(source, "has_stored_list", False)
        )

    def reads_stored_account(self, provider_id: str) -> bool:
        """Whether *provider_id*'s credential page read takes a stored list."""
        return bool(
            getattr(self._sources.get(provider_id), "has_stored_account", False)
        )

    def can_read_account_catalog(
        self, provider_id: str, *, own_key: bool = False
    ) -> bool:
        """Whether a source serves accounts; own-key routes also use list_models."""
        source = self._sources.get(provider_id)
        return source is not None and (
            own_key or getattr(source, "list_account_models", None) is not None
        )

    def reading(self, stored_account: StoredAccountCatalog) -> ModelCatalogService:
        """This service with a credential's page read taken from *stored_account*."""
        view = copy.copy(self)
        view._sources = {
            provider_id: bind(stored_account) if callable(bind) else source
            for provider_id, source in self._sources.items()
            for bind in [getattr(source, "reading", None)]
        }
        return view

    def reading_public(
        self, stored: Callable[[ModelProvider], StoredCatalog]
    ) -> ModelCatalogService:
        """This service with each stored public list read through *stored*."""
        view = copy.copy(self)
        view._sources = dict(self._sources)
        for provider_id in self.stored_provider_ids():
            # Review finding (a stored list without `reading_public` raises) stands: if
            # it were skipped, it would take a second connection and nobody would know.
            source = cast(_StoredListSource, self._sources[provider_id])
            view._sources[provider_id] = source.reading_public(
                stored(self._providers[provider_id])
            )
        return view

    def clear_cache(self, provider_id: str | None = None) -> tuple[str, ...]:
        """ "Refresh now" (191): drop cached catalogs and return the provider ids
        that actually had a cache to drop; sources without one are not listed."""
        if provider_id is None:
            sources = list(self._sources.items())
        elif provider_id in self._sources:
            sources = [(provider_id, self._sources[provider_id])]
        else:
            sources = []
        cleared: list[str] = []
        for pid, source in sources:
            clear = getattr(source, "clear_cache", None)
            if callable(clear):
                clear()
                cleared.append(pid)
        return tuple(cleared)

    async def catalog(
        self,
        provider_id: str,
        *,
        credential: ModelCredentialRef | None = None,
        freshness: FreshnessRequirement = FreshnessRequirement.DISPLAY_ALLOW_STALE,
    ) -> ModelCatalog:
        provider = self._providers.get(provider_id)
        if provider is None:
            raise KeyError(f"no provider row named {provider_id!r}")
        source = self._sources.get(provider_id)
        if source is None:
            return unavailable_catalog(
                provider,
                provider.id,
                CatalogUnavailableReason.PROVIDER_UNAVAILABLE,
            )
        return await source.list_models(credential, freshness)

    async def own_key_catalog(
        self,
        provider_id: str,
        *,
        credential: ModelCredentialRef | None,
        freshness: FreshnessRequirement,
        read_public: Callable[[], Awaitable[ModelCatalog]] | None = None,
        listed: ModelCatalog | None = None,
    ) -> ModelCatalog:
        """An own-key route's listing, priced by `own_key_priced`; OpenRouter's list is
        read only for a model the listing and row leave unpriced (2026-10-22)."""
        if listed is None:
            listed = await self.own_key_listing(
                provider_id, credential=credential, freshness=freshness
            )
        models = tuple(
            self.own_key_priced(provider_id, model, None) for model in listed.models
        )
        if self._can_borrow_openrouter_price(provider_id) and any(
            _needs_price(model) for model in models
        ):
            openrouter = (
                await read_public()
                if read_public is not None
                else await self.catalog(OPENROUTER_PROVIDER_ID, freshness=freshness)
            )
            if openrouter.freshness is CatalogFreshness.FRESH:
                prices = OpenRouterPriceIndex(openrouter)
                models = tuple(
                    self.own_key_priced(provider_id, model, prices) for model in models
                )
        if (
            listed.reason is CatalogUnavailableReason.CACHE_EXPIRED
            and listed.freshness is CatalogFreshness.STALE
            and any(_needs_price(model) for model in listed.models)
            and not any(_needs_price(model) for model in models)
        ):
            # Only expired prices made the list stale, and each now has a current one.
            return replace(
                listed, models=models, freshness=CatalogFreshness.FRESH, reason=None
            )
        return replace(listed, models=models)

    def own_key_priced(
        self,
        provider_id: str,
        model: CatalogModel,
        public: ModelCatalog | OpenRouterPriceIndex | None,
    ) -> CatalogModel:
        """*model* as a saved key's route prices it: its current listed price, else the
        row's however old, else OpenRouter's for the same model in *public*."""
        model = row_priced(
            self._providers[provider_id], model, datetime.now(UTC), own_key=True
        )
        if public is None or not _needs_price(model):
            return model
        price = self.openrouter_price_for(provider_id, model.provider_model_id, public)
        if price is None:
            return model
        return replace(model, price=price, availability_reason=None)

    async def own_key_listing(
        self,
        provider_id: str,
        *,
        credential: ModelCredentialRef | None,
        freshness: FreshnessRequirement,
    ) -> ModelCatalog:
        """Read the account listing a public catalog cannot provide for this key."""
        source = self._sources.get(provider_id)
        if credential is not None and hasattr(source, "list_account_models"):
            return await self.account_catalog(
                provider_id, credential=credential, freshness=freshness
            )
        return await self.catalog(
            provider_id, credential=credential, freshness=freshness
        )

    def own_key_price_needs_openrouter(
        self, provider_id: str, listed: ModelCatalog, model_id: str
    ) -> bool:
        """Whether this listed model can take a borrowed OpenRouter price."""
        return self._can_borrow_openrouter_price(provider_id) and any(
            model.provider_model_id == model_id and _needs_price(model)
            for model in listed.models
        )

    def openrouter_price_for(
        self,
        provider_id: str,
        model_id: str,
        public: ModelCatalog | OpenRouterPriceIndex,
    ) -> ModelPrice | None:
        """Find an own-key price match in a fresh public OpenRouter catalog."""
        if (
            not self._can_borrow_openrouter_price(provider_id)
            or public.freshness is not CatalogFreshness.FRESH
        ):
            return None
        provider = self._providers[provider_id]
        upstream = provider.upstream
        if upstream is None:
            return None
        if isinstance(public, ModelCatalog):
            public = OpenRouterPriceIndex(public)
        return public.price_for(upstream, model_id)

    def _can_borrow_openrouter_price(self, provider_id: str) -> bool:
        """Whether this registered own-key row has an eligible public price source."""
        provider = self._providers.get(provider_id)
        return bool(
            provider is not None
            and provider.upstream is not None
            and provider.upstream.openrouter_namespace is not None
            and litellm_byok_provider(
                provider.credential_provider, self._providers.values()
            )
            is provider
            and OPENROUTER_PROVIDER_ID in self._sources
        )

    async def account_catalog(
        self,
        provider_id: str,
        *,
        credential: ModelCredentialRef,
        freshness: FreshnessRequirement = FreshnessRequirement.ADMISSION_FRESH,
    ) -> ModelCatalog:
        """One credential's own account listing (424): only a source that can
        force the supplied credential over a platform key may answer."""
        provider = self._providers.get(provider_id)
        if provider is None:
            raise KeyError(f"no provider row named {provider_id!r}")
        source = self._sources.get(provider_id)
        list_account = getattr(source, "list_account_models", None)
        if not self.can_read_account_catalog(provider_id) or list_account is None:
            return unavailable_catalog(
                provider,
                provider.id,
                CatalogUnavailableReason.PROVIDER_UNAVAILABLE,
            )
        result: ModelCatalog = await list_account(credential, freshness)
        return result

    async def catalogs(
        self,
        surface: ModelSurface,
        *,
        credentials: Mapping[str, ModelCredentialRef] | None = None,
        freshness: FreshnessRequirement = FreshnessRequirement.DISPLAY_ALLOW_STALE,
        only: frozenset[str] | None = None,
    ) -> dict[str, ModelCatalog]:
        providers = tuple(
            provider
            for provider in self.providers_for(surface)
            if only is None or provider.id in only
        )
        held = credentials or {}
        results = await asyncio.gather(
            *(
                self.catalog(
                    provider.id,
                    credential=held.get(provider.id),
                    freshness=freshness,
                )
                for provider in providers
            )
        )
        return {
            provider.id: catalog
            for provider, catalog in zip(providers, results, strict=True)
        }


def build_model_catalog_service(
    model_gateway: ModelGateway,
    providers: Mapping[str, ModelProvider] = MODEL_PROVIDERS,
    *,
    secret_store: SecretStore | None = None,
    http_adapters: Mapping[str, Callable[..., ModelCatalogSource]] = (
        HTTP_CATALOG_ADAPTERS
    ),
    catalog_refresh_seconds: int = DEFAULT_REFRESH_SECONDS,
    catalog_keys: Mapping[CredentialProvider, str] | None = None,
    stored: Callable[[ModelProvider], StoredCatalog] | None = None,
) -> ModelCatalogService:
    """One adapter per row (provider-key fetch, gateway, frozen enumeration); none for a
    `USER_LISTED` row. No `secret_store`: no provider-key fetch."""
    keys = catalog_keys or {}
    sources: dict[str, ModelCatalogSource] = {}
    for provider in providers.values():
        if provider.catalog_source is CatalogSource.USER_LISTED:
            continue  # read from `user_cli_models`, never listed in this process
        http_adapter = http_adapters.get(provider.id)
        if http_adapter is not None and secret_store is not None:
            # A gateway provider's row already holds the gateway's own list, so it
            # gets no platform row of its own.
            readers: dict[str, Any] = {}
            if stored and provider.id not in PLATFORM_GATEWAY_PROVIDERS:
                readers["stored"] = stored(provider)
            sources[provider.id] = http_adapter(
                provider,
                secret_store,
                refresh_seconds=catalog_refresh_seconds,
                platform_key=keys.get(provider.credential_provider),
                **readers,
            )
        elif provider.catalog_source is CatalogSource.FROZEN_PROBED:
            sources[provider.id] = FrozenProviderCatalog(provider)
        elif provider.access_mode is AccessMode.API_KEY:
            # A public gateway row reads its display list from `stored(row)`. Review
            # (a caller without `stored`) does not hold: the CLI's one-shot sites fetch
            # live on purpose, and a cache for them would be the holder rule 13 forbids.
            sources[provider.id] = GatewayCatalogSource(
                provider,
                model_gateway,
                stored(provider) if stored and provider.catalog_public else None,
            )
    return ModelCatalogService(sources, providers)


def _needs_price(model: CatalogModel) -> bool:
    """Whether an OpenRouter quote could improve this model’s price estimate."""
    return current_price(model.price) is None


class OpenRouterPriceIndex:
    """Prices available to own-key models from one public snapshot."""

    def __init__(self, public: ModelCatalog) -> None:
        """Keep the last priced row per ID before checking for ambiguous names."""
        self.freshness = public.freshness
        self._prices = {
            model.provider_model_id: model.price
            for model in public.models
            if model.price is not None
        }
        self._ids = OpenRouterModelIndex(self._prices)

    def price_for(self, upstream: ProviderUpstream, model_id: str) -> ModelPrice | None:
        """Return the unique match for this upstream's model."""
        match = upstream.openrouter_match(model_id, self._ids)
        return self._prices.get(match) if match is not None else None
