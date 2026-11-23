"""CLI for synchronizing CheaperInference models into LiteLLM."""

from __future__ import annotations

import asyncio
import json
import os
from dataclasses import asdict

import httpx

from ge_cloud_run_identity import CloudRunIdentityTokenProvider
from ge_core.adapters.cheaperinference_sync import (
    SYNC_GATEWAY_TIMEOUT_SECONDS,
    sync_cheaperinference_catalog,
)
from ge_core.adapters.litellm_proxy import LiteLlmProxyClient


def _required(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        raise SystemExit(f"{name} is required")
    return value


async def _main() -> None:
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
        result = await sync_cheaperinference_catalog(
            proxy=proxy,
            api_key=_required("CI_API_KEY"),
            http=http,
        )
    print(json.dumps(asdict(result), sort_keys=True))


def main() -> None:
    asyncio.run(_main())


if __name__ == "__main__":
    main()
