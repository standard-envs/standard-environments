from __future__ import annotations

import asyncio
import json
import logging
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

import httpx
import pytest
import yaml
from pydantic import SecretStr

from ge_core.adapters.litellm_proxy import (
    ByokModelRegistration,
    LiteLlmProxyClient,
    LiteLlmProxyContractError,
    LiteLlmProxyError,
    ModelRegistration,
    VirtualKeyRequest,
)
from ge_core.models.platform_gateway_providers import PLATFORM_GATEWAY_PROVIDERS
from ge_core.ports.model_gateway import CatalogUnavailableReason

JOB_ID = UUID("11111111-1111-1111-1111-111111111111")
TRIAL_ID = UUID("22222222-2222-2222-2222-222222222222")
ROOT = Path(__file__).parents[3]


def _request(**overrides: object) -> VirtualKeyRequest:
    values: dict[str, object] = {
        "job_id": JOB_ID,
        "trial_id": TRIAL_ID,
        "user_id": "contributor-7",
        "model": "openrouter/inclusionai/ling-3.0-flash-fin:free",
    }
    values.update(overrides)
    return VirtualKeyRequest.model_validate(values)


@pytest.mark.parametrize(
    "base_url",
    (
        "http://localhost:4000",
        "http://127.0.0.1:4000",
        "http://127.42.3.9:4000",
        "http://[::1]:4000",
    ),
)
def test_proxy_permits_http_only_for_explicit_loopback_hosts(base_url: str) -> None:
    client = LiteLlmProxyClient(base_url=base_url, master_key="sk-master")

    assert client.runtime_env("sk-run-secret")["OPENAI_BASE_URL"] == f"{base_url}/v1"


