"""Provider-neutral model catalog and route contracts (ADR-0003)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import ROUND_CEILING, Decimal
from enum import StrEnum
from typing import Literal, Protocol, cast, runtime_checkable
from uuid import UUID

from ge_cli_core.models.model_providers import RETIRED_MODELS
from ge_cli_core.models.model_shapes import gateway_selection_id
from ge_core.models.credential import (
    CredentialHealth,
    CredentialKind,
    CredentialProvider,
)
from ge_core.models.market import CredentialSource
from ge_core.ports.meter import SpendCeiling

#: The route columns' scale (`Numeric(30, 18)`); every price is bounded to it.
PRICE_FRACTIONAL_DIGITS = 18


def bound_price(value: Decimal) -> Decimal:
    """Hold a quoted price to the route columns' scale, rounding up so no
    stored price undercounts the quote; every catalog adapter calls this."""
    if -cast(int, value.as_tuple().exponent) <= PRICE_FRACTIONAL_DIGITS:
        return value
    return value.quantize(
        Decimal(1).scaleb(-PRICE_FRACTIONAL_DIGITS), rounding=ROUND_CEILING
    )


#: How long any provider's model list is reused before the next read re-fetches
#: it: CLI, direct provider API and OpenRouter alike (2026-09-30).
MODEL_LIST_REFRESH_SECONDS = 300


class FreshnessRequirement(StrEnum):
    DISPLAY_ALLOW_STALE = "display_allow_stale"
    ADMISSION_FRESH = "admission_fresh"


class CatalogFreshness(StrEnum):
    FRESH = "fresh"
    STALE = "stale"
    UNAVAILABLE = "unavailable"


class CatalogUnavailableReason(StrEnum):
    """Why a catalog is unavailable and whether it is transient or retryable."""

    _transient: bool
    _retryable: bool

    def __new__(
        cls, value: str, transient: bool | None = None, retryable: bool | None = None
    ):
        """Require each reason to declare both outcome properties."""
        if transient is None or retryable is None:
            raise TypeError("catalog reason must declare transience and retryability")
        member = str.__new__(cls, value)
        member._value_ = value
        member._transient = transient
        member._retryable = retryable
        return member

    CREDENTIAL_UNUSABLE = ("credential_unusable", False, False)
    HARBOR_UNAVAILABLE = ("harbor_unavailable", True, True)
    PROVIDER_TIMEOUT = ("provider_timeout", True, True)
    PROVIDER_RATE_LIMITED = ("provider_rate_limited", True, True)
    PROVIDER_UNAVAILABLE = ("provider_unavailable", True, True)
    INVALID_RESPONSE = ("invalid_response", False, False)
    RESPONSE_TOO_LARGE = ("response_too_large", True, False)
    #: The relay connector session changed while the probe was in flight.
    CONNECTOR_REPLACED = ("connector_replaced", True, True)
    CACHE_EXPIRED = ("cache_expired", True, True)
    #: No operator platform key and no caller credential either (191).
    PLATFORM_KEY_MISSING = ("platform_key_missing", True, False)
    #: The credential's provider row declares no catalog kind for it (488).
    LISTING_UNSUPPORTED = ("listing_unsupported", True, False)
    #: The operator's platform key was rejected; only the operator can fix it.
    PLATFORM_KEY_UNUSABLE = ("platform_key_unusable", True, False)
    #: The main VM is listing this sign-in at this version; read again shortly.
    LISTING = ("listing", True, False)
    #: Every main-VM attempt at that listing expired without a result.
    LISTING_TIMED_OUT = ("listing_timed_out", True, False)

    @property
    def transient(self) -> bool:
        """Whether the provider's failure gives no verdict on the model list."""
        return self._transient

    @property
    def retryable(self) -> bool:
        """Whether a failed listing can be retried on this worker."""
        return self._retryable


def retryable_catalog_failure(reason: str | None) -> bool:
    """Whether a catalog result asks its listing to retry."""
    return reason is not None and CatalogUnavailableReason(reason).retryable


@dataclass(frozen=True, repr=False)
class ModelCredentialRef:
    credential_id: UUID
    owner_id: str
    provider: CredentialProvider
    kind: CredentialKind
    secret_ref: str
    health: CredentialHealth
    source: CredentialSource

    def __repr__(self) -> str:
        return (
            "ModelCredentialRef(credential_id="
            f"{self.credential_id!r}, owner_id={self.owner_id!r}, "
            f"provider={self.provider.value!r}, kind={self.kind.value!r}, "
            f"health={self.health.value!r}, source={self.source.value!r})"
        )


