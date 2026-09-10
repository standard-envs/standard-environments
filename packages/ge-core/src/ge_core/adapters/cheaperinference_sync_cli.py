"""CLI for synchronizing CheaperInference models into LiteLLM."""

from __future__ import annotations

import asyncio
import json
import os
from dataclasses import asdict

import httpx

from ge_core.adapters.cheaperinference_sync import sync_cheaperinference_catalog
from ge_core.adapters.litellm_proxy import LiteLlmProxyClient


def _required(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        raise SystemExit(f"{name} is required")
    return value


async def _main() -> None:
    async with httpx.AsyncClient(timeout=30.0) as http:
        proxy = LiteLlmProxyClient(
            base_url=_required("GE_METER__LITELLM_BASE_URL"),
            master_key=_required("GE_METER__LITELLM_MASTER_KEY"),
            http=http,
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
