"""Synchronize CheaperInference's live text catalog into LiteLLM's database."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Annotated

import httpx
from pydantic import BaseModel, ConfigDict, Field

from ge_core.adapters.litellm_proxy import LiteLlmProxyClient
from ge_core.models.platform_gateway_providers import PLATFORM_GATEWAY_PROVIDERS

_PROVIDER = PLATFORM_GATEWAY_PROVIDERS["cheaperinference"]
_MAX_CATALOG_BYTES = 2 * 1024 * 1024
_MAX_MODELS = 8192
_MAX_REGISTERED_MODELS = 200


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
    owned_by: Annotated[str, Field(max_length=200)] = ""
    type: str
    endpoint: str
    context_length: Annotated[int | None, Field(ge=1, le=100_000_000)] = None
    capabilities: _Capabilities
    pricing: _Pricing


class _Catalog(_Tolerant):
    pricing_version: Annotated[str, Field(min_length=1, max_length=200)]
    pricing_checked_at: Annotated[str, Field(min_length=1, max_length=100)]
    data: Annotated[list[_Model], Field(max_length=_MAX_MODELS)]


@dataclass(frozen=True, slots=True)
class SyncResult:
    provider_models: int
    upserted: int
    retired: int


def _per_token(value: str | None) -> float | None:
    if value is None:
        return None
    parsed = Decimal(value) / Decimal(1_000_000)
    if not parsed.is_finite() or parsed < 0:
        raise ValueError("CheaperInference catalog price is invalid")
    return float(parsed)


def _contains_secret(value: object, secret: str) -> bool:
    if isinstance(value, str):
        return secret in value
    if isinstance(value, dict):
        return any(
            _contains_secret(key, secret) or _contains_secret(item, secret)
            for key, item in value.items()
        )
    if isinstance(value, list):
        return any(_contains_secret(item, secret) for item in value)
    return False


def _registration(model: _Model, catalog: _Catalog) -> dict[str, object]:
    alias = _PROVIDER.model_name(model.id)
    model_info: dict[str, object] = {
        "id": alias,
        "mode": "chat",
        "ge_platform_provider": _PROVIDER.id,
        "ge_cost_reconciliation": "cheaperinference_usage_api",
        "display_name": model.id,
        "context_window": model.context_length,
        "pricing_version": catalog.pricing_version,
        "pricing_checked_at": catalog.pricing_checked_at,
        "input_cost_per_token": _per_token(model.pricing.input_per_million),
        "output_cost_per_token": _per_token(model.pricing.output_per_million),
        "cache_read_input_token_cost": _per_token(
            model.pricing.cache_read_input_per_million
        ),
        "cache_creation_input_token_cost": _per_token(
            model.pricing.cache_write_input_per_million
        ),
    }
    return {
        "model_name": alias,
        "litellm_params": {
            "model": f"{_PROVIDER.upstream_model_prefix}/{model.id}",
            "api_base": _PROVIDER.api_base,
            "api_key": f"os.environ/{_PROVIDER.api_key_env}",
        },
        "model_info": {
            key: value for key, value in model_info.items() if value is not None
        },
    }


async def sync_cheaperinference_catalog(
    *,
    proxy: LiteLlmProxyClient,
    api_key: str,
    http: httpx.AsyncClient | None = None,
) -> SyncResult:
    """Upsert the current catalog and remove only this provider's stale rows."""
    owned = http is None
    client = http or httpx.AsyncClient(timeout=10.0)
    try:
        response = await client.get(
            f"{_PROVIDER.api_base}{_PROVIDER.catalog_path}",
            headers={"Authorization": f"Bearer {api_key}"},
        )
        response.raise_for_status()
        if len(response.content) > _MAX_CATALOG_BYTES:
            raise ValueError("CheaperInference catalog is too large")
        try:
            payload: object = response.json()
        except ValueError:
            raise ValueError("CheaperInference catalog is invalid") from None
        if _contains_secret(payload, api_key):
            raise ValueError("CheaperInference catalog reflected a credential")
        try:
            catalog = _Catalog.model_validate(payload)
        except ValueError:
            raise ValueError("CheaperInference catalog is invalid") from None
        registrations = [
            _registration(model, catalog)
            for model in catalog.data
            if model.type == "text"
            and model.endpoint == "/v1/chat/completions"
            and model.capabilities.streaming
            and model.pricing.currency == "USD"
        ]
        if not registrations:
            raise ValueError("CheaperInference catalog has no usable models")
        if len(registrations) > _MAX_REGISTERED_MODELS:
            raise ValueError("CheaperInference catalog exceeds the roster page limit")
        live = {str(item["model_name"]) for item in registrations}
        retained = await proxy.platform_model_names(_PROVIDER)
        for registration in registrations:
            await proxy.upsert_platform_model(registration)
        stale = sorted(retained - live)
        for alias in stale:
            await proxy.delete_model(alias)
        return SyncResult(
            provider_models=len(registrations),
            upserted=len(registrations),
            retired=len(stale),
        )
    except httpx.HTTPError:
        raise ValueError("CheaperInference catalog is unavailable") from None
    finally:
        if owned:
            await client.aclose()