@dataclass(frozen=True)
class ModelPrice:
    input_usd_per_token: Decimal
    output_usd_per_token: Decimal
    observed_at: datetime
    request_usd: Decimal | None = None
    image_usd: Decimal | None = None
    web_search_usd: Decimal | None = None
    internal_reasoning_usd: Decimal | None = None
    input_cache_read_usd_per_token: Decimal | None = None
    input_cache_write_usd_per_token: Decimal | None = None
    currency: Literal["USD"] = "USD"
    token_unit: Literal["token"] = "token"
    request_unit: Literal["request"] = "request"
    image_unit: Literal["image"] = "image"
    #: False on an old row rate the key's owner pays: it stays current (2026-12-24).
    lapses: bool = True

    def __post_init__(self) -> None:
        if self.observed_at.tzinfo is None or self.observed_at.utcoffset() is None:
            raise ValueError("model price observation must be timezone-aware")
        for value in self.applicable_charges:
            if not value.is_finite() or value < 0 or value > Decimal("1000000"):
                raise ValueError(
                    "model prices must be finite, nonnegative, and bounded"
                )
            exponent = cast(int, value.as_tuple().exponent)
            if max(0, -exponent) > PRICE_FRACTIONAL_DIGITS:
                raise ValueError(
                    f"model prices may have at most {PRICE_FRACTIONAL_DIGITS} "
                    "fractional digits"
                )

    @property
    def applicable_charges(self) -> tuple[Decimal, ...]:
        return tuple(
            value
            for value in (
                self.input_usd_per_token,
                self.output_usd_per_token,
                self.request_usd,
                self.image_usd,
                self.web_search_usd,
                self.internal_reasoning_usd,
                self.input_cache_read_usd_per_token,
                self.input_cache_write_usd_per_token,
            )
            if value is not None
        )

    @property
    def is_free(self) -> bool:
        return all(value == 0 for value in self.applicable_charges)


@dataclass(frozen=True)
class CatalogModel:
    """One catalog model. provider is the platform id and vendor is the catalog's."""

    #: Price and context length are absent for subscription-CLI catalogs: the
    #: subscription pays, not the token, and inventing a price would fake it.
    provider_model_id: str
    harbor_model_name: str
    display_name: str
    context_length: int | None = None
    #: Selectable context-window token sizes the provider lists for this model.
    context_windows: tuple[int, ...] = ()
    input_modalities: tuple[str, ...] = ()
    output_modalities: tuple[str, ...] = ()
    supported_parameters: tuple[str, ...] = ()
    price: ModelPrice | None = None
    #: Measured reasoning efforts the provider's consumer accepts for this
    #: slug; empty when the flag is rejected or the provider has no such axis.
    efforts: tuple[str, ...] = ()
    #: Provider-selected effort when the caller sends no explicit override.
    default_effort: str | None = None
    availability_reason: CatalogUnavailableReason | None = None
    #: Catalog provider id (`PLATFORM_GATEWAY_PROVIDERS` / `CredentialProvider`);
    #: the picker groups and labels by it, never by parsing `harbor_model_name`.
    provider: str | None = None
    #: CheaperInference catalog `provider` (the vendor). `provider` above stays
    #: the platform id; this field is None for catalogs that have no vendor.
    vendor: str | None = None

    def __post_init__(self) -> None:
        """Validate effort and context-window invariants on construction."""
        if self.default_effort is not None and self.default_effort not in self.efforts:
            raise ValueError(
                "a model's default effort must be one of its supported efforts"
            )
        if any(type(w) is not int or w <= 0 for w in self.context_windows):
            raise ValueError("context_windows must be positive integers")

    @property
    def is_free(self) -> bool:
        return self.price is not None and self.price.is_free

    @property
    def available(self) -> bool:
        return self.availability_reason is None


