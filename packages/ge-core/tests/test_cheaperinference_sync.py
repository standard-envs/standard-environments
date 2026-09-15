from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest

from ge_core.adapters.cheaperinference_catalog import (
    MAX_CATALOG_BYTES,
    cheaperinference_price_is_fresh,
)
from ge_core.adapters.cheaperinference_sync import sync_cheaperinference_catalog
from ge_core.adapters.litellm_proxy import LiteLlmProxyClient


def test_cheaperinference_price_freshness_bounds() -> None:
    now = datetime(2026, 9, 11, 18, tzinfo=UTC)

    assert cheaperinference_price_is_fresh(now - timedelta(hours=23), now=now)
    assert cheaperinference_price_is_fresh(now + timedelta(minutes=5), now=now)
    assert not cheaperinference_price_is_fresh(now - timedelta(hours=24), now=now)
    assert not cheaperinference_price_is_fresh(
        now + timedelta(minutes=5, seconds=1), now=now
    )
    assert not cheaperinference_price_is_fresh(now.replace(tzinfo=None), now=now)


async def test_sync_rejects_a_timezone_less_pricing_timestamp() -> None:
    def respond(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "pricing_version": "v1",
                "pricing_checked_at": "2026-09-11T18:00:00",
                "data": [],
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        proxy = LiteLlmProxyClient(
            base_url="https://gateway.test", master_key="sk-master", http=http
        )
        with pytest.raises(ValueError, match="catalog is invalid"):
            await sync_cheaperinference_catalog(
                proxy=proxy,
                api_key="ci-secret",
                http=http,
            )


async def test_sync_upserts_live_models_and_retires_stale_db_rows() -> None:
    provider_requests: list[httpx.Request] = []
    proxy_requests: list[httpx.Request] = []

    def provider_response(request: httpx.Request) -> httpx.Response:
        provider_requests.append(request)
        return httpx.Response(
            200,
            json={
                "object": "list",
                "pricing_version": "sha256:catalog-v1",
                "pricing_checked_at": "2026-09-10T21:01:09Z",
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
            },
        )

    def proxy_response(request: httpx.Request) -> httpx.Response:
        proxy_requests.append(request)
        if request.url.path == "/model/info":
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "model_name": "cheaperinference/retired-model",
                            "model_info": {
                                "id": "cheaperinference/retired-model",
                                "ge_platform_provider": "cheaperinference",
                            },
                        }
                    ]
                },
            )
        if request.url.path == "/model/update":
            return httpx.Response(
                404,
                json={"error": {"message": ("Authentication Error, model not found")}},
            )
        return httpx.Response(200, json={"ok": True})

    async with (
        httpx.AsyncClient(transport=httpx.MockTransport(provider_response)) as provider,
        httpx.AsyncClient(transport=httpx.MockTransport(proxy_response)) as proxy_http,
    ):
        proxy = LiteLlmProxyClient(
            base_url="https://gateway.test",
            master_key="sk-master",
            http=proxy_http,
        )
        result = await sync_cheaperinference_catalog(
            proxy=proxy,
            api_key="ci-secret",
            http=provider,
        )

    assert result.provider_models == 1
    assert result.upserted == 1
    assert result.retired == 1
    assert provider_requests[0].url == ("https://api.cheaperinference.com/v1/models")
    assert provider_requests[0].headers["authorization"] == "Bearer ci-secret"
    writes = [request for request in proxy_requests if request.method == "POST"]
    assert [request.url.path for request in writes] == [
        "/model/update",
        "/model/new",
        "/model/delete",
    ]
    registration = json.loads(writes[0].read())
    assert registration["model_name"] == "cheaperinference/gpt-4.1-nano"
    assert registration["litellm_params"] == {
        "model": "openai/gpt-4.1-nano",
        "api_base": "https://api.cheaperinference.com/v1",
        "api_key": "os.environ/CI_API_KEY",
    }
    assert registration["model_info"]["input_cost_per_token"] == 0.000000085
    assert registration["model_info"]["output_cost_per_token"] == 0.00000034
    assert registration["model_info"]["display_name"] == "gpt-4.1-nano"
    assert "ci-secret" not in json.dumps(registration)


