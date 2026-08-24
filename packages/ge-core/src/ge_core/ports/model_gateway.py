"""Provider-neutral model catalog and route contracts (ADR-0003)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Literal, Protocol, cast, runtime_checkable
from uuid import UUID

from ge_core.models.credential import (
    CredentialHealth,
    CredentialKind,
    CredentialProvider,
)
from ge_core.models.market import CredentialSource


class FreshnessRequirement(StrEnum):
    DISPLAY_ALLOW_STALE = "display_allow_stale"
    ADMISSION_FRESH = "admission_fresh"


class CatalogFreshness(StrEnum):
    FRESH = "fresh"
    STALE = "stale"
    UNAVAILABLE = "unavailable"


class CatalogUnavailableReason(StrEnum):
    CREDENTIAL_UNUSABLE = "credential_unusable"
    HARBOR_UNAVAILABLE = "harbor_unavailable"
    PROVIDER_TIMEOUT = "provider_timeout"
    PROVIDER_RATE_LIMITED = "provider_rate_limited"
    PROVIDER_UNAVAILABLE = "provider_unavailable"
    INVALID_RESPONSE = "invalid_response"
    RESPONSE_TOO_LARGE = "response_too_large"
    CACHE_EXPIRED = "cache_expired"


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

    def __post_init__(self) -> None:
        if self.observed_at.tzinfo is None or self.observed_at.utcoffset() is None:
            raise ValueError("model price observation must be timezone-aware")
        for value in self.applicable_charges:
            if not value.is_finite() or value < 0 or value > Decimal("1000000"):
                raise ValueError(
                    "model prices must be finite, nonnegative, and bounded"
                )
            exponent = cast(int, value.as_tuple().exponent)
            if max(0, -exponent) > 18:
                raise ValueError("model prices may have at most 18 fractional digits")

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
    provider_model_id: str
    harbor_model_name: str
    display_name: str
    context_length: int
    input_modalities: tuple[str, ...]
    output_modalities: tuple[str, ...]
    supported_parameters: tuple[str, ...]
    price: ModelPrice
    availability_reason: CatalogUnavailableReason | None = None

    @property
    def is_free(self) -> bool:
        return self.price.is_free

    @property
    def available(self) -> bool:
        return self.availability_reason is None


@dataclass(frozen=True)
class ModelCatalog:
    provider: CredentialProvider
    credential_id: UUID
    endpoint: str
    freshness: CatalogFreshness
    models: tuple[CatalogModel, ...]
    observed_at: datetime | None
    fresh_until: datetime | None
    stale_until: datetime | None
    provider_total: int = 0
    truncated: bool = False
    reason: CatalogUnavailableReason | None = None


@runtime_checkable
class ModelGateway(Protocol):
    async def list_models(
        self,
        credential: ModelCredentialRef,
        freshness: FreshnessRequirement,
    ) -> ModelCatalog: ...