@dataclass(frozen=True)
class ModelCatalog:
    provider: CredentialProvider
    #: ``None`` for a host-CLI catalog: the subscription authenticates the CLI,
    #: so the listing is not scoped to one vault credential.
    credential_id: UUID | None
    endpoint: str
    freshness: CatalogFreshness
    models: tuple[CatalogModel, ...]
    observed_at: datetime | None
    fresh_until: datetime | None
    stale_until: datetime | None
    provider_total: int = 0
    truncated: bool = False
    reason: CatalogUnavailableReason | None = None
    #: The CLI release a stored per-release list was taken at (`user_cli_models`).
    listed_release: str | None = None

    def __post_init__(self) -> None:
        """Apply provider retirements to fresh listings and saved catalog snapshots."""
        retired = RETIRED_MODELS.get(self.provider)
        if not retired:
            return
        offered = tuple(
            model for model in self.models if model.provider_model_id not in retired
        )
        removed = len(self.models) - len(offered)
        if removed:
            object.__setattr__(self, "models", offered)
            object.__setattr__(
                self, "provider_total", max(0, self.provider_total - removed)
            )


class GatewayKind(StrEnum):
    DIRECT_OPENROUTER = "direct_openrouter"
    LITELLM_BYOK = "litellm_byok"


@dataclass(frozen=True)
class ModelTarget:
    """One harness and the model it runs; an OpenRouter model is held by its bare id."""

    harness: str
    provider_model_id: str

    def __post_init__(self) -> None:
        """Replace an OpenRouter Harbor name with its bare id; refuse a bad target."""
        # Only an OpenRouter key's route names `openrouter/<id>` (the launcher ties
        # a pick's key to its route). Paired with another key, the name becomes the
        # bare id on that key, which a launch already admits: a key never takes
        # another provider's row, so the route and prices still follow the key.
        object.__setattr__(
            self, "provider_model_id", gateway_selection_id(self.provider_model_id)
        )
        if not self.harness.isascii() or not 1 <= len(self.harness) <= 200:
            raise ValueError("harness must be nonempty bounded ASCII")
        if (
            not self.provider_model_id.isascii()
            or not 1 <= len(self.provider_model_id) <= 200
            or self.provider_model_id.startswith("openrouter/")
        ):
            raise ValueError("provider model id must be exact bounded unprefixed ASCII")


@dataclass(frozen=True)
class ModelSelection:
    targets: tuple[ModelTarget, ...]
    attempts: int
    token_bound: int

    def __post_init__(self) -> None:
        deduplicated = tuple(dict.fromkeys(self.targets))
        object.__setattr__(self, "targets", deduplicated)
        if not 1 <= len(deduplicated) <= 32:
            raise ValueError("selection must contain between 1 and 32 unique targets")
        if not 1 <= self.attempts <= 8:
            raise ValueError("selection attempts must be between 1 and 8")
        if len(deduplicated) * self.attempts > 256:
            raise ValueError("selection may produce at most 256 trials")
        if self.token_bound < 0:
            raise ValueError("selection token bound must be nonnegative")


@dataclass(frozen=True)
class ProviderRuntimeRoute:
    api_key_env: str
    base_url_env: str
    base_url: str

    def __post_init__(self) -> None:
        for name in (self.api_key_env, self.base_url_env):
            if not name.isascii() or not name or len(name) > 100 or not name.isupper():
                raise ValueError("runtime route names must be bounded uppercase ASCII")
        if not self.base_url:
            raise ValueError("runtime route base URL must be nonempty")


@dataclass(frozen=True)
class ModelRouteTarget:
    ordinal: int
    harness: str
    provider_model_id: str
    harbor_model_name: str
    price: ModelPrice | None
    efforts: tuple[str, ...] = ()