@pytest.mark.parametrize(
    "base_url",
    (
        "http://gateway.example",
        "http://0.0.0.0:4000",
        "http://192.168.1.7:4000",
        "http://[2001:db8::7]:4000",
        "ftp://localhost:4000",
    ),
)
async def test_proxy_rejects_unsafe_base_url_before_any_request(base_url: str) -> None:
    calls = 0
    management_key = "sk-master-secret"

    def respond(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        with pytest.raises(LiteLlmProxyContractError, match="HTTPS") as caught:
            LiteLlmProxyClient(
                base_url=base_url,
                master_key=management_key,
                http=http,
            )

    assert calls == 0
    assert management_key not in str(caught.value)


def test_proxy_url_rejection_does_not_expose_embedded_credentials() -> None:
    embedded = "embedded-url-secret"

    with pytest.raises(LiteLlmProxyContractError) as caught:
        LiteLlmProxyClient(
            base_url=f"http://user:{embedded}@gateway.example",
            master_key="sk-master-secret",
        )

    assert embedded not in str(caught.value)
    assert "sk-master-secret" not in str(caught.value)


@pytest.mark.parametrize(
    "base_url",
    (
        "https://gateway.example/proxy?tenant=secret-tenant",
        "https://gateway.example/proxy#secret-fragment",
    ),
)
async def test_proxy_rejects_query_and_fragment_before_any_request(
    base_url: str,
) -> None:
    calls = 0

    def respond(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        with pytest.raises(LiteLlmProxyContractError) as caught:
            LiteLlmProxyClient(
                base_url=base_url,
                master_key="sk-master-secret",
                http=http,
            )

    assert calls == 0
    assert "secret-tenant" not in str(caught.value)
    assert "secret-fragment" not in str(caught.value)
    assert "sk-master-secret" not in str(caught.value)


async def test_proxy_readiness_uses_the_pinned_public_endpoint() -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        assert request.url == "https://gateway.test:4000/health/readiness"
        return httpx.Response(200, json={"status": "healthy"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        client = LiteLlmProxyClient(
            base_url="https://gateway.test:4000/", master_key="sk-master", http=http
        )
        assert await client.is_ready()


async def test_proxy_preserves_master_key_and_adds_cloud_run_identity() -> None:
    calls = 0

    async def identity() -> str:
        nonlocal calls
        calls += 1
        return "short-lived-identity-token"

    def respond(request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == "Bearer sk-master"
        assert request.headers["x-serverless-authorization"] == (
            "Bearer short-lived-identity-token"
        )
        return httpx.Response(200, json={"status": "healthy"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        client = LiteLlmProxyClient(
            base_url="https://gateway.test",
            master_key="sk-master",
            identity_token_provider=identity,
            http=http,
        )
        assert await client.is_ready()

    assert calls == 1


async def test_proxy_sanitizes_identity_token_failure() -> None:
    async def identity() -> str:
        raise RuntimeError("credential file /secret/path was unreadable")

    client = LiteLlmProxyClient(
        base_url="https://gateway.test",
        master_key="sk-master",
        identity_token_provider=identity,
    )

    assert not await client.is_ready()


async def test_identity_token_failure_keeps_the_real_cause() -> None:
    """418 finding 2: the six-word message used to erase the real exception."""
    from google.auth.exceptions import RefreshError

    async def identity() -> str:
        raise RefreshError("invalid_grant: reauth related error")

    client = LiteLlmProxyClient(
        base_url="https://gateway.test",
        master_key="sk-master",
        identity_token_provider=identity,
    )

    with pytest.raises(LiteLlmProxyError) as excinfo:
        await client._request("GET", "/health/readiness")

    message = str(excinfo.value)
    assert "RefreshError" in message
    assert "invalid_grant" in message
    # The raw exception is not chained: a traceback must not print the
    # unscrubbed provider message (Codex P1, PR 414).
    assert excinfo.value.__cause__ is None
    assert excinfo.value.__suppress_context__


async def test_proxy_does_not_relabel_programming_failures_as_unreachable() -> None:
    def respond(_request: httpx.Request) -> httpx.Response:
        raise ValueError("programming failure")

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        client = LiteLlmProxyClient(
            base_url="https://gateway.test", master_key="sk-master", http=http
        )

        with pytest.raises(ValueError, match="programming failure"):
            await client.is_ready()


async def test_mint_creates_a_run_scoped_key() -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/key/generate"
        assert request.headers["authorization"] == "Bearer sk-master"
        assert json.loads(request.read()) == {
            "key_alias": (
                "ge-job-11111111-1111-1111-1111-111111111111-"
                "trial-22222222-2222-2222-2222-222222222222"
            ),
            "duration": "16d",
            "models": ["openrouter/inclusionai/ling-3.0-flash-fin:free"],
            "metadata": {
                "job_id": "11111111-1111-1111-1111-111111111111",
                "trial_id": "22222222-2222-2222-2222-222222222222",
                "user_id": "contributor-7",
            },
            "key_type": "llm_api",
        }
        return httpx.Response(
            200,
            json={
                "key": "sk-run-secret",
                "token_id": "hashed-token-id",
                "key_alias": (
                    "ge-job-11111111-1111-1111-1111-111111111111-"
                    "trial-22222222-2222-2222-2222-222222222222"
                ),
                "spend": 0,
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        client = LiteLlmProxyClient(
            base_url="https://gateway.test:4000", master_key="sk-master", http=http
        )
        grant = await client.mint_virtual_key(_request())

    assert grant.secret.get_secret_value() == "sk-run-secret"
    assert grant.token_id == "hashed-token-id"
    assert "sk-run-secret" not in repr(grant)


async def test_a_job_key_is_minted_with_no_max_budget() -> None:
    """A job key request has no budget field, and its mint sends no `max_budget`."""
    assert "max_budget_usd" not in VirtualKeyRequest.model_fields
    bodies: list[dict[str, object]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.read()))
        return httpx.Response(
            200, json={"key": "sk-run-secret", "token_id": "hashed-token-id"}
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        client = LiteLlmProxyClient(
            base_url="https://gateway.test:4000", master_key="sk-master", http=http
        )
        grant = await client.mint_virtual_key(_request())

    assert "max_budget" not in bodies[0]
    assert grant.max_budget_usd is None


async def test_mint_refuses_a_response_without_a_recoverable_key() -> None:
    calls: list[tuple[str, object]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        calls.append((request.url.path, json.loads(request.read())))
        if request.url.path == "/key/generate":
            return httpx.Response(200, json={"token_id": "hash-only"})
        return httpx.Response(200, json={"deleted_keys": ["hash-only"]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        client = LiteLlmProxyClient(
            base_url="https://gateway.test:4000", master_key="sk-master", http=http
        )
        with pytest.raises(
            LiteLlmProxyContractError, match="recoverable key"
        ) as caught:
            await client.mint_virtual_key(_request())

    assert calls[-1] == ("/key/delete", {"keys": ["hash-only"]})
    assert "hash-only" not in str(caught.value)


async def test_mint_revokes_plaintext_key_when_token_identifier_is_missing() -> None:
    calls: list[tuple[str, object]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        calls.append((request.url.path, json.loads(request.read())))
        if request.url.path == "/key/generate":
            return httpx.Response(200, json={"key": "sk-orphaned-run-key"})
        return httpx.Response(200, json={"deleted_keys": ["hashed-key"]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        client = LiteLlmProxyClient(
            base_url="https://gateway.test:4000", master_key="sk-master", http=http
        )
        with pytest.raises(
            LiteLlmProxyContractError, match="token identifier"
        ) as caught:
            await client.mint_virtual_key(_request())

    assert calls[-1] == ("/key/delete", {"keys": ["sk-orphaned-run-key"]})
    assert "sk-orphaned-run-key" not in str(caught.value)


async def test_mint_malformed_json_without_an_identifier_is_sanitized() -> None:
    calls: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(200, text="not-json sk-orphaned-run-key")

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        client = LiteLlmProxyClient(
            base_url="https://gateway.test:4000", master_key="sk-master", http=http
        )
        with pytest.raises(LiteLlmProxyContractError, match="invalid JSON") as caught:
            await client.mint_virtual_key(_request())

    assert calls == ["/key/generate"]
    assert "sk-orphaned-run-key" not in str(caught.value)


async def test_mint_without_any_cleanup_identifier_is_a_sanitized_error() -> None:
    calls: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(200, json={})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        client = LiteLlmProxyClient(
            base_url="https://gateway.test:4000", master_key="sk-master", http=http
        )
        with pytest.raises(LiteLlmProxyContractError, match="recoverable key"):
            await client.mint_virtual_key(_request())

    assert calls == ["/key/generate"]


async def test_mint_cleanup_failure_preserves_the_sanitized_contract_error(
    caplog, monkeypatch
) -> None:
    calls: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if request.url.path == "/key/generate":
            return httpx.Response(200, json={"key": "sk-orphaned-run-key"})
        return httpx.Response(500, text="cleanup leaked sk-orphaned-run-key")

    monkeypatch.setattr("ge_core.adapters.litellm_proxy.logger.disabled", False)
    with caplog.at_level(logging.ERROR, logger="ge_core.adapters.litellm_proxy"):
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
            client = LiteLlmProxyClient(
                base_url="https://gateway.test:4000",
                master_key="sk-master",
                http=http,
            )
            with pytest.raises(
                LiteLlmProxyContractError, match="token identifier"
            ) as caught:
                await client.mint_virtual_key(_request())

    assert calls == ["/key/generate", "/key/delete"]
    assert "sk-orphaned-run-key" not in str(caught.value)
    assert "cleanup leaked" not in str(caught.value)
    assert f"ge-job-{JOB_ID}" in caplog.text
    assert "sk-orphaned-run-key" not in caplog.text
    assert "cleanup leaked" not in caplog.text


async def test_revoke_is_idempotent_when_litellm_reports_an_absent_key() -> None:
    calls = 0

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        assert request.url.path == "/key/delete"
        assert request.read().decode() == '{"keys":["sk-run-secret"]}'
        if calls == 1:
            return httpx.Response(200, json={"deleted_keys": ["hashed-key"]})
        return httpx.Response(
            404,
            json={
                "error": {
                    "message": "{'error': 'No keys found'}",
                    "type": "internal_server_error",
                    "param": "None",
                    "code": "404",
                }
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        client = LiteLlmProxyClient(
            base_url="https://gateway.test:4000", master_key="sk-master", http=http
        )
        await client.revoke_virtual_key("sk-run-secret")
        await client.revoke_virtual_key("sk-run-secret")

    assert calls == 2


async def test_revoke_refuses_a_missing_management_endpoint() -> None:
    def respond(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"detail": "Not Found"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        client = LiteLlmProxyClient(
            base_url="https://gateway.test:4000", master_key="sk-master", http=http
        )
        with pytest.raises(LiteLlmProxyError, match="/key/delete returned HTTP 404"):
            await client.revoke_virtual_key("sk-run-secret")


async def test_job_scoped_mint_pins_identity_model_and_user() -> None:
    captured: tuple[str, object] | None = None

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal captured
        captured = (request.url.path, json.loads(request.read()))
        return httpx.Response(
            200, json={"key": "sk-run-secret", "token_id": "hashed-token-id"}
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        client = LiteLlmProxyClient(
            base_url="https://gateway.test:4000", master_key="sk-master", http=http
        )
        await client.mint_virtual_key(_request(trial_id=None))

    assert captured == (
        "/key/generate",
        {
            "duration": "16d",
            "key_alias": "ge-job-11111111-1111-1111-1111-111111111111",
            "key_type": "llm_api",
            "metadata": {
                "job_id": "11111111-1111-1111-1111-111111111111",
                "user_id": "contributor-7",
            },
            "models": ["openrouter/inclusionai/ling-3.0-flash-fin:free"],
        },
    )


def test_runtime_env_exposes_only_the_admitted_openai_protocol() -> None:
    client = LiteLlmProxyClient(
        base_url="https://gateway.example/proxy/", master_key="sk-master"
    )

    assert client.runtime_env("sk-run-secret") == {
        "OPENAI_API_KEY": "sk-run-secret",
        "OPENAI_BASE_URL": "https://gateway.example/proxy/v1",
    }


async def test_proxy_errors_redact_management_and_run_keys() -> None:
    def respond(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="upstream exploded")

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        client = LiteLlmProxyClient(
            base_url="https://gateway.test:4000", master_key="sk-master", http=http
        )
        with pytest.raises(LiteLlmProxyError) as caught:
            await client.revoke_virtual_key("sk-run-secret")

    message = str(caught.value)
    assert "sk-master" not in message
    assert "sk-run-secret" not in message


async def test_proxy_error_retains_sanitized_http_status() -> None:
    def respond(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, text="secret upstream body")

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        client = LiteLlmProxyClient(
            base_url="https://gateway.test:4000", master_key="sk-master", http=http
        )
        with pytest.raises(LiteLlmProxyError) as caught:
            await client.mint_virtual_key(_request())

    assert caught.value.status_code == 429
    assert "secret upstream body" not in str(caught.value)


def test_local_proxy_config_routes_openrouter_without_retaining_secrets() -> None:
    """OpenRouter routes stay in config, and session forwarding is explicit."""
    config = yaml.safe_load((ROOT / "infra/litellm/config.yaml").read_text())
    # SE key catch-alls hold no key; test_ge_callbacks.py pins them to the registry.
    platform = [
        m for m in config["model_list"] if not m["model_name"].startswith("ge-sk-")
    ]

    assert platform == [
        {
            "model_name": "openrouter/anthropic/*",
            "litellm_params": {
                "model": "openrouter/anthropic/*",
                "api_key": "os.environ/OPENROUTER_API_KEY",
                "allowed_openai_params": ["reasoning_effort"],
                "cache_control_injection_points": PLATFORM_GATEWAY_PROVIDERS[
                    "openrouter"
                ].cache_control_points("anthropic/*"),
            },
        },
        {
            "model_name": "openrouter/*",
            "litellm_params": {
                "model": "openrouter/*",
                "api_key": "os.environ/OPENROUTER_API_KEY",
                "allowed_openai_params": ["reasoning_effort"],
            },
        },
    ]
    assert config["general_settings"]["forward_client_headers_to_llm_api"] is True
    assert config["general_settings"] == {
        "master_key": "os.environ/LITELLM_MASTER_KEY",
        "database_url": "os.environ/LITELLM_DATABASE_URL",
        "store_model_in_db": True,
        "forward_client_headers_to_llm_api": True,
    }
    assert config["litellm_settings"]["callbacks"] == [
        "strip_provider_headers.handler",
        "ge_callbacks.proxy_handler_instance",
        "ge_call_records.proxy_handler_instance",
    ]
    assert config["litellm_settings"]["global_disable_no_log_param"] is True


def test_local_gateway_task_can_import_the_serving_provider_callback() -> None:
    """The local task puts the callback directory on PYTHONPATH."""
    import sys
    import tomllib

    from litellm.proxy.types_utils.utils import get_instance_fn

    task = tomllib.loads((ROOT / "mise.toml").read_text())["tasks"]["litellm"]["run"]
    assert "PYTHONPATH" in task and "infra/litellm/callbacks" in task
    callbacks = str(ROOT / "infra" / "litellm" / "callbacks")
    sys.path.insert(0, callbacks)
    try:
        handlers = [
            get_instance_fn(
                f"{module}.proxy_handler_instance",
                config_file_path=str(ROOT / "infra" / "litellm" / "config.yaml"),
            )
            for module in ("ge_callbacks", "ge_call_records")
        ]
    finally:
        sys.path.remove(callbacks)
    assert [type(h).__name__ for h in handlers] == [
        "ServingProviderStamp",
        "CallRecords",
    ]


def test_provider_header_filter_drops_the_hop_token_and_request_id() -> None:
    """The forward flag must not send the Cloud Run token or x-request-id upstream."""
    from litellm.proxy.types_utils.utils import get_instance_fn

    handler = get_instance_fn(
        "strip_provider_headers.handler",
        config_file_path=str(ROOT / "infra/litellm/config.yaml"),
    )
    headers = {
        "x-session-id": "ge-kept",
        "X-Serverless-Authorization": "Bearer hop-token",
        "x-request-id": "req-1",
    }

    data = asyncio.run(
        handler.async_pre_call_hook(None, None, {"headers": headers}, "acompletion")
    )

    assert data["headers"] == {"x-session-id": "ge-kept"}
    assert "hop-token" not in str(data["headers"])


def test_provider_header_filter_keeps_claude_code_ids_for_the_record_only() -> None:
    """The facade forwards them so call records can group a session; no provider got
    them before, and the record reads LiteLLM's own copy of the request headers."""
    from litellm.proxy.types_utils.utils import get_instance_fn

    handler = get_instance_fn(
        "strip_provider_headers.handler",
        config_file_path=str(ROOT / "infra/litellm/config.yaml"),
    )
    headers = {
        "x-session-id": "ge-kept",
        "x-claude-code-session-id": "8d1c2a0e-session",
        "X-Claude-Code-Agent-Id": "agent-7",
        "x-claude-code-parent-agent-id": "agent-1",
    }

    data = asyncio.run(
        handler.async_pre_call_hook(None, None, {"headers": headers}, "acompletion")
    )

    assert data["headers"] == {"x-session-id": "ge-kept"}


async def test_proxy_lists_only_one_platform_providers_db_models() -> None:
    requests = 0

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal requests
        requests += 1
        assert request.url.path == "/model/info"
        return httpx.Response(
            200,
            json={
                "data": [
                    {
                        "model_name": "cheaperinference/gpt-4.1-nano",
                        "model_info": {
                            "ge_platform_provider": "cheaperinference",
                            "display_name": "GPT 4.1 Nano",
                            "context_window": 1047576,
                            "input_cost_per_token": 0.000000085,
                            "output_cost_per_token": 0.00000034,
                            "pricing_checked_at": datetime.now(UTC).isoformat(),
                        },
                    },
                    {
                        "model_name": "openrouter/openai/gpt-4.1",
                        "model_info": {"ge_platform_provider": "openrouter"},
                    },
                ]
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        client = LiteLlmProxyClient(
            base_url="https://gateway.test", master_key="sk-master", http=http
        )
        models = await client.platform_models(
            PLATFORM_GATEWAY_PROVIDERS["cheaperinference"]
        )
        cached = await client.platform_models(
            PLATFORM_GATEWAY_PROVIDERS["cheaperinference"]
        )

    assert cached == models
    assert requests == 1
    assert len(models) == 1
    assert models[0].provider_model_id == "cheaperinference/gpt-4.1-nano"
    assert models[0].harbor_model_name == "openai/cheaperinference/gpt-4.1-nano"
    assert models[0].provider == "cheaperinference"
    assert models[0].display_name == "GPT 4.1 Nano"
    assert models[0].price is not None
    assert str(models[0].price.input_usd_per_token) == "8.5E-8"
    assert models[0].available is True


async def test_proxy_marks_expired_platform_registrations_unavailable() -> None:
    def respond(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "data": [
                    {
                        "model_name": "cheaperinference/retired-model",
                        "model_info": {
                            "ge_platform_provider": "cheaperinference",
                            "pricing_checked_at": "2026-09-01T00:00:00Z",
                        },
                    }
                ]
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        client = LiteLlmProxyClient(
            base_url="https://gateway.test", master_key="sk-master", http=http
        )
        models = await client.platform_models(
            PLATFORM_GATEWAY_PROVIDERS["cheaperinference"]
        )

    assert len(models) == 1
    assert models[0].available is False
    assert models[0].availability_reason == "cache_expired"


async def test_proxy_caches_platform_catalog_failures_briefly() -> None:
    requests = 0

    def respond(_request: httpx.Request) -> httpx.Response:
        nonlocal requests
        requests += 1
        return httpx.Response(503, json={"error": "not-secret"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        client = LiteLlmProxyClient(
            base_url="https://gateway.test", master_key="sk-master", http=http
        )
        for _ in range(2):
            with pytest.raises(LiteLlmProxyError):
                await client.platform_models(
                    PLATFORM_GATEWAY_PROVIDERS["cheaperinference"]
                )

    assert requests == 1


async def test_proxy_preserves_cached_platform_contract_error_type() -> None:
    requests = 0

    def respond(_request: httpx.Request) -> httpx.Response:
        nonlocal requests
        requests += 1
        return httpx.Response(200, json={"missing": "data"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        client = LiteLlmProxyClient(
            base_url="https://gateway.test", master_key="sk-master", http=http
        )
        for _ in range(2):
            with pytest.raises(LiteLlmProxyContractError):
                await client.platform_models(
                    PLATFORM_GATEWAY_PROVIDERS["cheaperinference"]
                )

    assert requests == 1


async def test_proxy_marks_fresh_registration_with_invalid_price_unavailable() -> None:
    def respond(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "data": [
                    {
                        "model_name": "cheaperinference/invalid-price",
                        "model_info": {
                            "ge_platform_provider": "cheaperinference",
                            "input_cost_per_token": "1000000.01",
                            "output_cost_per_token": "0.1",
                            "pricing_checked_at": datetime.now(UTC).isoformat(),
                        },
                    }
                ]
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        client = LiteLlmProxyClient(
            base_url="https://gateway.test", master_key="sk-master", http=http
        )
        models = await client.platform_models(
            PLATFORM_GATEWAY_PROVIDERS["cheaperinference"]
        )

    assert models[0].available is False
    assert models[0].availability_reason == "invalid_response"


def test_runtime_uses_the_container_facing_address_when_configured() -> None:
    """The control plane dials loopback; agent containers dial the Docker alias."""
    proxy = LiteLlmProxyClient(
        base_url="http://127.0.0.1:4000",
        master_key="sk-master",
        runtime_base_url="http://host.docker.internal:4000/",
    )

    assert proxy.base_url == "http://127.0.0.1:4000"
    assert proxy.runtime("sk-job").base_url == "http://host.docker.internal:4000"
    assert proxy.runtime("sk-job").as_env()["OPENAI_BASE_URL"] == (
        "http://host.docker.internal:4000/v1"
    )


@pytest.mark.parametrize(
    "bad", ["host.docker.internal:4000", "http://gw/v1", "http://gw?x=1", "ftp://gw"]
)
def test_runtime_address_must_be_a_bare_http_origin(bad: str) -> None:
    with pytest.raises(LiteLlmProxyContractError):
        LiteLlmProxyClient(
            base_url="http://127.0.0.1:4000", master_key="sk", runtime_base_url=bad
        )


async def test_key_usage_aggregates_the_spend_log_for_one_virtual_key() -> None:
    seen: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        assert request.headers["Authorization"] == "Bearer sk-master-secret"
        return httpx.Response(
            200,
            json=[
                {"prompt_tokens": 100, "completion_tokens": 10, "spend": 0.0},
                {"prompt_tokens": 250, "completion_tokens": 5, "spend": 0.0012},
                {"prompt_tokens": None, "completion_tokens": 0, "status": "failure"},
            ],
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        client = LiteLlmProxyClient(
            base_url="http://127.0.0.1:4000", master_key="sk-master-secret", http=http
        )
        usage = await client.key_usage("hashed/token+id")

    assert seen == ["http://127.0.0.1:4000/spend/logs?api_key=hashed%2Ftoken%2Bid"]
    assert usage is not None
    assert (usage.requests, usage.prompt_tokens, usage.completion_tokens) == (
        3,
        350,
        15,
    )
    assert usage.spend_usd == 0.0012
    assert usage.failed_requests == 1


async def test_key_usage_is_none_when_the_proxy_returns_no_log_list() -> None:
    def respond(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"detail": "spend logs disabled"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        client = LiteLlmProxyClient(
            base_url="http://127.0.0.1:4000", master_key="sk-master-secret", http=http
        )
        assert await client.key_usage("abc") is None


def _spend_fixture(name: str) -> dict[str, object]:
    """One spend row LiteLLM built, not a hand-written stand-in."""
    path = Path(__file__).parent / "fixtures" / name
    loaded = json.loads(path.read_text())
    if not isinstance(loaded, dict):
        raise AssertionError(f"{name} is not an object")
    return loaded


def _usage_transport(rows: list[object]) -> httpx.MockTransport:
    """A spend-log response of exactly `rows`."""

    def respond(_request: httpx.Request) -> httpx.Response:
        """Return the spend rows this transport was given."""
        return httpx.Response(200, json=rows)

    return httpx.MockTransport(respond)


async def _key_usage(rows: list[object]):
    """What key_usage returns for a spend log of exactly `rows`."""
    async with httpx.AsyncClient(transport=_usage_transport(rows)) as http:
        client = LiteLlmProxyClient(
            base_url="http://127.0.0.1:4000",
            master_key="sk-master-secret",
            http=http,
        )
        return await client.key_usage("hashed-token")


async def test_key_usage_groups_rows_by_model_and_serving_provider() -> None:
    """Two providers of one model stay separate, and the job total includes both."""
    wafer = _spend_fixture("spend_row_fixture_acompletion.json")
    crusoe = _spend_fixture("spend_row_fixture_anthropic_messages.json")
    metadata = crusoe["metadata"]
    assert isinstance(metadata, dict)
    metadata["spend_logs_metadata"] = {"served_by": "Crusoe"}
    usage = await _key_usage([wafer, crusoe])

    assert usage is not None
    assert (usage.requests, usage.prompt_tokens, usage.completion_tokens) == (
        2,
        10000,
        2,
    )
    assert [
        (
            item.model,
            item.provider,
            item.calls,
            item.prompt_tokens,
            item.cached_tokens,
            item.cache_write_tokens,
        )
        for item in usage.providers
    ] == [
        (
            "openrouter/deepseek/deepseek-v4-flash",
            "Crusoe",
            1,
            5000,
            4800,
            0,
        ),
        (
            "openrouter/deepseek/deepseek-v4-flash",
            "Wafer",
            1,
            5000,
            4800,
            0,
        ),
    ]


async def test_key_usage_counts_unstamped_rows_in_totals_but_not_in_providers() -> None:
    """A row with no serving provider still counts, and gets no provider group."""
    stamped = _spend_fixture("spend_row_fixture_acompletion.json")
    usage = await _key_usage(
        [
            stamped,
            {
                "model": "openrouter/openai/gpt-4.1",
                "prompt_tokens": 100,
                "completion_tokens": 1,
                "spend": 0.0,
                "metadata": {},
            },
        ]
    )

    assert usage is not None
    assert (usage.requests, usage.prompt_tokens) == (2, 5100)
    assert [item.provider for item in usage.providers] == ["Wafer"]
    assert usage.providers[0].calls == 1


async def test_key_usage_reads_cached_and_write_tokens_from_the_usage_object() -> None:
    """Cache read and write counts come from prompt_tokens_details, summed per group."""
    usage = await _key_usage(
        [
            _spend_fixture("spend_row_fixture_acompletion.json"),
            _spend_fixture("spend_row_fixture_anthropic_messages.json"),
        ]
    )

    assert usage is not None
    assert len(usage.providers) == 1
    group = usage.providers[0]
    assert (group.provider, group.calls, group.prompt_tokens) == ("Wafer", 2, 10000)
    assert (group.cached_tokens, group.cache_write_tokens) == (9600, 0)


async def test_key_usage_cached_tokens_are_none_when_a_row_does_not_report_them() -> (
    None
):
    """One row that omits a cache count makes that count unknown for the group."""
    first = _spend_fixture("spend_row_fixture_acompletion.json")
    second = _spend_fixture("spend_row_fixture_anthropic_messages.json")
    metadata = second["metadata"]
    assert isinstance(metadata, dict)
    usage_object = metadata["usage_object"]
    assert isinstance(usage_object, dict)
    details = usage_object["prompt_tokens_details"]
    assert isinstance(details, dict)
    del details["cached_tokens"]
    usage = await _key_usage([first, second])

    assert usage is not None
    assert len(usage.providers) == 1
    assert usage.providers[0].cached_tokens is None
    assert usage.providers[0].cache_write_tokens == 0


def _pricing_payload() -> dict[str, object]:
    return {
        "model_name": "cheaperinference/gpt-4.1-nano",
        "litellm_params": {"model": "openai/gpt-4.1-nano"},
        "model_info": {
            "id": "cheaperinference/gpt-4.1-nano",
            "ge_platform_provider": "cheaperinference",
            "pricing_version": "sha256:new",
            "pricing_checked_at": "2026-09-17T18:00:00.000Z",
            "input_cost_per_token": 0.000000085,
            "output_cost_per_token": 0.00000034,
        },
    }


async def test_an_interrupted_rotation_finishes_without_recreating_the_row() -> None:
    """Codex (PR 428): the rotated row already exists, so a retry must only
    delete the stale ids; recreating it is rejected by the gateway."""
    from ge_core.adapters.litellm_proxy import rotated_model_id

    payload = _pricing_payload()
    target = rotated_model_id(payload["model_info"])  # type: ignore[arg-type]
    seen: list[tuple[str, object]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        seen.append((request.url.path, json.loads(request.content or b"{}")))
        return httpx.Response(200, json={"ok": True})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        proxy = LiteLlmProxyClient(
            base_url="https://gateway.test", master_key="sk-master", http=http
        )
        outcome = await proxy.upsert_platform_model(
            payload,
            existing_ids=["cheaperinference/gpt-4.1-nano", target],
        )

    assert outcome == "rotated"
    # Codex (PR 428 r2): the retained row is updated, never recreated, so a
    # metadata change outside the pricing stamp still lands.
    assert [path for path, _body in seen] == ["/model/update", "/model/delete"]
    assert seen[0][1]["model_info"]["id"] == target
    assert seen[1][1] == {"id": "cheaperinference/gpt-4.1-nano"}


async def test_an_applied_update_also_deletes_leftover_duplicate_rows() -> None:
    """Codex (PR 428): a duplicate left by an earlier interrupted rotation is
    removed once the update itself lands."""
    payload = _pricing_payload()
    info = payload["model_info"]
    seen: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        if request.url.path == "/model/update":
            return httpx.Response(200, json={"model_info": dict(info)})  # type: ignore[arg-type]
        return httpx.Response(200, json={"ok": True})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        proxy = LiteLlmProxyClient(
            base_url="https://gateway.test", master_key="sk-master", http=http
        )
        outcome = await proxy.upsert_platform_model(
            payload,
            existing_ids=[
                "cheaperinference/gpt-4.1-nano",
                "cheaperinference/gpt-4.1-nano@deadbeefcafe",
            ],
        )

    assert outcome == "updated"
    assert seen == ["/model/update", "/model/delete"]


async def test_a_kept_cache_rate_rotates_the_row() -> None:
    """A kept cache rate the payload dropped does not count as applied."""
    payload = _pricing_payload()
    info = dict(payload["model_info"])  # type: ignore[arg-type]
    seen: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        """Echo the new base rates and a cache rate the payload no longer sends."""
        seen.append(request.url.path)
        if request.url.path == "/model/update":
            return httpx.Response(
                200,
                json={"model_info": {**info, "cache_read_input_token_cost": 0.5}},
            )
        return httpx.Response(200, json={"ok": True})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        proxy = LiteLlmProxyClient(
            base_url="https://gateway.test", master_key="sk-master", http=http
        )
        outcome = await proxy.upsert_platform_model(
            payload, existing_ids=["cheaperinference/gpt-4.1-nano"]
        )

    assert outcome == "rotated"
    assert seen == ["/model/update", "/model/new", "/model/delete"]


async def test_an_http_failure_carries_the_gateways_reason_scrubbed() -> None:
    """The gateway's own error text survives for the log; a key it echoes does not."""
    leaked = "sk-live-0123456789abcdefABCDEF"

    def respond(_request: httpx.Request) -> httpx.Response:
        """Answer 500 with a message that echoes a key."""
        return httpx.Response(
            500, json={"error": {"message": f"UNIQUE constraint failed; key={leaked}"}}
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        proxy = LiteLlmProxyClient(
            base_url="http://localhost:4000", master_key="sk-master", http=http
        )
        with pytest.raises(LiteLlmProxyError) as caught:
            await proxy.delete_model("sh-alias")

    assert caught.value.status_code == 500
    assert caught.value.detail is not None
    assert "UNIQUE constraint failed" in caught.value.detail
    assert leaked not in caught.value.detail
    assert leaked not in str(caught.value)


async def test_an_opaque_upstream_key_the_gateway_echoes_never_reaches_detail() -> None:
    """Review: a self-hosted key has no known shape, so it is masked by exact value."""
    opaque = "lm-studio-token-abcdef"

    def respond(_request: httpx.Request) -> httpx.Response:
        """Answer 500 with a message that echoes the upstream key."""
        return httpx.Response(
            500,
            json={"error": {"message": f"update failed: api_key={opaque} rejected"}},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        proxy = LiteLlmProxyClient(
            base_url="http://localhost:4000", master_key="sk-master", http=http
        )
        with pytest.raises(LiteLlmProxyError) as caught:
            await proxy.add_model(
                ModelRegistration(
                    alias="sh-alias",
                    upstream_model="openai/m",
                    api_base="https://studio.example/v1",
                    api_key=SecretStr(opaque),
                    user_id="u",
                    endpoint_id=UUID(int=1),
                )
            )

    assert caught.value.detail is not None and "update failed" in caught.value.detail
    assert opaque not in caught.value.detail


async def test_a_key_too_uniform_to_mask_drops_the_detail() -> None:
    """Review: scrub skips exact masking of a low-variety key, so no detail is kept."""
    uniform = "a" * 32

    def respond(_request: httpx.Request) -> httpx.Response:
        """Answer 500 with a message that echoes the management key."""
        return httpx.Response(500, json={"error": {"message": f"bad key {uniform}"}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        proxy = LiteLlmProxyClient(
            base_url="http://localhost:4000", master_key=uniform, http=http
        )
        with pytest.raises(LiteLlmProxyError) as caught:
            await proxy.delete_model("sh-alias")

    assert caught.value.status_code == 500
    assert caught.value.detail is None


async def test_an_update_saved_before_the_pod_reloads_counts_as_registered() -> None:
    """LiteLLM 1.97.0: the DB write is durable; only this pod's reload lagged."""
    saved = (
        "Model update was saved to the database, but the model id(s) ['sh-a'] are not "
        "live in this pod's router after the reload and are not being served by this "
        "pod. Other pods reload on their own interval."
    )

    def respond(request: httpx.Request) -> httpx.Response:
        """Answer every update with the reload-degraded 500."""
        assert request.url.path == "/model/update"
        return httpx.Response(500, json={"error": {"message": saved, "code": "500"}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        proxy = LiteLlmProxyClient(
            base_url="http://localhost:4000", master_key="sk-master", http=http
        )
        await proxy.add_model(
            ModelRegistration(
                alias="sh-a",
                upstream_model="openai/m",
                api_base="https://studio.example/v1",
                user_id="u",
                endpoint_id=UUID(int=1),
            )
        )


async def test_a_reload_that_dropped_other_models_is_accepted_but_warned(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Review: the write is durable either way, but a degraded pod must be visible."""
    collateral = (
        "Model update was saved to the database, but the reload it triggered degraded "
        "this pod's serving state. Previously served model id(s) "
        "['cheaperinference/x'] are also no longer being served by this pod. "
        "Other pods reload on their own "
        "interval."
    )

    def respond(_request: httpx.Request) -> httpx.Response:
        """Answer the update with the collateral reload-degraded 500."""
        return httpx.Response(500, json={"error": {"message": collateral}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        proxy = LiteLlmProxyClient(
            base_url="http://localhost:4000", master_key="sk-master", http=http
        )
        logger = "ge_core.adapters.litellm_proxy"
        with caplog.at_level(logging.WARNING, logger=logger):
            await proxy.add_model(
                ModelRegistration(
                    alias="sh-a",
                    upstream_model="openai/m",
                    api_base="https://studio.example/v1",
                    user_id="u",
                    endpoint_id=UUID(int=1),
                )
            )

    warned = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    assert any("cheaperinference/x" in line for line in warned), warned


async def test_a_byok_route_saved_but_not_live_still_fails() -> None:
    """PR 730 review: a per-job BYOK route has no live fallback, so it stays strict."""
    saved = (
        "Model update was saved to the database, but the model id(s) ['ge-ci-a'] are "
        "not live in this pod's router after the reload and are not being served by "
        "this pod. Other pods reload on their own interval."
    )

    def respond(_request: httpx.Request) -> httpx.Response:
        """Answer the update with the reload-degraded 500."""
        return httpx.Response(500, json={"error": {"message": saved}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        proxy = LiteLlmProxyClient(
            base_url="http://localhost:4000", master_key="sk-master", http=http
        )
        with pytest.raises(LiteLlmProxyError):
            await proxy.add_model(
                ByokModelRegistration(
                    alias="ge-ci-a",
                    upstream_model="deepseek/deepseek-chat",
                    api_base="https://api.deepseek.com",
                    api_key=SecretStr("dsk-0123456789abcdefXYZ"),
                    input_cost_per_token=0.0,
                    output_cost_per_token=0.0,
                )
            )


async def test_a_saved_answer_never_logs_a_key_scrub_could_not_mask(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """PR 730 review: the saved-branch warning keeps the error path's leftover check."""
    key = "aaaaaaaaaaaa"
    saved = (
        f"Model update was saved to the database, but the model id(s) ['{key}'] are "
        "not live in this pod's router after the reload and are not being served by "
        "this pod."
    )

    def respond(_request: httpx.Request) -> httpx.Response:
        """Echo the uniform key inside the reload-degraded 500."""
        return httpx.Response(500, json={"error": {"message": saved}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        proxy = LiteLlmProxyClient(
            base_url="http://localhost:4000", master_key="sk-master", http=http
        )
        logger = "ge_core.adapters.litellm_proxy"
        with caplog.at_level(logging.WARNING, logger=logger):
            await proxy.add_model(
                ModelRegistration(
                    alias="sh-a",
                    upstream_model="openai/m",
                    api_base="https://studio.example/v1",
                    api_key=SecretStr(key),
                    user_id="u",
                    endpoint_id=UUID(int=1),
                )
            )

    assert caplog.records, "the saved answer is still logged"
    assert all(key not in r.getMessage() for r in caplog.records)


# Review (PR 1906), shown invalid: these cases test `LiteLlmProxyClient`, so they stay
# with its other tests; the suite sets no module size (test_jobs_api.py: 11,842 lines).
def _platform_row(name: str) -> dict[str, object]:
    """One synced cheaperinference row on the gateway's /model/info."""
    return {
        "model_name": f"cheaperinference/{name}",
        "model_info": {
            "ge_platform_provider": "cheaperinference",
            "input_cost_per_token": 0.000000085,
            "output_cost_per_token": 0.00000034,
            "pricing_checked_at": datetime.now(UTC).isoformat(),
        },
    }


async def test_an_expired_platform_catalog_is_served_while_it_refreshes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """2026-11-14: a run-surface read never waits on the gateway once this process
    holds a listing; the expired one is served and one refresh runs beside it."""
    from ge_core.adapters import litellm_proxy as module

    clock = [1000.0]
    monkeypatch.setattr(module, "monotonic", lambda: clock[0])
    gate = asyncio.Event()
    rows = [[_platform_row("old")], [_platform_row("new")]]
    requests = 0

    async def respond(_request: httpx.Request) -> httpx.Response:
        """Answer at once the first time, then only once the gate opens."""
        nonlocal requests
        requests += 1
        if requests > 1:
            await gate.wait()
        return httpx.Response(200, json={"data": rows[min(requests, 2) - 1]})

    provider = PLATFORM_GATEWAY_PROVIDERS["cheaperinference"]
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        client = LiteLlmProxyClient(
            base_url="https://gateway.test", master_key="sk-master", http=http
        )
        first = await client.platform_models(provider)
        clock[0] += module._PLATFORM_CATALOG_CACHE_SECONDS + 1
        expired = await asyncio.wait_for(client.platform_models(provider), 1)
        again = await asyncio.wait_for(client.platform_models(provider), 1)
        gate.set()
        await asyncio.gather(*client._platform_refreshes.values())
        refreshed = await client.platform_models(provider)

    assert [m.provider_model_id for m in first] == ["cheaperinference/old"]
    assert expired == first and again == first
    assert requests == 2
    assert [m.provider_model_id for m in refreshed] == ["cheaperinference/new"]


async def test_a_failed_platform_refresh_keeps_the_last_listing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A gateway outage after a good listing leaves that listing served, and the
    failure is not retried on every read."""
    from ge_core.adapters import litellm_proxy as module

    clock = [1000.0]
    monkeypatch.setattr(module, "monotonic", lambda: clock[0])
    requests = 0

    def respond(_request: httpx.Request) -> httpx.Response:
        """List once, then fail."""
        nonlocal requests
        requests += 1
        if requests > 1:
            return httpx.Response(503, json={"error": "down"})
        return httpx.Response(200, json={"data": [_platform_row("kept")]})

    provider = PLATFORM_GATEWAY_PROVIDERS["cheaperinference"]
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        client = LiteLlmProxyClient(
            base_url="https://gateway.test", master_key="sk-master", http=http
        )
        first = await client.platform_models(provider)
        clock[0] += module._PLATFORM_CATALOG_CACHE_SECONDS + 1
        served = await client.platform_models(provider)
        await asyncio.gather(*client._platform_refreshes.values())
        after_failure = await client.platform_models(provider)
        await asyncio.gather(*client._platform_refreshes.values())
        assert requests == 2
        clock[0] += module._PLATFORM_CATALOG_CACHE_SECONDS + 1
        await client.platform_models(provider)
        await asyncio.gather(*client._platform_refreshes.values())

    assert served == first and after_failure == first
    assert requests == 3


async def test_a_slow_background_refresh_still_replaces_the_listing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review, PR 1906: no read waits on a background refresh, so a gateway that
    answers after 2 s still replaces the listing within the client's timeout."""
    from ge_core.adapters import litellm_proxy as module

    clock = [1000.0]
    monkeypatch.setattr(module, "monotonic", lambda: clock[0])
    requests = 0

    async def respond(_request: httpx.Request) -> httpx.Response:
        """List at once, then answer the refresh slowly."""
        nonlocal requests
        requests += 1
        if requests > 1:
            await asyncio.sleep(2.2)
            return httpx.Response(200, json={"data": [_platform_row("new")]})
        return httpx.Response(200, json={"data": [_platform_row("old")]})

    provider = PLATFORM_GATEWAY_PROVIDERS["cheaperinference"]
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        client = LiteLlmProxyClient(
            base_url="https://gateway.test", master_key="sk-master", http=http
        )
        first = await client.platform_models(provider)
        clock[0] += module._PLATFORM_CATALOG_CACHE_SECONDS + 1
        await client.platform_models(provider)
        await asyncio.gather(*client._platform_refreshes.values())
        refreshed = await client.platform_models(provider)

    assert requests == 2
    assert refreshed != first


# Review finding shown invalid: proving no 2 s cap needs an answer past 2 s, as the
# background refresh's test above does; the passing run races no deadline, and the
# old cap fired at 2.0 s, before the 2.2 s answer.
async def test_a_slow_cold_listing_still_lists_within_the_client_timeout() -> None:
    """The client lists a gateway's models when the gateway answers the first listing
    after 2 s, since only the client's timeout bounds a cold load."""

    async def respond(_request: httpx.Request) -> httpx.Response:
        """Answer the first listing after 2.2 s."""
        await asyncio.sleep(2.2)
        return httpx.Response(200, json={"data": [_platform_row("slow")]})

    provider = PLATFORM_GATEWAY_PROVIDERS["cheaperinference"]
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        client = LiteLlmProxyClient(
            base_url="https://gateway.test", master_key="sk-master", http=http
        )
        listed = await client.platform_models(provider)

    assert [model.provider_model_id for model in listed] == ["cheaperinference/slow"]


def _record_timeouts(monkeypatch: pytest.MonkeyPatch) -> list[float | None]:
    """The delay of every `asyncio.timeout` the test then enters, each still applied;
    `asyncio.wait_for` calls its own copy, so a test's hang guard is not recorded."""
    real_timeout = asyncio.timeout
    bounds: list[float | None] = []

    def recording_timeout(delay: float | None) -> asyncio.Timeout:
        """Note the bound a wait is given, then apply it."""
        bounds.append(delay)
        return real_timeout(delay)

    monkeypatch.setattr(asyncio, "timeout", recording_timeout)
    return bounds


async def test_a_stalled_identity_token_fails_a_gateway_request_in_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A token fetch that never returns fails the request, and its wait is bounded by
    exactly the client's configured timeout."""
    bounds = _record_timeouts(monkeypatch)

    async def stalled() -> str:
        """A token fetch that never returns."""
        return await asyncio.get_running_loop().create_future()

    async def respond(_request: httpx.Request) -> httpx.Response:
        """Answer at once; a bounded token wait never gets here."""
        return httpx.Response(200, json={"status": "healthy"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        client = LiteLlmProxyClient(
            base_url="https://gateway.test",
            master_key="sk-master",
            http=http,
            timeout_seconds=0.2,
            identity_token_provider=stalled,
        )
        # The 5 s bound only keeps an unbounded token wait from hanging the suite.
        with pytest.raises(LiteLlmProxyError, match="identity token was unavailable"):
            await asyncio.wait_for(
                client._request("GET", "/health/readiness"), timeout=5
            )

    assert bounds == [0.2]


async def test_a_drip_fed_cold_listing_fails_within_the_client_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A `/model/info` that never finishes fails a cold listing under exactly the
    client's timeout, and the next read gets that failure cached, with no request."""
    bounds = _record_timeouts(monkeypatch)
    requests = 0

    async def respond(_request: httpx.Request) -> httpx.Response:
        """Never finish, as a gateway dripping bytes past httpx's per-read timeout."""
        nonlocal requests
        requests += 1
        return await asyncio.get_running_loop().create_future()

    provider = PLATFORM_GATEWAY_PROVIDERS["cheaperinference"]
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        client = LiteLlmProxyClient(
            base_url="https://gateway.test",
            master_key="sk-master",
            http=http,
            timeout_seconds=0.2,
        )
        for _ in range(2):
            # The 5 s bound only keeps an unbounded load from hanging the suite.
            with pytest.raises(LiteLlmProxyError, match="platform catalog timed out"):
                await asyncio.wait_for(client.platform_models(provider), timeout=5)

    assert (bounds, requests) == ([0.2], 1)


async def test_a_drip_fed_refresh_ends_within_the_client_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A background refresh whose `/model/info` never finishes ends under exactly the
    client's timeout, and reads keep the last listing."""
    from ge_core.adapters import litellm_proxy as module

    clock = [1000.0]
    monkeypatch.setattr(module, "monotonic", lambda: clock[0])
    bounds = _record_timeouts(monkeypatch)
    requests = 0

    async def respond(_request: httpx.Request) -> httpx.Response:
        """List at once, then never finish the refresh's listing."""
        nonlocal requests
        requests += 1
        if requests > 1:
            return await asyncio.get_running_loop().create_future()
        return httpx.Response(200, json={"data": [_platform_row("kept")]})

    provider = PLATFORM_GATEWAY_PROVIDERS["cheaperinference"]
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        client = LiteLlmProxyClient(
            base_url="https://gateway.test",
            master_key="sk-master",
            http=http,
            timeout_seconds=0.2,
        )
        first = await client.platform_models(provider)
        clock[0] += module._PLATFORM_CATALOG_CACHE_SECONDS + 1
        served = await client.platform_models(provider)
        # The 5 s bound only keeps an unbounded refresh from hanging the suite.
        await asyncio.wait_for(
            asyncio.gather(*client._platform_refreshes.values()), timeout=5
        )
        after = await client.platform_models(provider)

    assert (bounds, requests) == ([0.2, 0.2], 2)
    assert served == first and after == first


async def test_a_held_listing_expires_prices_that_aged_during_an_outage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex, PR 1906: a listing held through a failed refresh re-checks its price
    dates on every read, so a price past freshness is not selectable."""
    from ge_core.adapters import litellm_proxy as module

    clock = [1000.0]
    monkeypatch.setattr(module, "monotonic", lambda: clock[0])
    requests = 0

    def respond(_request: httpx.Request) -> httpx.Response:
        """List once, then fail."""
        nonlocal requests
        requests += 1
        if requests > 1:
            return httpx.Response(503, json={"error": "down"})
        return httpx.Response(200, json={"data": [_platform_row("kept")]})

    provider = PLATFORM_GATEWAY_PROVIDERS["cheaperinference"]
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        client = LiteLlmProxyClient(
            base_url="https://gateway.test", master_key="sk-master", http=http
        )
        (fresh,) = await client.platform_models(provider)
        clock[0] += module._PLATFORM_CATALOG_CACHE_SECONDS + 1
        await client.platform_models(provider)
        await asyncio.gather(*client._platform_refreshes.values())
        monkeypatch.setattr(
            module, "cheaperinference_price_is_fresh", lambda _at: False
        )
        (held,) = await client.platform_models(provider)

    assert fresh.availability_reason is None
    assert held.availability_reason == CatalogUnavailableReason.CACHE_EXPIRED
    assert held.price == fresh.price


async def test_an_unexpected_refresh_failure_also_waits_out_the_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review, 2026-11-14: a refresh that fails outside the gateway's own errors (a
    changed `/model/info` shape) is not started again on every read."""
    from ge_core.adapters import litellm_proxy as module

    clock = [1000.0]
    monkeypatch.setattr(module, "monotonic", lambda: clock[0])

    def respond(_request: httpx.Request) -> httpx.Response:
        """List one synced row."""
        return httpx.Response(200, json={"data": [_platform_row("kept")]})

    provider = PLATFORM_GATEWAY_PROVIDERS["cheaperinference"]
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        client = LiteLlmProxyClient(
            base_url="https://gateway.test", master_key="sk-master", http=http
        )
        first = await client.platform_models(provider)
        attempts = 0

        async def broken(_provider: object) -> tuple[object, ...]:
            """Fail the way an unexpected response shape would."""
            nonlocal attempts
            attempts += 1
            raise KeyError("data")

        monkeypatch.setattr(client, "_load_platform_models", broken)
        clock[0] += module._PLATFORM_CATALOG_CACHE_SECONDS + 1
        served = await client.platform_models(provider)
        await asyncio.gather(*client._platform_refreshes.values())
        again = await client.platform_models(provider)
        await asyncio.gather(*client._platform_refreshes.values())

    assert served == first and again == first
    assert attempts == 1


async def test_a_platform_refresh_wakes_pages_only_when_the_listing_changed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Devin, PR 1906: a refresh that replaces the rows a read already answered with
    calls `on_change`; one that finds the same rows does not."""
    from ge_core.adapters import litellm_proxy as module

    clock = [1000.0]
    monkeypatch.setattr(module, "monotonic", lambda: clock[0])
    old, new = _platform_row("old"), _platform_row("new")
    answers = [[old], [old], [new]]
    requests = 0

    def respond(_request: httpx.Request) -> httpx.Response:
        """List the next answer."""
        nonlocal requests
        requests += 1
        return httpx.Response(200, json={"data": answers[requests - 1]})

    woken = 0

    async def wake() -> None:
        """Count the pages woken."""
        nonlocal woken
        woken += 1

    provider = PLATFORM_GATEWAY_PROVIDERS["cheaperinference"]
    seen: list[int] = []
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        client = LiteLlmProxyClient(
            base_url="https://gateway.test", master_key="sk-master", http=http
        )
        await client.platform_models(provider, on_change=wake)
        for _ in range(2):
            clock[0] += module._PLATFORM_CATALOG_CACHE_SECONDS + 1
            await client.platform_models(provider, on_change=wake)
            await asyncio.gather(*client._platform_refreshes.values())
            seen.append(woken)

    assert requests == 3
    assert seen == [0, 1]


async def test_a_failed_wake_is_sent_again_by_the_next_refresh(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review, PR 1906: a change whose wake failed reaches open pages on the next
    refresh, though that refresh finds the same rows."""
    from ge_core.adapters import litellm_proxy as module

    clock = [1000.0]
    monkeypatch.setattr(module, "monotonic", lambda: clock[0])
    old, new = _platform_row("old"), _platform_row("new")
    answers = [[old], [new], [new]]
    requests = 0

    def respond(_request: httpx.Request) -> httpx.Response:
        """List the next answer."""
        nonlocal requests
        requests += 1
        return httpx.Response(200, json={"data": answers[requests - 1]})

    tries: list[str] = []

    async def wake() -> None:
        """Fail the first wake, as a failed live-change write would."""
        tries.append("try")
        if len(tries) == 1:
            raise RuntimeError("live change write failed")

    provider = PLATFORM_GATEWAY_PROVIDERS["cheaperinference"]
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        client = LiteLlmProxyClient(
            base_url="https://gateway.test", master_key="sk-master", http=http
        )
        await client.platform_models(provider, on_change=wake)
        for _ in range(2):
            clock[0] += module._PLATFORM_CATALOG_CACHE_SECONDS + 1
            await client.platform_models(provider, on_change=wake)
            await asyncio.gather(*client._platform_refreshes.values())

    assert requests == 3
    assert len(tries) == 2
