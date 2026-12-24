"""Synchronize any provider row's live catalog into LiteLLM: priced catalogs by
their own path, and a static-priced row registers only what it prices."""

from __future__ import annotations

import json
from datetime import UTC, datetime

import httpx

from ge_cli_core.models.model_providers import MODEL_PROVIDERS, ModelProvider
from ge_cli_core.models.platform_gateway_providers import (
    PLATFORM_GATEWAY_PROVIDERS,
    PlatformGatewayProvider,
)
from ge_core.adapters.cheaperinference_catalog import UNNAMED_ROW, row_model_id
from ge_core.adapters.cheaperinference_sync import (
    SyncResult,
    apply_platform_registrations,
    sync_cheaperinference_catalog,
)
from ge_core.adapters.litellm_proxy import LiteLlmProxyClient
from ge_core.adapters.openrouter_sync import sync_openrouter_catalog
from ge_core.adapters.provider_http_catalogs import (
    openai_shaped_model_ids,
    static_price_observed_at,
)

__all__ = ["SyncResult", "sync_provider_catalog"]


def _static_registration(
    model_id: str, provider: ModelProvider, gateway: PlatformGatewayProvider
) -> dict[str, object] | None:
    """``None`` when the row has no price for *model_id* -- refused here the
    way admission refuses a model with a stale CheaperInference price."""
    price = provider.price_for_model(model_id)
    if price is None:
        return None
    input_price, output_price = price
    verified = provider.static_prices_by_slug[model_id]
    alias = gateway.model_name(model_id)
    prefix = gateway.upstream_model_prefix
    model_info = {
        "id": alias,
        "mode": "chat",
        "ge_platform_provider": gateway.id,
        "display_name": model_id,
        "input_cost_per_token": float(input_price),
        "output_cost_per_token": float(output_price),
        **(
            {"cache_read_input_token_cost": float(cache_read)}
            if (cache_read := provider.cache_read_price_for_model(model_id)) is not None
            else {}
        ),
        # The proxy loader applies the 24-hour freshness rule to this (420), so
        # it is the catalog's bounded observation, not the verified day.
        "pricing_checked_at": static_price_observed_at(
            verified, datetime.now(UTC)
        ).isoformat(),
        "pricing_version": f"static:{verified.verified_on.isoformat()}",
    }
    litellm_params: dict[str, object] = {
        "model": f"{prefix}/{model_id}",
        "api_base": gateway.api_base,
        "api_key": f"os.environ/{gateway.api_key_env}",
    }
    points = gateway.cache_control_points(model_id)
    if points is not None:
        litellm_params["cache_control_injection_points"] = points
    return {
        "model_name": alias,
        "litellm_params": litellm_params,
        "model_info": model_info,
    }


async def _fetch_openai_shaped_catalog(
    *, gateway: PlatformGatewayProvider, api_key: str, http: httpx.AsyncClient
) -> tuple[list[str], tuple[str, ...]]:
    """The listed ids, and `UNNAMED_ROW` for each row that gives none."""
    # No byte cap without a measured problem (owner rule, PR 1357): `gateway` is a
    # registry row, so this reads a vendor host no user can point elsewhere.
    response = await http.get(
        f"{gateway.api_base}{gateway.catalog_path}",
        headers={"Authorization": f"Bearer {api_key}"},
    )
    response.raise_for_status()
    try:
        payload: object = json.loads(response.content)
    except (ValueError, UnicodeDecodeError, RecursionError):
        raise ValueError(f"{gateway.id} catalog is invalid") from None
    try:
        model_ids = openai_shaped_model_ids(payload)
    except Exception:
        raise ValueError(f"{gateway.id} catalog is invalid") from None
    assert isinstance(payload, dict)
    unnamed = [UNNAMED_ROW for row in payload["data"] if row_model_id(row) is None]
    return model_ids, tuple(unnamed)


async def _sync_static_priced_catalog(
    provider_id: str,
    *,
    proxy: LiteLlmProxyClient,
    api_key: str,
    http: httpx.AsyncClient | None,
) -> SyncResult:
    """Upsert one provider's static-priced rows and retire ids that left.
    An empty or unpriced listing fails closed and leaves the roster."""
    provider = MODEL_PROVIDERS[provider_id]
    gateway = PLATFORM_GATEWAY_PROVIDERS[provider_id]
    owned = http is None
    client = http or httpx.AsyncClient(timeout=10.0)
    try:
        try:
            model_ids, unnamed = await _fetch_openai_shaped_catalog(
                gateway=gateway, api_key=api_key, http=client
            )
        except httpx.HTTPError:
            raise ValueError(f"{provider.label} catalog is unavailable") from None
        registrations = [
            registration
            for model_id in model_ids
            if provider.admits_model(model_id)
            and (registration := _static_registration(model_id, provider, gateway))
            is not None
        ]
        if not registrations:
            # Fail closed like the CheaperInference sync: a transient empty or
            # unpriced listing must not retire the working roster.
            raise ValueError(f"{provider.label} catalog lists no priced model")
        return await apply_platform_registrations(
            proxy, gateway, registrations, dropped=unnamed
        )
    finally:
        if owned:
            await client.aclose()


async def sync_provider_catalog(
    provider_id: str,
    *,
    proxy: LiteLlmProxyClient,
    api_key: str,
    http: httpx.AsyncClient | None = None,
) -> SyncResult:
    """Upsert *provider_id*'s catalog: CheaperInference and OpenRouter by their
    own priced paths, every other row from its static prices."""
    if provider_id == "cheaperinference":
        return await sync_cheaperinference_catalog(
            proxy=proxy, api_key=api_key, http=http
        )
    if provider_id == "openrouter":
        return await sync_openrouter_catalog(proxy=proxy, http=http)
    return await _sync_static_priced_catalog(
        provider_id, proxy=proxy, api_key=api_key, http=http
    )
