"""Synchronize CheaperInference's live text catalog into LiteLLM's database."""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass

import httpx

from ge_cli_core.models.platform_gateway_providers import (
    PLATFORM_GATEWAY_PROVIDERS,
    PlatformGatewayProvider,
    is_platform_gateway_model,
)
from ge_core.adapters.cheaperinference_catalog import (
    UNNAMED_ROW,
    CheaperInferenceCatalog,
    normalize_cheaperinference_catalog,
)
from ge_core.adapters.litellm_proxy import LiteLlmProxyClient

logger = logging.getLogger(__name__)

_PROVIDER = PLATFORM_GATEWAY_PROVIDERS["cheaperinference"]

# A sync call may land on a gateway instance that is still starting, about 60 s; the
# 10 s default failed one pass on 2026-11-23.
SYNC_GATEWAY_TIMEOUT_SECONDS = 120.0


@dataclass(frozen=True, slots=True)
class SyncResult:
    provider_models: int
    upserted: int
    retired: int
    #: Rows re-created under a new id because /model/update kept an old value.
    rotated: int = 0


def _registration(model, catalog: CheaperInferenceCatalog) -> dict[str, object]:
    """One CheaperInference row, marked from the model id and its vendor."""
    alias = _PROVIDER.model_name(model.provider_model_id)
    assert model.price is not None
    model_info: dict[str, object] = {
        "id": alias,
        "mode": "chat",
        "ge_platform_provider": _PROVIDER.id,
        "ge_cost_reconciliation": "cheaperinference_usage_api",
        "display_name": model.provider_model_id,
        "context_window": model.context_length,
        "pricing_version": catalog.pricing_version,
        "pricing_checked_at": catalog.pricing_checked_at,
        "input_cost_per_token": float(model.price.input_usd_per_token),
        "output_cost_per_token": float(model.price.output_usd_per_token),
        "cache_read_input_token_cost": (
            float(model.price.input_cache_read_usd_per_token)
            if model.price.input_cache_read_usd_per_token is not None
            else None
        ),
        "cache_creation_input_token_cost": (
            float(model.price.input_cache_write_usd_per_token)
            if model.price.input_cache_write_usd_per_token is not None
            else None
        ),
        "input_cost_per_request": (
            float(model.price.request_usd)
            if model.price.request_usd is not None
            else None
        ),
    }
    litellm_params: dict[str, object] = {
        "model": f"{_PROVIDER.upstream_model_prefix}/{model.provider_model_id}",
        "api_base": _PROVIDER.api_base,
        "api_key": f"os.environ/{_PROVIDER.api_key_env}",
    }
    points = _PROVIDER.cache_control_points(
        model.provider_model_id, vendor=model.vendor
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


async def apply_platform_registrations(
    proxy: LiteLlmProxyClient,
    provider: PlatformGatewayProvider,
    registrations: list[dict[str, object]],
    *,
    dropped: tuple[str, ...],
) -> SyncResult:
    """Upsert these rows and retire this provider's rows that left the catalog.
    Callers refuse an empty catalog first and pass the ids of rows left unread."""
    live = {str(item["model_name"]) for item in registrations}
    retained = await proxy.platform_model_ids(provider)
    rotated = 0
    for registration in registrations:
        outcome = await proxy.upsert_platform_model(
            registration,
            existing_ids=retained.get(str(registration["model_name"]), ()),
        )
        rotated += outcome == "rotated"
    held = {
        alias
        for model_id in dropped
        if is_platform_gateway_model(alias := f"{provider.id}/{model_id}")
    }
    stale = sorted(set(retained) - live - held)
    if stale and UNNAMED_ROW in dropped:
        # That row may stand for any of them, so this pass retires none.
        logger.warning(
            "%s listed a row with no id, so these gateway rows stay: %s",
            provider.id,
            ", ".join(stale[:10]),
        )
        stale = []
    for alias in stale:
        for row_id in retained[alias]:
            await proxy.delete_model(row_id)
    return SyncResult(
        provider_models=len(registrations),
        upserted=len(registrations),
        retired=len(stale),
        rotated=rotated,
    )


async def sync_cheaperinference_catalog(
    *,
    proxy: LiteLlmProxyClient,
    api_key: str,
    http: httpx.AsyncClient | None = None,
) -> SyncResult:
    """Upsert the current catalog and remove only this provider's stale rows.
    A row it could not read, with an id or without, deletes no model."""
    owned = http is None
    client = http or httpx.AsyncClient(timeout=10.0)
    try:
        # No byte cap without a measured problem (owner rule, PR 1357): this reads a
        # registered vendor host, 2.72 MiB when measured, inside a 300-second job.
        response = await client.get(
            f"{_PROVIDER.api_base}{_PROVIDER.catalog_path}",
            headers={"Authorization": f"Bearer {api_key}"},
        )
        response.raise_for_status()
        try:
            payload: object = json.loads(response.content)
        except (ValueError, UnicodeDecodeError, RecursionError):
            raise ValueError("CheaperInference catalog is invalid") from None
        try:
            catalog = normalize_cheaperinference_catalog(payload, secret=api_key)
        except RecursionError:
            raise ValueError("CheaperInference catalog is invalid") from None
        # A saved key can list an id the gateway has no name for, such as capitals.
        registrations = [
            _registration(model, catalog)
            for model in catalog.models
            if is_platform_gateway_model(model.harbor_model_name)
        ]
        if not registrations:
            raise ValueError("CheaperInference catalog has no usable models")
        return await apply_platform_registrations(
            proxy, _PROVIDER, registrations, dropped=catalog.dropped
        )
    except httpx.HTTPError:
        raise ValueError("CheaperInference catalog is unavailable") from None
    finally:
        if owned:
            await client.aclose()