async def test_sync_rejects_an_unusable_provider_catalog() -> None:
    def respond(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"object": "list", "data": "not-a-list"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        proxy = LiteLlmProxyClient(
            base_url="https://gateway.test", master_key="sk-master", http=http
        )
        try:
            await sync_cheaperinference_catalog(
                proxy=proxy,
                api_key="ci-secret",
                http=http,
            )
        except ValueError as exc:
            assert str(exc) == "CheaperInference catalog is invalid"
        else:
            raise AssertionError("invalid catalog was accepted")


async def test_sync_aborts_a_stream_above_the_catalog_byte_limit() -> None:
    class OversizedCatalogStream(httpx.AsyncByteStream):
        def __init__(self) -> None:
            self.chunks_read = 0

        async def __aiter__(self):
            for chunk in (b"x" * MAX_CATALOG_BYTES, b"x", b"not-read"):
                self.chunks_read += 1
                yield chunk

    stream = OversizedCatalogStream()

    def respond(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=stream)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        proxy = LiteLlmProxyClient(
            base_url="https://gateway.test", master_key="sk-master", http=http
        )
        with pytest.raises(ValueError, match="catalog is too large"):
            await sync_cheaperinference_catalog(
                proxy=proxy,
                api_key="ci-secret",
                http=http,
            )

    assert stream.chunks_read == 2


async def test_sync_rejects_more_models_than_the_roster_can_expose() -> None:
    model = {
        "id": "gpt-4.1-nano",
        "type": "text",
        "endpoint": "/v1/chat/completions",
        "capabilities": {"streaming": True},
        "pricing": {
            "currency": "USD",
            "input_per_million": "0.1",
            "output_per_million": "0.2",
        },
    }

    def respond(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "pricing_version": "v1",
                "pricing_checked_at": "2026-09-10T21:01:09Z",
                "data": [{**model, "id": f"model-{index}"} for index in range(201)],
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        proxy = LiteLlmProxyClient(
            base_url="https://gateway.test", master_key="sk-master", http=http
        )
        with pytest.raises(ValueError, match="exceeds the roster page limit"):
            await sync_cheaperinference_catalog(
                proxy=proxy,
                api_key="ci-secret",
                http=http,
            )


async def test_sync_rejects_an_empty_usable_catalog_before_gateway_writes() -> None:
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200,
            json={
                "pricing_version": "v1",
                "pricing_checked_at": "2026-09-10T21:01:09Z",
                "data": [],
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        proxy = LiteLlmProxyClient(
            base_url="https://gateway.test", master_key="sk-master", http=http
        )
        with pytest.raises(ValueError, match="has no usable models"):
            await sync_cheaperinference_catalog(
                proxy=proxy,
                api_key="ci-secret",
                http=http,
            )

    assert [request.url.host for request in requests] == ["api.cheaperinference.com"]


async def test_sync_rejects_a_json_escaped_reflection_of_the_api_key() -> None:
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200,
            content=(
                b'{"pricing_version":"v1","pricing_checked_at":"2026-09-10T21:01:09Z",'
                b'"data":[{"id":"safe-model","owned_by":"\\u0063i-secret",'
                b'"type":"text","endpoint":"/v1/chat/completions",'
                b'"capabilities":{"streaming":true},"pricing":{"currency":"USD",'
                b'"input_per_million":"0.1","output_per_million":"0.2"}}]}'
            ),
            headers={"content-type": "application/json"},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        proxy = LiteLlmProxyClient(
            base_url="https://gateway.test", master_key="sk-master", http=http
        )
        with pytest.raises(ValueError, match="reflected a credential"):
            await sync_cheaperinference_catalog(
                proxy=proxy,
                api_key="ci-secret",
                http=http,
            )

    assert [request.url.host for request in requests] == ["api.cheaperinference.com"]


async def test_sync_treats_deeply_nested_json_as_an_invalid_catalog() -> None:
    def respond(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"[" * 5000 + b"0" + b"]" * 5000)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        proxy = LiteLlmProxyClient(
            base_url="https://gateway.test", master_key="sk-master", http=http
        )
        with pytest.raises(ValueError, match="catalog is invalid"):
            await sync_cheaperinference_catalog(
                proxy=proxy,
                api_key="ci-secret",
                http=http,
            )


@pytest.mark.asyncio
async def test_the_sync_cli_mints_its_identity_token_from_the_credentials_file(
    monkeypatch,
) -> None:
    """PR 398 review: the documented catalog-sync CLI must honour the same file
    setting as the API, worker and smoke CLI, not fall back to ambient ADC."""
    from ge_core.adapters import cheaperinference_sync_cli as cli

    built: list[tuple[tuple, dict]] = []

    class Provider:
        def __init__(self, *args, **kwargs):
            built.append((args, kwargs))

    async def fake_sync(**kwargs):
        return SimpleNamespace()

    monkeypatch.setattr(cli, "CloudRunIdentityTokenProvider", Provider)
    monkeypatch.setattr(cli, "sync_cheaperinference_catalog", fake_sync)
    monkeypatch.setattr(cli, "asdict", lambda _result: {})
    for name, value in {
        "GE_METER__LITELLM_BASE_URL": "https://management.example",
        "GE_METER__LITELLM_MASTER_KEY": "sk-master-0123456789abcdef",
        "GE_METER__LITELLM_IDENTITY_TOKEN_AUDIENCE": "https://management.example",
        "GE_METER__LITELLM_IDENTITY_CREDENTIALS_FILE": "/adc/impersonated.json",
        "CI_API_KEY": "ci-key-0123456789",
    }.items():
        monkeypatch.setenv(name, value)

    await cli._main()  # noqa: SLF001

    assert built == [
        (
            ("https://management.example",),
            {"credentials_file": "/adc/impersonated.json"},
        )
    ]
