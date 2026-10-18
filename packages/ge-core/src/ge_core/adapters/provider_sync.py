"""Synchronize any provider row's live catalog into LiteLLM (460): CheaperInference
keeps its own priced path; a static-priced row registers only what it prices."""

from __future__ import annotations

import json
from datetime import UTC, datetime

import httpx

from ge_core.adapters.cheaperinference_sync import (
    SyncResult,
    sync_cheaperinference_catalog,
)
from ge_core.adapters.litellm_proxy import LiteLlmProxyClient
from ge_core.adapters.provider_http_catalogs import (
    openai_shaped_model_ids,
    static_price_observed_at,
)
from ge_core.models.model_providers import MODEL_PROVIDERS, ModelProvider
from ge_core.models.platform_gateway_providers import (
    PLATFORM_GATEWAY_PROVIDERS,
    PlatformGatewayProvider,
)

__all__ = ["SyncResult", "sync_provider_catalog"]

MAX_CATALOG_BYTES = 2 * 1024 * 1024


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
    prefix = provider.litellm_provider or "openai"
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
) -> list[str]:
    body = bytearray()
    async with http.stream(
        "GET",
        f"{gateway.api_base}{gateway.catalog_path}",
        headers={"Authorization": f"Bearer {api_key}"},
    ) as response:
        response.raise_for_status()
        async for chunk in response.aiter_bytes():
            body.extend(chunk)
            if len(body) > MAX_CATALOG_BYTES:
                raise ValueError(f"{gateway.id} catalog is too large")
    try:
        payload: object = json.loads(body)
    except (ValueError, UnicodeDecodeError, RecursionError):
        raise ValueError(f"{gateway.id} catalog is invalid") from None
    try:
        return openai_shaped_model_ids(payload)
    except Exception:
        raise ValueError(f"{gateway.id} catalog is invalid") from None


async def _sync_static_priced_catalog(
    provider_id: str,
    *,
    proxy: LiteLlmProxyClient,
    api_key: str,
    http: httpx.AsyncClient | None,
) -> SyncResult:
    provider = MODEL_PROVIDERS[provider_id]
    gateway = PLATFORM_GATEWAY_PROVIDERS[provider_id]
    owned = http is None
    client = http or httpx.AsyncClient(timeout=10.0)
    try:
        try:
            model_ids = await _fetch_openai_shaped_catalog(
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
        live = {str(item["model_name"]) for item in registrations}
        retained = await proxy.platform_model_ids(gateway)
        rotated = 0
        for registration in registrations:
            outcome = await proxy.upsert_platform_model(
                registration,
                existing_ids=retained.get(str(registration["model_name"]), ()),
            )
            rotated += outcome == "rotated"
        stale = sorted(set(retained) - live)
        for alias in stale:
            for row_id in retained[alias]:
                await proxy.delete_model(row_id)
        return SyncResult(
            provider_models=len(registrations),
            upserted=len(registrations),
            retired=len(stale),
            rotated=rotated,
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
    """Upsert *provider_id*'s current catalog: CheaperInference by its own priced
    path, every other row from ``MODEL_PROVIDERS[provider_id].static_prices``."""
    if provider_id == "cheaperinference":
        return await sync_cheaperinference_catalog(
            proxy=proxy, api_key=api_key, http=http
        )
    return await _sync_static_priced_catalog(
        provider_id, proxy=proxy, api_key=api_key, http=http
    )
