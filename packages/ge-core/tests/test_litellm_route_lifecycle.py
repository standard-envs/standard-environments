from __future__ import annotations

import json
import math
from pathlib import Path
from uuid import UUID

import httpx
import pytest
from pydantic import SecretStr

from ge_core.adapters.litellm_proxy import LiteLlmProxyClient
from ge_core.adapters.litellm_route_lifecycle import LiteLlmRouteLifecycle
from ge_core.adapters.local_runner import LocalHarborRunner
from ge_core.adapters.local_secrets import LocalFileSecretStore
from ge_core.models.credential import CredentialKind, CredentialProvider, env_for
from ge_core.models.market import CredentialSource
from ge_core.ports.gateway_route import (
    GatewayProtocol,
    GatewayRoute,
    GatewayRouteRequest,
    GatewayRuntime,
)
from ge_core.ports.runner import JobSpec
from ge_core.ports.secrets import SecretNotFound

JOB_ID = UUID("11111111-1111-1111-1111-111111111111")


def _byok_request() -> GatewayRouteRequest:
    return GatewayRouteRequest(
        job_id=JOB_ID,
        user_id="user-a",
        model="cheaperinference/gpt-4.1-nano",
        max_budget_usd=1.0,
        deployment_alias="ge-ci-11111111111111111111111111111111",
        upstream_model="openai/gpt-4.1-nano",
        upstream_api_base="https://api.cheaperinference.com/v1",
        upstream_api_key=SecretStr("ci-private-key"),
        credential_id=UUID("22222222-2222-2222-2222-222222222222"),
        input_cost_per_token=0.000000085,
        output_cost_per_token=0.00000034,
        cache_read_input_token_cost=0.00000001,
        cache_creation_input_token_cost=0.00000002,
    )


def _missing_key_response() -> httpx.Response:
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


