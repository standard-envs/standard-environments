"""Normalization shared by platform sync and credential catalogs."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field

from ge_cli_core.models.model_shapes import is_cheaperinference_model_id
from ge_core.ports.model_gateway import CatalogModel, ModelPrice, bound_price

logger = logging.getLogger(__name__)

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
    """One CheaperInference catalog model, including its vendor."""

    id: Annotated[str, Field(min_length=1, max_length=183)]
    # Catalog vendor (`Anthropic`, `Alibaba`); not the platform provider id.
    provider: str | None = None
    type: str
    endpoint: str
    context_length: Annotated[int | None, Field(ge=1, le=100_000_000)] = None
    capabilities: _Capabilities
    pricing: _Pricing | None = None


class _Catalog(_Tolerant):
    """The envelope only: each row is validated alone, so one bad row costs itself."""

    pricing_version: Annotated[str, Field(min_length=1, max_length=200)]
    pricing_checked_at: Annotated[str, Field(min_length=1, max_length=100)]
    # No row ceiling without a measured problem (owner rule, PR 1357): 640 rows and
    # 332 usable when measured.
    data: list[dict[str, object]]


@dataclass(frozen=True, slots=True)
class CheaperInferenceCatalog:
    pricing_version: str
    pricing_checked_at: str
    models: tuple[CatalogModel, ...]
    #: Ids of the text rows left out because their schema or price failed.
    dropped: tuple[str, ...] = ()


def cheaperinference_price_is_fresh(
    observed_at: datetime, *, now: datetime | None = None
) -> bool:
    """Use one freshness contract for catalog display and paid admission."""
    if observed_at.tzinfo is None:
        return False
    age = (now or datetime.now(UTC)) - observed_at.astimezone(UTC)
    return -PRICE_MAX_FUTURE_SKEW <= age < PRICE_MAX_AGE


def current_price(price: ModelPrice | None) -> ModelPrice | None:
    """*price* while under `PRICE_MAX_AGE` old or if it never lapses, else None."""
    if price is None:
        return None
    if price.lapses and not cheaperinference_price_is_fresh(price.observed_at):
        return None
    return price


def contains_secret(value: object, secret: str) -> bool:
    """Whether a nested catalog value contains the credential."""
    pending = [value]
    while pending:
        item = pending.pop()
        if isinstance(item, str) and secret in item:
            return True
        if isinstance(item, dict):
            pending.extend(item.keys())
            pending.extend(item.values())
        elif isinstance(item, list | tuple):
            pending.extend(item)
    return False


def _per_token(value: str | None) -> Decimal | None:
    if value is None:
        return None
    try:
        quoted = Decimal(value)
    except InvalidOperation:
        raise ValueError("CheaperInference catalog price is invalid") from None
    if not quoted.is_finite() or quoted < 0:
        raise ValueError("CheaperInference catalog price is invalid")
    # Shift the exponent by hand: division and scaleb both round to the 28-digit
    # context, which would drop a quote's tail before bound_price rounds up (481).
    sign, digits, exponent = quoted.as_tuple()
    try:
        return bound_price(Decimal((sign, digits, int(exponent) - 6)))
    except InvalidOperation:
        raise ValueError("CheaperInference catalog price is invalid") from None


def _catalog_model(
    row: dict[str, object], observed_at: datetime, *, allow_unpriced: bool
) -> CatalogModel | None:
    """One row as a catalog model, or None for one that is not streamed USD chat;
    raises `ValueError` when its schema or price is unusable."""
    item = _Model.model_validate(row)
    if (
        item.type != "text"
        or item.endpoint != "/v1/chat/completions"
        or not item.capabilities.streaming
        or (item.pricing is not None and item.pricing.currency != "USD")
    ):
        return None
    if item.pricing is None and not allow_unpriced:
        raise ValueError("CheaperInference catalog price is missing")
    return CatalogModel(
        provider_model_id=item.id,
        harbor_model_name=f"cheaperinference/{item.id}",
        provider="cheaperinference",
        display_name=item.id,
        context_length=item.context_length,
        input_modalities=("text",),
        output_modalities=("text",),
        # No per-request rate is published, so request_usd stays unset.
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
        )
        if item.pricing
        else None,
        vendor=item.provider,
    )


def normalize_cheaperinference_catalog(
    payload: object, *, secret: str, allow_unpriced: bool = False
) -> CheaperInferenceCatalog:
    """Turn a catalog body into models and keep each row's vendor. A text row whose
    schema or price fails is dropped alone, as OpenRouter's is."""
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
    dropped: list[str] = []
    models: list[CatalogModel] = []
    for row in document.data:
        if row.get("type", "text") != "text":
            continue
        model_id = row.get("id")
        if not isinstance(model_id, str):
            dropped.append("<no id>")
            continue
        if not is_cheaperinference_model_id(model_id):
            continue
        if model_id in seen:
            raise ValueError("CheaperInference catalog contains duplicate models")
        seen.add(model_id)
        try:
            model = _catalog_model(row, observed_at, allow_unpriced=allow_unpriced)
        except ValueError:
            dropped.append(model_id)
            continue
        if model is not None:
            models.append(model)
    if not models:
        raise ValueError("CheaperInference catalog has no usable models")
    if dropped:
        logger.warning(
            "CheaperInference catalog dropped %d of %d text rows it could not read "
            "or price: %s",
            len(dropped),
            len(seen) + dropped.count("<no id>"),
            ", ".join(sorted(dropped)[:10]),
        )
    return CheaperInferenceCatalog(
        pricing_version=document.pricing_version,
        pricing_checked_at=document.pricing_checked_at,
        models=tuple(models),
        dropped=tuple(dropped),
    )
