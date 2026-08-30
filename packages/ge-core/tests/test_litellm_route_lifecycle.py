from __future__ import annotations

from pathlib import Path
from uuid import UUID

import httpx
import pytest

from ge_core.adapters.litellm_proxy import LiteLlmProxyClient
from ge_core.adapters.litellm_route_lifecycle import LiteLlmRouteLifecycle
from ge_core.adapters.local_runner import LocalHarborRunner
from ge_core.adapters.local_secrets import LocalFileSecretStore
from ge_core.models.credential import CredentialKind, CredentialProvider, env_for
from ge_core.models.market import CredentialSource
from ge_core.ports.gateway_route import (
    GatewayRoute,
    GatewayRouteRequest,
    GatewayRuntime,
)
from ge_core.ports.runner import JobSpec
from ge_core.ports.secrets import SecretNotFound

JOB_ID = UUID("11111111-1111-1111-1111-111111111111")


async def test_job_route_persists_only_opaque_identity_and_materializes_runtime(
    tmp_path: Path,
) -> None:
    calls: list[tuple[str, object]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        calls.append((request.url.path, request.read()))
        return httpx.Response(
            200,
            json={"key": "sk-run-secret", "token_id": "hashed-token-id"},
        )

    secrets = LocalFileSecretStore(tmp_path / "secrets")
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        lifecycle = LiteLlmRouteLifecycle(
            proxy=LiteLlmProxyClient(
                base_url="https://gateway.test", master_key="sk-master", http=http
            ),
            secrets=secrets,
        )
        route = await lifecycle.prepare(
            GatewayRouteRequest(
                job_id=JOB_ID,
                user_id="contributor-7",
                model="openrouter/openai/gpt-4.1",
                max_budget_usd=2.5,
            )
        )
        runtime = await lifecycle.runtime(route)

    assert route.token_id == "hashed-token-id"
    assert route.secret_ref is not None
    assert route.secret_ref.startswith("file:")
    assert "sk-run-secret" not in repr(route)
    assert runtime.as_env() == {
        "ANTHROPIC_API_KEY": "sk-run-secret",
        "ANTHROPIC_BASE_URL": "https://gateway.test",
        "LITELLM_KEY": "sk-run-secret",
        "OPENAI_API_KEY": "sk-run-secret",
        "OPENAI_BASE_URL": "https://gateway.test/v1",
    }
    assert [call[0] for call in calls] == ["/key/delete", "/key/generate"]
    assert b'"job_id":"11111111-1111-1111-1111-111111111111"' in calls[1][1]
    assert b'"trial_id"' not in calls[1][1]


async def test_release_revokes_before_destroying_local_material(tmp_path: Path) -> None:
    calls: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if request.url.path == "/key/generate":
            return httpx.Response(
                200, json={"key": "sk-run-secret", "token_id": "hashed-token-id"}
            )
        return httpx.Response(200, json={"deleted_keys": ["hashed-token-id"]})

    secrets = LocalFileSecretStore(tmp_path / "secrets")
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        lifecycle = LiteLlmRouteLifecycle(
            proxy=LiteLlmProxyClient(
                base_url="https://gateway.test", master_key="sk-master", http=http
            ),
            secrets=secrets,
        )
        route = await lifecycle.prepare(
            GatewayRouteRequest(
                job_id=JOB_ID,
                user_id="contributor-7",
                model="openrouter/openai/gpt-4.1",
                max_budget_usd=2.5,
            )
        )
        await lifecycle.release(route)

    assert calls == ["/key/delete", "/key/generate", "/key/delete"]
    assert route.secret_ref is not None
    with pytest.raises(SecretNotFound):
        await secrets.get(route.secret_ref)


async def test_prepare_compensates_when_secret_storage_fails() -> None:
    calls: list[str] = []

    class RefusingSecrets:
        async def put(self, _secret: str) -> str:
            raise OSError("disk full")

        async def get(self, _ref: str) -> str:
            raise AssertionError

        async def delete(self, _ref: str) -> None:
            raise AssertionError

    def respond(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if request.url.path == "/key/generate":
            return httpx.Response(
                200, json={"key": "sk-run-secret", "token_id": "hashed-token-id"}
            )
        return httpx.Response(200)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        lifecycle = LiteLlmRouteLifecycle(
            proxy=LiteLlmProxyClient(
                base_url="https://gateway.test", master_key="sk-master", http=http
            ),
            secrets=RefusingSecrets(),
        )
        with pytest.raises(OSError, match="disk full"):
            await lifecycle.prepare(
                GatewayRouteRequest(
                    job_id=JOB_ID,
                    user_id="contributor-7",
                    model="openrouter/openai/gpt-4.1",
                    max_budget_usd=2.5,
                )
            )

    assert calls == ["/key/delete", "/key/generate", "/key/delete"]


def test_gateway_runtime_requires_complete_typed_inputs() -> None:
    with pytest.raises(ValueError, match="must be nonempty"):
        GatewayRuntime(key="", base_url="https://gateway.test")


def test_runner_spec_does_not_render_gateway_secret_material() -> None:
    secret = "sk-runtime-must-not-render"
    spec = JobSpec(
        job_id=JOB_ID,
        harbor_job_config={},
        gateway_runtime=GatewayRuntime(key=secret, base_url="https://gateway.test"),
    )

    assert secret not in repr(spec)


def test_byo_judge_does_not_inherit_the_platform_gateway_endpoint(
    tmp_path: Path,
) -> None:
    secret = "sk-runtime-only"
    spec = JobSpec(
        job_id=JOB_ID,
        harbor_job_config={},
        gateway_runtime=GatewayRuntime(key=secret, base_url="https://gateway.test"),
        judge_credential=env_for(
            CredentialProvider.OPENAI,
            CredentialKind.API_KEY,
            "sk-byo-judge",
        ),
    )

    agent, verifier = LocalHarborRunner(
        tmp_path, harbor_bin="true"
    )._credential_channels(spec, tmp_path / str(JOB_ID))

    assert agent.env["OPENAI_BASE_URL"] == "https://gateway.test/v1"
    assert verifier.env == {"OPENAI_API_KEY": "sk-byo-judge"}
    assert "OPENAI_BASE_URL" not in verifier.env
    assert "LITELLM_KEY" not in verifier.env
    assert spec.credential_source is CredentialSource.PLATFORM


async def test_release_refuses_an_untrusted_gateway_identity_after_rotation(
    tmp_path: Path,
) -> None:
    requested_urls: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requested_urls.append(str(request.url))
        return httpx.Response(200)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        lifecycle = LiteLlmRouteLifecycle(
            proxy=LiteLlmProxyClient(
                base_url="https://new-gateway.test", master_key="sk-master", http=http
            ),
            secrets=LocalFileSecretStore(tmp_path / "secrets"),
        )
        with pytest.raises(ValueError, match="manager is unavailable"):
            await lifecycle.release(
                GatewayRoute(
                    job_id=JOB_ID,
                    gateway_id="https://old-gateway.test",
                    key_alias=f"ge-job-{JOB_ID}",
                    token_id="old-token-id",
                    secret_ref="already-deleted",
                )
            )

    assert requested_urls == []
