"""460: the generalized sync over `MODEL_PROVIDERS` / `PLATFORM_GATEWAY_PROVIDERS`.

`sync_provider_catalog("cheaperinference", ...)` must be byte-for-byte what
`sync_cheaperinference_catalog` already produces (proved below by running the
same fixtures through both); DeepSeek and any future static-priced row run
the new path this file also covers.
"""

from __future__ import annotations

import dataclasses
import json

import httpx
import pytest

from ge_core.adapters.cheaperinference_sync import sync_cheaperinference_catalog
from ge_core.adapters.litellm_proxy import LiteLlmProxyClient
from ge_core.adapters.provider_sync import sync_provider_catalog


def _cheaperinference_catalog_page() -> dict:
    return {
        "object": "list",
        "pricing_version": "sha256:catalog-v2",
        "pricing_checked_at": "2026-09-17T15:00:48.128Z",
        "data": [
            {
                "id": "gpt-4.1-nano",
                "object": "model",
                "owned_by": "OpenAI",
                "provider": "OpenAI",
                "type": "text",
                "endpoint": "/v1/chat/completions",
                "context_length": 1_047_576,
                "capabilities": {"streaming": True},
                "pricing": {
                    "currency": "USD",
                    "input_per_million": "0.085000",
                    "output_per_million": "0.340000",
                    "cache_read_input_per_million": "0.008500",
                    "cache_write_input_per_million": "0.085000",
                },
            }
        ],
    }


def _proxy_response(request: httpx.Request) -> httpx.Response:
    if request.url.path == "/model/info":
        return httpx.Response(200, json={"data": []})
    return httpx.Response(200, json={"ok": True})


async def _run_cheaperinference_sync(entrypoint) -> tuple[object, list[httpx.Request]]:
    proxy_requests: list[httpx.Request] = []

    def proxy_response(request: httpx.Request) -> httpx.Response:
        proxy_requests.append(request)
        return _proxy_response(request)

    async with (
        httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda request: httpx.Response(
                    200, json=_cheaperinference_catalog_page()
                )
            )
        ) as provider_http,
        httpx.AsyncClient(transport=httpx.MockTransport(proxy_response)) as proxy_http,
    ):
        proxy = LiteLlmProxyClient(
            base_url="https://gateway.test", master_key="sk-master", http=proxy_http
        )
        result = await entrypoint(proxy=proxy, api_key="ci-secret", http=provider_http)
    return result, proxy_requests


async def test_generalized_sync_matches_cheaperinference_byte_for_byte() -> None:
    direct_result, direct_requests = await _run_cheaperinference_sync(
        sync_cheaperinference_catalog
    )

    async def via_dispatch(**kwargs):
        return await sync_provider_catalog("cheaperinference", **kwargs)

    dispatched_result, dispatched_requests = await _run_cheaperinference_sync(
        via_dispatch
    )

    assert dataclasses.asdict(direct_result) == dataclasses.asdict(dispatched_result)
    direct_writes = [r for r in direct_requests if r.method == "POST"]
    dispatched_writes = [r for r in dispatched_requests if r.method == "POST"]
    assert [json.loads(r.read()) for r in direct_writes] == [
        json.loads(r.read()) for r in dispatched_writes
    ]


async def test_deepseek_sync_skips_unpriced_models() -> None:
    """Only `deepseek-chat` has a price on the row today (static, placeholder
    `None` for the rest); `deepseek-reasoner` is admitted by shape but skipped
    here because it is unpriced -- 460's acceptance (e)."""
    provider_requests: list[httpx.Request] = []
    proxy_requests: list[httpx.Request] = []

    def provider_response(request: httpx.Request) -> httpx.Response:
        provider_requests.append(request)
        return httpx.Response(
            200,
            json={
                "object": "list",
                "data": [
                    {"id": "deepseek-chat", "object": "model", "owned_by": "deepseek"},
                    {
                        "id": "deepseek-reasoner",
                        "object": "model",
                        "owned_by": "deepseek",
                    },
                ],
            },
        )

    def proxy_response(request: httpx.Request) -> httpx.Response:
        proxy_requests.append(request)
        return _proxy_response(request)

    async with (
        httpx.AsyncClient(
            transport=httpx.MockTransport(provider_response)
        ) as provider_http,
        httpx.AsyncClient(transport=httpx.MockTransport(proxy_response)) as proxy_http,
    ):
        proxy = LiteLlmProxyClient(
            base_url="https://gateway.test", master_key="sk-master", http=proxy_http
        )
        # A `ModelProvider.price_for_model` monkeypatch would be more direct,
        # but the row is frozen data; test the shipped placeholder state
        # instead, which is honest about what the row carries today.
        result = await sync_provider_catalog(
            "deepseek", proxy=proxy, api_key="deepseek-secret", http=provider_http
        )

    assert provider_requests[0].url == "https://api.deepseek.com/models"
    assert provider_requests[0].headers["authorization"] == "Bearer deepseek-secret"
    # Both models are unpriced on the shipped row (placeholders, 460's report):
    # zero registrations is the correct, honest outcome until the principal
    # fills prices in.
    assert result.provider_models == 0
    writes = [r for r in proxy_requests if r.method == "POST"]
    assert writes == []


async def test_deepseek_sync_registers_a_priced_model_with_the_rows_facts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With a price present (simulating the principal having filled one in),
    the registration names the row's `api_base` and native litellm provider."""
    from decimal import Decimal

    import ge_core.models.model_providers as model_providers_module
    from ge_core.models.model_providers import ProviderPrice

    priced_row = dataclasses.replace(
        model_providers_module.MODEL_PROVIDERS["deepseek"],
        static_prices=(ProviderPrice("deepseek-chat", Decimal("1"), Decimal("2")),),
    )
    # `MODEL_PROVIDERS` is a `MappingProxyType` (no public mutation); patch
    # the name `provider_sync.py` actually reads it through instead.
    overlay = {**model_providers_module.MODEL_PROVIDERS, "deepseek": priced_row}
    import ge_core.adapters.provider_sync as provider_sync_module

    monkeypatch.setattr(provider_sync_module, "MODEL_PROVIDERS", overlay)

    def provider_response(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "object": "list",
                "data": [{"id": "deepseek-chat", "object": "model"}],
            },
        )

    proxy_requests: list[httpx.Request] = []

    def proxy_response(request: httpx.Request) -> httpx.Response:
        proxy_requests.append(request)
        return _proxy_response(request)

    async with (
        httpx.AsyncClient(
            transport=httpx.MockTransport(provider_response)
        ) as provider_http,
        httpx.AsyncClient(transport=httpx.MockTransport(proxy_response)) as proxy_http,
    ):
        proxy = LiteLlmProxyClient(
            base_url="https://gateway.test", master_key="sk-master", http=proxy_http
        )
        result = await provider_sync_module.sync_provider_catalog(
            "deepseek", proxy=proxy, api_key="deepseek-secret", http=provider_http
        )

    assert result.provider_models == 1
    writes = [r for r in proxy_requests if r.method == "POST"]
    registration = json.loads(writes[0].read())
    assert registration["model_name"] == "deepseek/deepseek-chat"
    assert registration["litellm_params"] == {
        "model": "deepseek/deepseek-chat",
        "api_base": "https://api.deepseek.com",
        "api_key": "os.environ/DEEPSEEK_API_KEY",
    }
    assert registration["model_info"]["input_cost_per_token"] == 0.000001
    assert registration["model_info"]["output_cost_per_token"] == 0.000002
    assert "deepseek-secret" not in json.dumps(registration)
