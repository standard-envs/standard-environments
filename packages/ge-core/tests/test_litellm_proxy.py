from __future__ import annotations

import json
from pathlib import Path
from uuid import UUID

import httpx
import pytest
import yaml
from pydantic import ValidationError

from ge_core.adapters.litellm_proxy import (
    LiteLlmProxyClient,
    LiteLlmProxyContractError,
    LiteLlmProxyError,
    VirtualKeyRequest,
)

JOB_ID = UUID("11111111-1111-1111-1111-111111111111")
TRIAL_ID = UUID("22222222-2222-2222-2222-222222222222")
ROOT = Path(__file__).parents[3]


def _request(**overrides: object) -> VirtualKeyRequest:
    values: dict[str, object] = {
        "job_id": JOB_ID,
        "trial_id": TRIAL_ID,
        "user_id": "contributor-7",
        "model": "openrouter/inclusionai/ling-3.0-flash-fin:free",
        "max_budget_usd": 2.5,
    }
    values.update(overrides)
    return VirtualKeyRequest.model_validate(values)


async def test_proxy_readiness_uses_the_pinned_public_endpoint() -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        assert request.url == "http://gateway.test:4000/health/readiness"
        return httpx.Response(200, json={"status": "healthy"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        client = LiteLlmProxyClient(
            base_url="http://gateway.test:4000/", master_key="sk-master", http=http
        )
        assert await client.is_ready()


async def test_mint_creates_a_budgeted_run_scoped_key() -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/key/generate"
        assert request.headers["authorization"] == "Bearer sk-master"
        assert json.loads(request.read()) == {
            "key_alias": (
                "ge-job-11111111-1111-1111-1111-111111111111-"
                "trial-22222222-2222-2222-2222-222222222222"
            ),
            "duration": "24h",
            "models": ["openrouter/inclusionai/ling-3.0-flash-fin:free"],
            "max_budget": 2.5,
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
                "max_budget": 2.5,
                "spend": 0,
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        client = LiteLlmProxyClient(
            base_url="http://gateway.test:4000", master_key="sk-master", http=http
        )
        grant = await client.mint_virtual_key(_request())

    assert grant.secret.get_secret_value() == "sk-run-secret"
    assert grant.token_id == "hashed-token-id"
    assert "sk-run-secret" not in repr(grant)


def test_virtual_key_requires_a_positive_finite_budget() -> None:
    for invalid in (0, -1, float("inf"), float("nan")):
        with pytest.raises(ValidationError):
            _request(max_budget_usd=invalid)


async def test_mint_refuses_a_response_without_a_recoverable_key() -> None:
    def respond(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"token_id": "hash-only"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        client = LiteLlmProxyClient(
            base_url="http://gateway.test:4000", master_key="sk-master", http=http
        )
        with pytest.raises(LiteLlmProxyContractError, match="recoverable key"):
            await client.mint_virtual_key(_request())


async def test_revoke_is_idempotent_when_the_key_is_already_absent() -> None:
    calls = 0

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        assert request.url.path == "/key/delete"
        assert request.read().decode() == '{"keys":["sk-run-secret"]}'
        if calls == 1:
            return httpx.Response(200, json={"deleted_keys": ["hashed-key"]})
        return httpx.Response(404, json={"detail": "key not found"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        client = LiteLlmProxyClient(
            base_url="http://gateway.test:4000", master_key="sk-master", http=http
        )
        await client.revoke_virtual_key("sk-run-secret")
        await client.revoke_virtual_key("sk-run-secret")

    assert calls == 2


def test_runtime_env_routes_openai_and_anthropic_protocols_through_proxy() -> None:
    client = LiteLlmProxyClient(
        base_url="https://gateway.example/proxy/", master_key="sk-master"
    )

    assert client.runtime_env("sk-run-secret") == {
        "ANTHROPIC_API_KEY": "sk-run-secret",
        "ANTHROPIC_BASE_URL": "https://gateway.example/proxy",
        "LITELLM_KEY": "sk-run-secret",
        "OPENAI_API_KEY": "sk-run-secret",
        "OPENAI_BASE_URL": "https://gateway.example/proxy/v1",
    }


async def test_proxy_errors_redact_management_and_run_keys() -> None:
    def respond(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="upstream exploded")

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        client = LiteLlmProxyClient(
            base_url="http://gateway.test:4000", master_key="sk-master", http=http
        )
        with pytest.raises(LiteLlmProxyError) as caught:
            await client.revoke_virtual_key("sk-run-secret")

    message = str(caught.value)
    assert "sk-master" not in message
    assert "sk-run-secret" not in message


def test_local_proxy_config_routes_openrouter_without_retaining_secrets() -> None:
    config = yaml.safe_load((ROOT / "infra/litellm/config.yaml").read_text())

    assert config["model_list"] == [
        {
            "model_name": "openrouter/*",
            "litellm_params": {
                "model": "openrouter/*",
                "api_key": "os.environ/OPENROUTER_API_KEY",
            },
        }
    ]
    assert config["general_settings"] == {
        "master_key": "os.environ/LITELLM_MASTER_KEY",
        "database_url": "os.environ/LITELLM_DATABASE_URL",
    }
