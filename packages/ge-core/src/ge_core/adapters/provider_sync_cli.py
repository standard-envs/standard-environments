"""CLI for any provider row's LiteLLM sync (460): `GE_PROVIDER_SYNC_ID` picks the
row, defaulting to `cheaperinference`, whose own entrypoint runs in production."""

from __future__ import annotations

import asyncio
import json
import os
from dataclasses import asdict

import httpx

from ge_cli_core.models.model_providers import MODEL_PROVIDERS
from ge_cli_core.models.platform_gateway_providers import PLATFORM_GATEWAY_PROVIDERS
from ge_cloud_run_identity import CloudRunIdentityTokenProvider
from ge_core.adapters.cheaperinference_sync import SYNC_GATEWAY_TIMEOUT_SECONDS
from ge_core.adapters.litellm_proxy import LiteLlmProxyClient
from ge_core.adapters.provider_sync import sync_provider_catalog


def _required(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        raise SystemExit(f"{name} is required")
    return value


def _api_key(provider_id: str) -> str:
    """The provider key, or empty when that catalog is public and needs none."""
    name = PLATFORM_GATEWAY_PROVIDERS[provider_id].api_key_env
    if MODEL_PROVIDERS[provider_id].catalog_public:
        return os.environ.get(name, "")
    return _required(name)


async def _main() -> None:
    """Sync the provider named by GE_PROVIDER_SYNC_ID.
    A public catalog may omit its key; every other provider must set one."""
    provider_id = os.environ.get("GE_PROVIDER_SYNC_ID", "cheaperinference")
    if provider_id not in PLATFORM_GATEWAY_PROVIDERS:
        raise SystemExit(
            f"GE_PROVIDER_SYNC_ID names an unknown provider: {provider_id}"
        )
    api_key = _api_key(provider_id)
    audience = os.environ.get("GE_METER__LITELLM_IDENTITY_TOKEN_AUDIENCE")
    credentials_file = os.environ.get("GE_METER__LITELLM_IDENTITY_CREDENTIALS_FILE")
    async with httpx.AsyncClient(timeout=30.0) as http:
        proxy = LiteLlmProxyClient(
            base_url=_required("GE_METER__LITELLM_BASE_URL"),
            master_key=_required("GE_METER__LITELLM_MASTER_KEY"),
            http=http,
            timeout_seconds=SYNC_GATEWAY_TIMEOUT_SECONDS,
            identity_token_provider=(
                CloudRunIdentityTokenProvider(
                    audience, credentials_file=credentials_file
                )
                if audience
                else None
            ),
        )
        result = await sync_provider_catalog(
            provider_id, proxy=proxy, api_key=api_key, http=http
        )
    print(json.dumps(asdict(result), sort_keys=True))


def main() -> None:
    asyncio.run(_main())


if __name__ == "__main__":
    main()