@dataclass(frozen=True)
class ModelRoute:
    route_id: UUID
    gateway_kind: GatewayKind
    provider: CredentialProvider
    credential_id: UUID
    credential_source: CredentialSource
    endpoint: str
    catalog_observed_at: datetime
    fresh_until: datetime
    targets: tuple[ModelRouteTarget, ...]
    total_estimated_usd: Decimal
    runtime: ProviderRuntimeRoute

    def __post_init__(self) -> None:
        if self.catalog_observed_at.tzinfo is None or self.fresh_until.tzinfo is None:
            raise ValueError("route freshness timestamps must be timezone-aware")
        if (
            not self.total_estimated_usd.is_finite()
            or self.total_estimated_usd < 0
            or self.total_estimated_usd >= Decimal("1000000000000")
        ):
            raise ValueError(
                "route estimate must be finite, nonnegative, and fit Numeric(30,18)"
            )
        if not 1 <= len(self.targets) <= 32:
            raise ValueError("route must contain between 1 and 32 targets")
        if tuple(target.ordinal for target in self.targets) != tuple(
            range(len(self.targets))
        ):
            raise ValueError("route target ordinals must be contiguous and ordered")
        if (
            self.gateway_kind is not GatewayKind.DIRECT_OPENROUTER
            or self.provider is not CredentialProvider.OPENROUTER
            or self.credential_source is not CredentialSource.BYO_API_KEY
            or self.runtime.api_key_env != "OPENROUTER_API_KEY"
            or self.runtime.base_url_env != "OPENROUTER_BASE_URL"
            or self.runtime.base_url != self.endpoint
        ):
            raise ValueError("direct OpenRouter route provenance/runtime is incoherent")
        if any(
            target.harbor_model_name != f"openrouter/{target.provider_model_id}"
            or (
                target.price is not None
                and target.price.observed_at != self.catalog_observed_at
            )
            for target in self.targets
        ):
            raise ValueError("route target provider identity or snapshot is incoherent")


class UsageDisposition(StrEnum):
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    ABANDONED_BEFORE_ENQUEUE = "abandoned_before_enqueue"


@dataclass(frozen=True)
class ObservedModelUsage:
    route_id: UUID
    usage_id: str
    disposition: UsageDisposition
    target_ordinal: int | None
    trial_id: UUID | None
    n_input_tokens: int
    n_cache_tokens: int
    n_output_tokens: int
    harbor_reported_cost_usd: Decimal | None = None
    #: Input tokens written to the provider's cache; None when not every call said.
    n_cache_write_tokens: int | None = None

    def __post_init__(self) -> None:
        if not 1 <= len(self.usage_id) <= 300:
            raise ValueError("usage identity must be nonempty and bounded")
        counts = (self.n_input_tokens, self.n_cache_tokens, self.n_output_tokens)
        written = self.n_cache_write_tokens or 0
        if (
            any(value < 0 for value in counts)
            or written < 0
            or self.n_cache_tokens + written > self.n_input_tokens
        ):
            raise ValueError("usage token counts must be coherent and nonnegative")
        if self.disposition is UsageDisposition.ABANDONED_BEFORE_ENQUEUE:
            # Review (PR 1052): written tokens need no clause here; the check above
            # holds cached + written <= input, so any write makes input nonzero.
            if (
                any(counts)
                or self.target_ordinal is not None
                or self.trial_id is not None
            ):
                raise ValueError("abandoned preparation must carry zero usage")
        elif self.target_ordinal is None or self.trial_id is None:
            raise ValueError("terminal usage must identify its target and trial")
        reported = self.harbor_reported_cost_usd
        if reported is not None and (not reported.is_finite() or reported < 0):
            raise ValueError("reported cost must be finite and nonnegative")


class ReplayDisposition(StrEnum):
    NEW = "new"
    ALREADY_RECONCILED = "already_reconciled"
    CONFLICTING_REPLAY = "conflicting_replay"


@dataclass(frozen=True)
class ReconciliationResult:
    route_id: UUID
    usage_id: str
    snapshot_rated_cost_usd: Decimal | None
    harbor_reported_cost_usd: Decimal | None
    provider_reported_cost_usd: Decimal | None
    cleanup_complete: bool
    replay: ReplayDisposition


@runtime_checkable
class ModelCatalogSource(Protocol):
    """One provider's catalog. ``credential`` is ``None`` for host-CLI sources."""

    async def list_models(
        self,
        credential: ModelCredentialRef | None,
        freshness: FreshnessRequirement,
    ) -> ModelCatalog: ...


@runtime_checkable
class ModelGateway(Protocol):
    async def list_models(
        self,
        #: ``None`` for a provider whose row declares its catalog public (193).
        credential: ModelCredentialRef | None,
        freshness: FreshnessRequirement,
    ) -> ModelCatalog: ...

    async def prepare_run(
        self,
        selection: ModelSelection,
        credential: ModelCredentialRef,
        ceiling: SpendCeiling,
        *,
        spent_usd: float = 0.0,
    ) -> ModelRoute: ...

    async def finish_run(
        self,
        route: ModelRoute,
        usage: ObservedModelUsage,
    ) -> ReconciliationResult: ...