async def test_first_activation_mints_after_absent_alias_cleanup(
    tmp_path: Path,
) -> None:
    calls: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if request.url.path == "/key/delete":
            return _missing_key_response()
        return httpx.Response(
            200, json={"key": "sk-run-secret", "token_id": "hashed-token-id"}
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        lifecycle = LiteLlmRouteLifecycle(
            proxy=LiteLlmProxyClient(
                base_url="https://gateway.test", master_key="sk-master", http=http
            ),
            secrets=LocalFileSecretStore(tmp_path / "secrets"),
        )
        route = await lifecycle.prepare(
            GatewayRouteRequest(
                job_id=JOB_ID,
                user_id="contributor-7",
                model="openrouter/openai/gpt-4.1",
                max_budget_usd=2.5,
            )
        )

    assert route.token_id == "hashed-token-id"
    assert calls == ["/key/delete", "/key/generate"]


async def test_byok_activation_registers_one_model_and_cleans_every_artifact(
    tmp_path: Path,
) -> None:
    calls: list[tuple[str, bytes]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        calls.append((request.url.path, request.read()))
        if request.url.path == "/key/generate":
            return httpx.Response(
                200, json={"key": "sk-virtual", "token_id": "token-id"}
            )
        if request.url.path == "/model/update":
            return httpx.Response(
                404,
                json={"error": {"message": "Authentication Error, model not found"}},
            )
        return httpx.Response(200, json={"ok": True})

    secrets = LocalFileSecretStore(tmp_path / "secrets")
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        lifecycle = LiteLlmRouteLifecycle(
            proxy=LiteLlmProxyClient(
                base_url="https://gateway.test", master_key="sk-master", http=http
            ),
            secrets=secrets,
        )
        route = await lifecycle.prepare(_byok_request())
        runtime = await lifecycle.runtime(route)
        await lifecycle.release(route)

    paths = [path for path, _ in calls]
    assert paths == [
        "/key/delete",
        "/model/delete",
        "/model/update",
        "/model/new",
        "/key/generate",
        "/key/delete",
        "/model/delete",
    ]
    registration = next(body for path, body in calls if path == "/model/new")
    key_request = next(body for path, body in calls if path == "/key/generate")
    registration_params = json.loads(registration)["litellm_params"]
    assert b"ci-private-key" in registration
    assert b"ci-private-key" not in key_request
    assert registration_params["cache_read_input_token_cost"] == 0.00000001
    assert registration_params["cache_creation_input_token_cost"] == 0.00000002
    assert runtime.key == "sk-virtual"
    assert "ci-private-key" not in repr(route)
    with pytest.raises(SecretNotFound):
        await secrets.get(route.secret_ref)


async def test_byok_registration_failure_never_mints_or_stores_a_key(
    tmp_path: Path,
) -> None:
    calls: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if request.url.path == "/model/update":
            return httpx.Response(
                404,
                json={"error": {"message": "Authentication Error, model not found"}},
            )
        if request.url.path == "/model/new":
            return httpx.Response(503, json={"error": {"message": "unavailable"}})
        return httpx.Response(200, json={"ok": True})

    secret_root = tmp_path / "secrets"
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        lifecycle = LiteLlmRouteLifecycle(
            proxy=LiteLlmProxyClient(
                base_url="https://gateway.test", master_key="sk-master", http=http
            ),
            secrets=LocalFileSecretStore(secret_root),
        )
        with pytest.raises(Exception, match="503"):
            await lifecycle.prepare(_byok_request())

    assert calls == [
        "/key/delete",
        "/model/delete",
        "/model/update",
        "/model/new",
        "/model/delete",
    ]
    assert "/key/generate" not in calls
    assert not secret_root.exists() or not list(secret_root.iterdir())


async def test_byok_key_mint_failure_deletes_the_transient_model(
    tmp_path: Path,
) -> None:
    calls: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if request.url.path == "/model/update":
            return httpx.Response(
                404,
                json={"error": {"message": "Authentication Error, model not found"}},
            )
        if request.url.path == "/key/generate":
            return httpx.Response(503, json={"error": {"message": "unavailable"}})
        return httpx.Response(200, json={"ok": True})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        lifecycle = LiteLlmRouteLifecycle(
            proxy=LiteLlmProxyClient(
                base_url="https://gateway.test", master_key="sk-master", http=http
            ),
            secrets=LocalFileSecretStore(tmp_path / "secrets"),
        )
        with pytest.raises(Exception, match="503"):
            await lifecycle.prepare(_byok_request())

    assert calls[-2:] == ["/key/generate", "/model/delete"]


async def test_byok_release_retries_after_partial_remote_cleanup(
    tmp_path: Path,
) -> None:
    calls: list[str] = []
    model_deletes = 0

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal model_deletes
        calls.append(request.url.path)
        if request.url.path == "/key/delete":
            return (
                httpx.Response(200, json={"deleted_keys": ["token-id"]})
                if calls.count("/key/delete") == 1
                else _missing_key_response()
            )
        model_deletes += 1
        if model_deletes == 1:
            return httpx.Response(503, json={"error": {"message": "unavailable"}})
        return httpx.Response(200, json={"ok": True})

    secrets = LocalFileSecretStore(tmp_path / "secrets")
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        lifecycle = LiteLlmRouteLifecycle(
            proxy=LiteLlmProxyClient(
                base_url="https://gateway.test", master_key="sk-master", http=http
            ),
            secrets=secrets,
        )
        route = GatewayRoute(
            job_id=JOB_ID,
            gateway_id=lifecycle.gateway_id,
            key_alias=f"ge-job-{JOB_ID}",
            token_id="token-id",
            secret_ref=lifecycle.secret_ref(JOB_ID),
            deployment_alias="ge-ci-11111111111111111111111111111111",
        )
        await secrets.put_at(route.secret_ref, "sk-virtual")
        with pytest.raises(Exception, match="503"):
            await lifecycle.release(route)
        assert await secrets.get(route.secret_ref) == "sk-virtual"
        await lifecycle.release(route)

    assert calls == [
        "/key/delete",
        "/model/delete",
        "/key/delete",
        "/model/delete",
    ]
    with pytest.raises(SecretNotFound):
        await secrets.get(route.secret_ref)


async def test_byok_release_attempts_model_cleanup_when_key_revoke_fails(
    tmp_path: Path,
) -> None:
    calls: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if request.url.path == "/key/delete":
            return httpx.Response(503, json={"error": {"message": "unavailable"}})
        return httpx.Response(200, json={"ok": True})

    secrets = LocalFileSecretStore(tmp_path / "secrets")
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        lifecycle = LiteLlmRouteLifecycle(
            proxy=LiteLlmProxyClient(
                base_url="https://gateway.test", master_key="sk-master", http=http
            ),
            secrets=secrets,
        )
        route = GatewayRoute(
            job_id=JOB_ID,
            gateway_id=lifecycle.gateway_id,
            key_alias=f"ge-job-{JOB_ID}",
            token_id="token-id",
            secret_ref=lifecycle.secret_ref(JOB_ID),
            deployment_alias="ge-ci-11111111111111111111111111111111",
        )
        await secrets.put_at(route.secret_ref, "sk-virtual")

        with pytest.raises(Exception, match="503"):
            await lifecycle.release(route)

    assert calls == ["/key/delete", "/model/delete"]
    assert await secrets.get(route.secret_ref) == "sk-virtual"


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
        "OPENAI_API_KEY": "sk-run-secret",
        "OPENAI_BASE_URL": "https://gateway.test/v1",
    }
    assert [call[0] for call in calls] == ["/key/delete", "/key/generate"]
    assert b'"job_id":"11111111-1111-1111-1111-111111111111"' in calls[1][1]
    assert b'"trial_id"' not in calls[1][1]


def test_anthropic_gateway_runtime_uses_the_native_messages_endpoint() -> None:
    runtime = GatewayRuntime(
        key="sk-run-secret",
        base_url="https://gateway.test",
        protocol=GatewayProtocol.ANTHROPIC_COMPATIBLE,
    )

    assert runtime.as_env() == {
        "ANTHROPIC_API_KEY": "sk-run-secret",
        "ANTHROPIC_BASE_URL": "https://gateway.test",
    }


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


async def test_release_retries_secret_deletion_after_key_is_already_absent(
    tmp_path: Path,
) -> None:
    class TransientDeleteStore(LocalFileSecretStore):
        def __init__(self, root: Path) -> None:
            super().__init__(root)
            self.delete_calls = 0

        async def delete(self, ref: str) -> None:
            self.delete_calls += 1
            if self.delete_calls == 1:
                raise OSError("secret store unavailable")
            await super().delete(ref)

    revoke_calls = 0

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal revoke_calls
        if request.url.path == "/key/generate":
            return httpx.Response(
                200, json={"key": "sk-run-secret", "token_id": "hashed-token-id"}
            )
        revoke_calls += 1
        if revoke_calls == 1:
            return httpx.Response(200, json={"deleted_keys": ["hashed-token-id"]})
        return _missing_key_response()

    secrets = TransientDeleteStore(tmp_path / "secrets")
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
        with pytest.raises(OSError, match="secret store unavailable"):
            await lifecycle.release(route)
        await lifecycle.release(route)

    assert secrets.delete_calls == 2
    with pytest.raises(SecretNotFound):
        await secrets.get(route.secret_ref)


async def test_prepare_compensates_when_secret_storage_fails() -> None:
    calls: list[str] = []

    class RefusingSecrets:
        def reference_for(self, _scope: str) -> str:
            return "file:" + "0" * 32

        async def put_at(self, _ref: str, _secret: str) -> None:
            raise OSError("disk full")

        async def put(self, _secret: str) -> str:  # pragma: no cover
            raise AssertionError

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


async def test_byok_prepare_attempts_model_cleanup_when_key_cleanup_fails() -> None:
    calls: list[str] = []
    key_deletes = 0

    class RefusingSecrets:
        def reference_for(self, _scope: str) -> str:
            return "file:" + "0" * 32

        async def put_at(self, _ref: str, _secret: str) -> None:
            raise OSError("disk full")

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal key_deletes
        calls.append(request.url.path)
        if request.url.path == "/model/update":
            return httpx.Response(
                404,
                json={"error": {"message": "Authentication Error, model not found"}},
            )
        if request.url.path == "/key/generate":
            return httpx.Response(
                200, json={"key": "sk-run-secret", "token_id": "hashed-token-id"}
            )
        if request.url.path == "/key/delete":
            key_deletes += 1
            if key_deletes == 2:
                return httpx.Response(503, json={"error": {"message": "unavailable"}})
        return httpx.Response(200, json={"ok": True})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        lifecycle = LiteLlmRouteLifecycle(
            proxy=LiteLlmProxyClient(
                base_url="https://gateway.test", master_key="sk-master", http=http
            ),
            secrets=RefusingSecrets(),
        )
        with pytest.raises(Exception, match="503"):
            await lifecycle.prepare(_byok_request())

    assert calls[-2:] == ["/key/delete", "/model/delete"]


async def test_prepare_reuses_the_durable_job_scoped_secret_reference(
    tmp_path: Path,
) -> None:
    generated = iter(
        [
            {"key": "sk-first", "token_id": "first-token"},
            {"key": "sk-second", "token_id": "second-token"},
        ]
    )

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/key/generate":
            return httpx.Response(200, json=next(generated))
        return httpx.Response(200)

    secrets = LocalFileSecretStore(tmp_path / "secrets")
    request = GatewayRouteRequest(
        job_id=JOB_ID,
        user_id="contributor-7",
        model="openrouter/openai/gpt-4.1",
        max_budget_usd=2.5,
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        lifecycle = LiteLlmRouteLifecycle(
            proxy=LiteLlmProxyClient(
                base_url="https://gateway.test", master_key="sk-master", http=http
            ),
            secrets=secrets,
        )
        first = await lifecycle.prepare(request)
        second = await lifecycle.prepare(request)

    assert first.secret_ref == second.secret_ref == lifecycle.secret_ref(JOB_ID)
    assert await secrets.get(second.secret_ref) == "sk-second"
    material = [
        path
        for path in (tmp_path / "secrets").iterdir()
        if not path.name.startswith(".")
    ]
    assert material == [tmp_path / "secrets" / second.secret_ref.removeprefix("file:")]


def test_gateway_runtime_requires_complete_typed_inputs() -> None:
    with pytest.raises(ValueError, match="must be nonempty"):
        GatewayRuntime(key="", base_url="https://gateway.test")


@pytest.mark.parametrize("budget", [0.0, -1.0, math.nan, math.inf])
def test_gateway_route_request_requires_a_finite_positive_budget(budget: float) -> None:
    with pytest.raises(ValueError, match="finite and positive"):
        GatewayRouteRequest(
            job_id=JOB_ID,
            user_id="contributor-7",
            model="openrouter/openai/gpt-4.1",
            max_budget_usd=budget,
        )


@pytest.mark.parametrize(("field", "value"), [("user_id", ""), ("model", "")])
def test_gateway_route_request_requires_nonempty_identity(
    field: str, value: str
) -> None:
    values = {
        "user_id": "contributor-7",
        "model": "openrouter/openai/gpt-4.1",
    }
    values[field] = value

    with pytest.raises(ValueError, match="must be nonempty"):
        GatewayRouteRequest(
            job_id=JOB_ID,
            user_id=values["user_id"],
            model=values["model"],
            max_budget_usd=1.0,
        )


@pytest.mark.parametrize(
    ("field", "value"),
    [("gateway_id", ""), ("key_alias", ""), ("secret_ref", ""), ("token_id", "")],
)
def test_gateway_route_requires_complete_opaque_identity(
    field: str, value: str
) -> None:
    values = {
        "job_id": JOB_ID,
        "gateway_id": "https://gateway.test",
        "key_alias": f"ge-job-{JOB_ID}",
        "secret_ref": "file:" + "0" * 32,
        "token_id": "hashed-token-id",
    }
    values[field] = value

    with pytest.raises(ValueError, match="must be nonempty"):
        GatewayRoute(**values)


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
        harbor_job_config={
            "agents": [
                {
                    "name": "codex",
                    "model_name": (
                        "openai/openrouter/inclusionai/ling-3.0-flash-fin:free"
                    ),
                }
            ]
        },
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


def test_platform_gateway_owns_mixed_run_provenance() -> None:
    spec = JobSpec(
        job_id=JOB_ID,
        harbor_job_config={},
        gateway_runtime=GatewayRuntime(
            key="sk-platform-agent", base_url="https://gateway.test"
        ),
        judge_credential=env_for(
            CredentialProvider.OPENAI,
            CredentialKind.API_KEY,
            "sk-byo-judge",
        ),
    )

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
                    secret_ref=lifecycle._secret_ref_for(
                        "https://old-gateway.test", JOB_ID
                    ),
                )
            )

    assert requested_urls == []


