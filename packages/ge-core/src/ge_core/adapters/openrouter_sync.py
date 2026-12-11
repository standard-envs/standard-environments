"""Register one exact LiteLLM row per OpenRouter catalog model."""

from __future__ import annotations

import hashlib

import httpx

from ge_cli_core.models.platform_gateway_providers import PLATFORM_GATEWAY_PROVIDERS
from ge_core.adapters.cheaperinference_sync import (
    SyncResult,
    apply_platform_registrations,
)
from ge_core.adapters.direct_openrouter_gateway import openrouter_catalog_read
from ge_core.adapters.litellm_proxy import LiteLlmProxyClient
from ge_core.ports.model_gateway import CatalogModel, ModelPrice

_PROVIDER = PLATFORM_GATEWAY_PROVIDERS["openrouter"]


def _pricing_version(price: ModelPrice) -> str:
    """A version that changes only when this model's quoted prices change."""
    parts = (
        price.input_usd_per_token,
        price.output_usd_per_token,
        price.input_cache_read_usd_per_token,
        price.input_cache_write_usd_per_token,
        price.request_usd,
    )
    text = "|".join("" if part is None else format(part, "f") for part in parts)
    return hashlib.sha256(text.encode()).hexdigest()


def _retained_aliases(dropped: tuple[str, ...]) -> set[str]:
    """Gateway names of dropped ids that still match the reviewed shape."""
    kept: set[str] = set()
    for model_id in dropped:
        try:
            kept.add(_PROVIDER.model_name(model_id))
        except ValueError:
            # Invalid review: "<no id>" fails model_name, so it names no prior
            # exact row. A model that still arrives with an id stays in the
            # live set and is upserted. Only an id absent from both the live
            # set and these named drops is retired.
            continue
    return kept


def _registration(model: CatalogModel) -> dict[str, object]:
    """One exact OpenRouter row, marked only where the shared rule says."""
    assert model.price is not None
    alias = _PROVIDER.model_name(model.provider_model_id)
    price = model.price
    model_info: dict[str, object] = {
        "id": alias,
        "mode": "chat",
        "ge_platform_provider": _PROVIDER.id,
        "display_name": model.provider_model_id,
        "context_window": model.context_length,
        "pricing_version": _pricing_version(price),
        "pricing_checked_at": price.observed_at.isoformat(),
        "input_cost_per_token": float(price.input_usd_per_token),
        "output_cost_per_token": float(price.output_usd_per_token),
        # Invalid review: LiteLLM 1.100.4 keeps these cache rates. ModelInfo
        # includes them, and Router._deployment_model_cost_payload copies that
        # model_info into the cost map. A deployment built from this row still
        # carries both cache rates; litellm_params is not required for them.
        "cache_read_input_token_cost": (
            float(price.input_cache_read_usd_per_token)
            if price.input_cache_read_usd_per_token is not None
            else None
        ),
        "cache_creation_input_token_cost": (
            float(price.input_cache_write_usd_per_token)
            if price.input_cache_write_usd_per_token is not None
            else None
        ),
        "input_cost_per_request": (
            float(price.request_usd) if price.request_usd is not None else None
        ),
    }
    litellm_params: dict[str, object] = {
        "model": alias,
        "api_key": f"os.environ/{_PROVIDER.api_key_env}",
        "allowed_openai_params": ["reasoning_effort"],
    }
    points = _PROVIDER.cache_control_points(
        model.provider_model_id,
        cache_write_price=price.input_cache_write_usd_per_token,
    )
    if points is not None:
        litellm_params["cache_control_injection_points"] = points
    return {
        "model_name": alias,
        "litellm_params": litellm_params,
        "model_info": {
            key: value for key, value in model_info.items() if value is not None
        },
    }


async def sync_openrouter_catalog(
    *,
    proxy: LiteLlmProxyClient,
    http: httpx.AsyncClient | None = None,
) -> SyncResult:
    """Register one exact row per priced model and retire rows that left.
    A dropped id is kept, so a short parse does not delete that row."""
    owned = http is None
    client = http or httpx.AsyncClient(timeout=10.0)
    try:
        try:
            response = await client.get(f"{_PROVIDER.api_base}{_PROVIDER.catalog_path}")
            response.raise_for_status()
        except httpx.HTTPError:
            raise ValueError("OpenRouter catalog is unavailable") from None
        try:
            models, dropped = openrouter_catalog_read(response.content)
        except RecursionError:
            raise ValueError("OpenRouter catalog is invalid") from None
        if not models:
            raise ValueError("OpenRouter catalog lists no priced model")
        registrations = [_registration(model) for model in models]
        return await apply_platform_registrations(
            proxy,
            _PROVIDER,
            registrations,
            retain=_retained_aliases(dropped),
        )
    finally:
        if owned:
            await client.aclose()
