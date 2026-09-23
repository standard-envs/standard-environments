"""Bounded normalization shared by platform sync and credential catalogs."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Annotated, cast

from pydantic import BaseModel, ConfigDict, Field

from ge_core.models.model_shapes import is_cheaperinference_model_id
from ge_core.ports.model_gateway import (
    PRICE_FRACTIONAL_DIGITS,
    CatalogModel,
    ModelPrice,
)

MAX_CATALOG_BYTES = 2 * 1024 * 1024
MAX_MODELS = 8192
MAX_USABLE_MODELS = 200
PRICE_MAX_AGE = timedelta(hours=24)
PRICE_MAX_FUTURE_SKEW = timedelta(minutes=5)


class _Tolerant(BaseModel):
    model_config = ConfigDict(extra="ignore", strict=True)


class _Capabilities(_Tolerant):
    streaming: bool = False


class _Pricing(_Tolerant):
    currency: str
    input_per_million: str
    output_per_million: str
    cache_read_input_per_million: str | None = None
    cache_write_input_per_million: str | None = None


class _Model(_Tolerant):
    id: Annotated[str, Field(min_length=1, max_length=183)]
    type: str
    endpoint: str
    context_length: Annotated[int | None, Field(ge=1, le=100_000_000)] = None
    capabilities: _Capabilities
    pricing: _Pricing


class _Catalog(_Tolerant):
    pricing_version: Annotated[str, Field(min_length=1, max_length=200)]
    pricing_checked_at: Annotated[str, Field(min_length=1, max_length=100)]
    data: Annotated[list[_Model], Field(max_length=MAX_MODELS)]


@dataclass(frozen=True, slots=True)
class CheaperInferenceCatalog:
    pricing_version: str
    pricing_checked_at: str
    models: tuple[CatalogModel, ...]


def cheaperinference_price_is_fresh(
    observed_at: datetime, *, now: datetime | None = None
) -> bool:
    """Use one freshness contract for catalog display and paid admission."""
    if observed_at.tzinfo is None:
        return False
    age = (now or datetime.now(UTC)) - observed_at.astimezone(UTC)
    return -PRICE_MAX_FUTURE_SKEW <= age < PRICE_MAX_AGE


def contains_secret(value: object, secret: str) -> bool:
    if isinstance(value, str):
        return secret in value
    if isinstance(value, dict):
        return any(
            contains_secret(key, secret) or contains_secret(item, secret)
            for key, item in value.items()
        )
    if isinstance(value, list):
        return any(contains_secret(item, secret) for item in value)
    return False


def _per_token(value: str | None) -> Decimal | None:
    if value is None:
        return None
    try:
        parsed = Decimal(value) / Decimal(1_000_000)
    except InvalidOperation:
        raise ValueError("CheaperInference catalog price is invalid") from None
    if not parsed.is_finite() or parsed < 0:
        raise ValueError("CheaperInference catalog price is invalid")
    # The provider pads to 24 fractional digits (2026-09-23); bound the quotient
    # to the column scale rather than refuse the whole catalog (481).
    if -cast(int, parsed.as_tuple().exponent) > PRICE_FRACTIONAL_DIGITS:
        try:
            parsed = parsed.quantize(Decimal(1).scaleb(-PRICE_FRACTIONAL_DIGITS))
        except InvalidOperation:  # too many integer digits for the context
            raise ValueError("CheaperInference catalog price is invalid") from None
    return parsed


def normalize_cheaperinference_catalog(
    payload: object, *, secret: str
) -> CheaperInferenceCatalog:
    if contains_secret(payload, secret):
        raise ValueError("CheaperInference catalog reflected a credential")
    try:
        document = _Catalog.model_validate(payload)
        observed_at = datetime.fromisoformat(
            document.pricing_checked_at.replace("Z", "+00:00")
        )
        if observed_at.tzinfo is None:
            raise ValueError("CheaperInference pricing timestamp needs a timezone")
    except (ValueError, TypeError):
        raise ValueError("CheaperInference catalog is invalid") from None
    seen: set[str] = set()
    models: list[CatalogModel] = []
    for item in document.data:
        if item.id in seen:
            raise ValueError("CheaperInference catalog contains duplicate models")
        seen.add(item.id)
        if (
            item.type != "text"
            or item.endpoint != "/v1/chat/completions"
            or not item.capabilities.streaming
            or item.pricing.currency != "USD"
            or not is_cheaperinference_model_id(item.id)
        ):
            continue
        models.append(
            CatalogModel(
                provider_model_id=item.id,
                harbor_model_name=f"cheaperinference/{item.id}",
                provider="cheaperinference",
                display_name=item.id,
                context_length=item.context_length,
                input_modalities=("text",),
                output_modalities=("text",),
                price=ModelPrice(
                    input_usd_per_token=_per_token(item.pricing.input_per_million)
                    or Decimal(0),
                    output_usd_per_token=_per_token(item.pricing.output_per_million)
                    or Decimal(0),
                    input_cache_read_usd_per_token=_per_token(
                        item.pricing.cache_read_input_per_million
                    ),
                    input_cache_write_usd_per_token=_per_token(
                        item.pricing.cache_write_input_per_million
                    ),
                    observed_at=observed_at,
                ),
            )
        )
    if not models:
        raise ValueError("CheaperInference catalog has no usable models")
    if len(models) > MAX_USABLE_MODELS:
        raise ValueError("CheaperInference catalog exceeds the roster page limit")
    return CheaperInferenceCatalog(
        pricing_version=document.pricing_version,
        pricing_checked_at=document.pricing_checked_at,
        models=tuple(models),
    )