async def test_release_uses_an_explicitly_retained_gateway_after_rotation(
    tmp_path: Path,
) -> None:
    requested_urls: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requested_urls.append(str(request.url))
        return httpx.Response(200)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        old_proxy = LiteLlmProxyClient(
            base_url="https://old-gateway.test", master_key="sk-master", http=http
        )
        lifecycle = LiteLlmRouteLifecycle(
            proxy=LiteLlmProxyClient(
                base_url="https://new-gateway.test", master_key="sk-master", http=http
            ),
            secrets=LocalFileSecretStore(tmp_path / "secrets"),
            retired_proxies=[old_proxy],
        )
        await lifecycle.release(
            GatewayRoute(
                job_id=JOB_ID,
                gateway_id=old_proxy.base_url,
                key_alias=f"ge-job-{JOB_ID}",
                token_id="old-token-id",
                secret_ref=lifecycle._secret_ref_for(old_proxy.base_url, JOB_ID),
            )
        )

    assert requested_urls == ["https://old-gateway.test/key/delete"]


@pytest.mark.parametrize(
    ("key_alias", "secret_ref"),
    [
        ("somebody-elses-key", "file:" + "0" * 32),
        (f"ge-job-{JOB_ID}", "file:" + "0" * 32),
    ],
)
async def test_release_refuses_corrupt_route_identity_before_external_io(
    tmp_path: Path, key_alias: str, secret_ref: str
) -> None:
    requested_urls: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requested_urls.append(str(request.url))
        return httpx.Response(200)

    secrets = LocalFileSecretStore(tmp_path / "secrets")
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        lifecycle = LiteLlmRouteLifecycle(
            proxy=LiteLlmProxyClient(
                base_url="https://gateway.test", master_key="sk-master", http=http
            ),
            secrets=secrets,
        )
        if key_alias != f"ge-job-{JOB_ID}":
            secret_ref = lifecycle.secret_ref(JOB_ID)
        with pytest.raises(ValueError, match="identity is invalid"):
            await lifecycle.release(
                GatewayRoute(
                    job_id=JOB_ID,
                    gateway_id=lifecycle.gateway_id,
                    key_alias=key_alias,
                    token_id="token-id",
                    secret_ref=secret_ref,
                )
            )

    assert requested_urls == []


async def test_runtime_refuses_corrupt_secret_identity_before_store_read(
    tmp_path: Path,
) -> None:
    lifecycle = LiteLlmRouteLifecycle(
        proxy=LiteLlmProxyClient(
            base_url="https://gateway.test", master_key="sk-master"
        ),
        secrets=LocalFileSecretStore(tmp_path / "secrets"),
    )

    with pytest.raises(ValueError, match="identity is invalid"):
        await lifecycle.runtime(
            GatewayRoute(
                job_id=JOB_ID,
                gateway_id=lifecycle.gateway_id,
                key_alias=f"ge-job-{JOB_ID}",
                token_id="token-id",
                secret_ref="file:" + "0" * 32,
            )
        )
