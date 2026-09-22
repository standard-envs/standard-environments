"""CLI for synchronizing any provider row's models into LiteLLM (460).

CheaperInference's own entrypoint (`cheaperinference_sync_cli.py`, wired into
`infra/litellm/sync_cheaperinference.py`) is untouched and still the one that
runs in production; this is the generalized form the ticket asks for --
``GE_PROVIDER_SYNC_ID`` selects the row, defaulting to ``cheaperinference``
so an unconfigured invocation behaves exactly as before.
"""

from __future__ import annotations

import asyncio
import json
import os
from dataclasses import asdict

import httpx

from ge_cloud_run_identity import CloudRunIdentityTokenProvider
from ge_core.adapters.litellm_proxy import LiteLlmProxyClient
from ge_core.adapters.provider_sync import sync_provider_catalog
from ge_core.models.platform_gateway_providers import PLATFORM_GATEWAY_PROVIDERS


def _required(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        raise SystemExit(f"{name} is required")
    return value


async def _main() -> None:
    provider_id = os.environ.get("GE_PROVIDER_SYNC_ID", "cheaperinference")
    if provider_id not in PLATFORM_GATEWAY_PROVIDERS:
        raise SystemExit(
            f"GE_PROVIDER_SYNC_ID names an unknown provider: {provider_id}"
        )
    api_key = _required(f"{PLATFORM_GATEWAY_PROVIDERS[provider_id].api_key_env}")
    audience = os.environ.get("GE_METER__LITELLM_IDENTITY_TOKEN_AUDIENCE")
    credentials_file = os.environ.get("GE_METER__LITELLM_IDENTITY_CREDENTIALS_FILE")
    async with httpx.AsyncClient(timeout=30.0) as http:
        proxy = LiteLlmProxyClient(
            base_url=_required("GE_METER__LITELLM_BASE_URL"),
            master_key=_required("GE_METER__LITELLM_MASTER_KEY"),
            http=http,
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
