from __future__ import annotations

import json
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from uuid import UUID

import httpx
import pytest
from litellm_gateway_replies import key_list, missing_key
from pydantic import SecretStr

from ge_core.adapters.litellm_proxy import LiteLlmProxyClient
from ge_core.adapters.litellm_route_lifecycle import LiteLlmRouteLifecycle
from ge_core.adapters.local_runner import LocalHarborRunner
from ge_core.adapters.local_secrets import LocalFileSecretStore
from ge_core.models.credential import CredentialKind, CredentialProvider, env_for
from ge_core.models.market import CredentialSource
from ge_core.pinned_clis import UPDATE_OFF
from ge_core.ports.gateway_route import (
    GatewayProtocol,
    GatewayRoute,
    GatewayRouteRequest,
    GatewayRuntime,
    LoginModelRegistration,
)
from ge_core.ports.runner import JobSpec
from ge_core.ports.secrets import SecretNotFound

#: Every CLI's update switch; the runner gives the verifier all of them.
_JUDGE_SWITCHES = {
    **{k: v for env in UPDATE_OFF.values() for k, v in env.items()},
    "LITELLM_DROP_PARAMS": "true",
}

JOB_ID = UUID("11111111-1111-1111-1111-111111111111")


REAL_MODEL = "cheaperinference/gpt-4.1-nano"
LOGIN_ENTRY = "ge-own-22222222222222222222222222222222-0123456789ab"
KEY_ALIAS = f"ge-job-{JOB_ID}"


def _own_key_request() -> GatewayRouteRequest:
    """A run on the submitter's own key: the real model, served from their entry."""
    return GatewayRouteRequest(
        job_id=JOB_ID,
        user_id="user-a",
        model=REAL_MODEL,
        deployment_alias=LOGIN_ENTRY,
    )


def _login_registration() -> LoginModelRegistration:
    """One login's lasting entry for one model, with its key and prices."""
    return LoginModelRegistration(
        alias=LOGIN_ENTRY,
        upstream_model="openai/gpt-4.1-nano",
        api_base="https://api.cheaperinference.com/v1",
        api_key=SecretStr("ci-private-key"),
        input_cost_per_token=0.000000085,
        output_cost_per_token=0.00000034,
        cache_read_input_token_cost=0.00000001,
        cache_creation_input_token_cost=0.00000002,
    )


async def test_first_activation_mints_after_absent_alias_cleanup(
    tmp_path: Path,
) -> None:
    calls: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if request.url.path == "/key/list":
            return key_list(KEY_ALIAS)
        if request.url.path == "/key/delete":
            return missing_key()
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
            )
        )

    assert route.token_id == "hashed-token-id"
    assert calls == ["/key/list", "/key/generate"]


async def test_a_key_that_must_end_sooner_is_minted_for_that_long(
    tmp_path: Path,
) -> None:
    """The gateway ends it by itself, in whole seconds and never in none."""
    durations: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        """Note how long the key was asked for."""
        if request.url.path == "/key/list":
            return key_list(KEY_ALIAS)
        durations.append(json.loads(request.read())["duration"])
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
        for lifetime in (
            timedelta(minutes=90),
            timedelta(milliseconds=400),
            timedelta(milliseconds=-400),
            None,
        ):
            await lifecycle.prepare(
                GatewayRouteRequest(
                    job_id=JOB_ID,
                    user_id="contributor-7",
                    model="openrouter/openai/gpt-4.1",
                    lifetime=lifetime,
                )
            )

    assert durations == ["5400s", "1s", "1s", "16d"]


async def test_activation_deletes_a_key_a_dead_worker_left_before_minting(
    tmp_path: Path,
) -> None:
    """A key minted before its token was saved is found and deleted by alias."""
    left_behind = "9f" * 32
    calls: list[tuple[str, object]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        """Answer as a gateway still holding the earlier worker's key."""
        sent: object = (
            dict(request.url.params)
            if request.method == "GET"
            else json.loads(request.read())
        )
        calls.append((request.url.path, sent))
        if request.url.path == "/key/list":
            return key_list(KEY_ALIAS, left_behind)
        if request.url.path == "/key/delete":
            return httpx.Response(200, json={"deleted_keys": [left_behind]})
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
        await lifecycle.prepare(
            GatewayRouteRequest(
                job_id=JOB_ID,
                user_id="contributor-7",
                model="openrouter/openai/gpt-4.1",
            )
        )

    assert [path for path, _ in calls] == ["/key/list", "/key/delete", "/key/generate"]
    assert calls[0][1] == {
        "key_alias": KEY_ALIAS,
        "size": "100",
        "page": "1",
        "return_full_object": "true",
        "substring_matching": "false",
    }
    assert calls[1][1] == {"key_aliases": [KEY_ALIAS]}


async def test_job_route_persists_only_opaque_identity_and_materializes_runtime(
    tmp_path: Path,
) -> None:
    calls: list[tuple[str, object]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        calls.append((request.url.path, request.read()))
        if request.url.path == "/key/list":
            return key_list(KEY_ALIAS)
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
    assert [call[0] for call in calls] == ["/key/list", "/key/generate"]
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
        if request.url.path == "/key/list":
            return key_list(KEY_ALIAS)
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
            )
        )
        await lifecycle.release(route)

    assert calls == ["/key/list", "/key/generate", "/key/delete"]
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
        if request.url.path == "/key/list":
            return key_list(KEY_ALIAS)
        if request.url.path == "/key/generate":
            return httpx.Response(
                200, json={"key": "sk-run-secret", "token_id": "hashed-token-id"}
            )
        revoke_calls += 1
        if revoke_calls == 1:
            return httpx.Response(200, json={"deleted_keys": ["hashed-token-id"]})
        return missing_key()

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
            )
        )
        with pytest.raises(OSError, match="secret store unavailable"):
            await lifecycle.release(route)
        await lifecycle.release(route)

    assert secrets.delete_calls == 2
    with pytest.raises(SecretNotFound):
        await secrets.get(route.secret_ref)


async def test_releasing_a_released_route_again_is_harmless(tmp_path: Path) -> None:
    """A retried release after a full one finds the key and the secret gone."""
    revokes: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        """A gateway whose first key delete lands and whose later ones find it gone."""
        if request.url.path == "/key/list":
            return key_list(KEY_ALIAS)
        if request.url.path == "/key/generate":
            return httpx.Response(
                200, json={"key": "sk-run-secret", "token_id": "hashed-token-id"}
            )
        revokes.append(request.url.path)
        if len(revokes) == 1:
            return httpx.Response(200, json={"deleted_keys": ["hashed-token-id"]})
        return missing_key()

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
            )
        )
        await lifecycle.release(route)
        await lifecycle.release(route)

    assert revokes == ["/key/delete", "/key/delete"]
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
        if request.url.path == "/key/list":
            return key_list(KEY_ALIAS)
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
                )
            )

    assert calls == ["/key/list", "/key/generate", "/key/delete"]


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
        if request.url.path == "/key/list":
            return key_list(KEY_ALIAS)
        if request.url.path == "/key/generate":
            return httpx.Response(200, json=next(generated))
        return httpx.Response(200)

    secrets = LocalFileSecretStore(tmp_path / "secrets")
    request = GatewayRouteRequest(
        job_id=JOB_ID,
        user_id="contributor-7",
        model="openrouter/openai/gpt-4.1",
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
    assert verifier.env == {"OPENAI_API_KEY": "sk-byo-judge", **_JUDGE_SWITCHES}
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

    assert spec.credential_source is CredentialSource.OWNER_KEYS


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


async def test_own_key_activation_only_mints_a_key_that_maps_the_real_model(
    tmp_path: Path,
) -> None:
    """LiteLLM checks the resolved entry. Only this login's entry is allowed,
    and the CLI can still request its real model name."""
    calls: list[tuple[str, bytes]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        """Record the gateway call and answer as the proxy would."""
        calls.append((request.url.path, request.read()))
        if request.url.path == "/key/list":
            return key_list(KEY_ALIAS)
        if request.url.path == "/key/generate":
            return httpx.Response(
                200, json={"key": "sk-virtual", "token_id": "token-id"}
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
        route = await lifecycle.prepare(_own_key_request())
        runtime = await lifecycle.runtime(route)
        await lifecycle.release(route)

    assert [path for path, _ in calls] == [
        "/key/list",
        "/key/generate",
        "/key/delete",
    ]
    key_request = json.loads(calls[1][1])
    assert key_request["models"] == [LOGIN_ENTRY]
    assert key_request["aliases"] == {REAL_MODEL: LOGIN_ENTRY}
    assert runtime.key == "sk-virtual"
    with pytest.raises(SecretNotFound):
        await secrets.get(route.secret_ref)


async def test_a_shared_key_route_mints_a_key_with_no_mapping(tmp_path: Path) -> None:
    """A route with no login entry asks for its model directly."""
    bodies: list[bytes] = []

    def respond(request: httpx.Request) -> httpx.Response:
        """Record the gateway call and answer as the proxy would."""
        if request.url.path == "/key/list":
            return key_list(KEY_ALIAS)
        if request.url.path == "/key/generate":
            bodies.append(request.read())
            return httpx.Response(
                200, json={"key": "sk-run-secret", "token_id": "token-id"}
            )
        return httpx.Response(200)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        lifecycle = LiteLlmRouteLifecycle(
            proxy=LiteLlmProxyClient(
                base_url="https://gateway.test", master_key="sk-master", http=http
            ),
            secrets=LocalFileSecretStore(tmp_path / "secrets"),
        )
        await lifecycle.prepare(
            GatewayRouteRequest(
                job_id=JOB_ID,
                user_id="contributor-7",
                model="openrouter/openai/gpt-4.1",
            )
        )

    assert "aliases" not in json.loads(bodies[0])


async def test_registering_a_login_model_writes_one_entry_with_its_key(
    tmp_path: Path,
) -> None:
    """The entry is named by its housekeeping alias and carries the provider
    model, the login's key and its prices; no job key is involved."""
    calls: list[tuple[str, bytes]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        """Record the gateway call and answer as the proxy would."""
        calls.append((request.url.path, request.read()))
        if request.url.path == "/model/update":
            return httpx.Response(400, json={"error": {"message": "model not found"}})
        if request.url.path == "/model/info":
            return httpx.Response(200, json={"data": []})
        return httpx.Response(200, json={"ok": True})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        lifecycle = LiteLlmRouteLifecycle(
            proxy=LiteLlmProxyClient(
                base_url="https://gateway.test", master_key="sk-master", http=http
            ),
            secrets=LocalFileSecretStore(tmp_path / "secrets"),
        )
        await lifecycle.register_login_model(
            replace(_login_registration(), input_cost_per_request=0.01)
        )
        await lifecycle.forget_login_model(LOGIN_ENTRY)

    assert [path for path, _ in calls] == [
        "/model/update",
        "/model/info",
        "/model/new",
        "/model/delete",
    ]
    entry = json.loads(calls[2][1])
    assert entry["model_name"] == LOGIN_ENTRY
    assert entry["model_info"]["id"] == LOGIN_ENTRY
    assert entry["litellm_params"]["model"] == "openai/gpt-4.1-nano"
    assert entry["litellm_params"]["api_key"] == "ci-private-key"
    assert entry["litellm_params"]["cache_read_input_token_cost"] == 0.00000001
    assert entry["litellm_params"]["cache_creation_input_token_cost"] == 0.00000002
    assert entry["litellm_params"]["input_cost_per_request"] == 0.01
    assert json.loads(calls[3][1]) == {"id": LOGIN_ENTRY}


async def test_a_login_entry_that_needs_cache_markers_registers_them(
    tmp_path: Path,
) -> None:
    """A marked login entry carries LiteLLM's injection points; an unmarked one
    carries none, so the gateway leaves its requests as sent."""
    bodies: list[dict] = []

    def respond(request: httpx.Request) -> httpx.Response:
        """Record each write and answer as a gateway with no such entry yet."""
        if request.url.path == "/model/new":
            bodies.append(json.loads(request.read()))
        if request.url.path == "/model/update":
            return httpx.Response(400, json={"error": {"message": "model not found"}})
        if request.url.path == "/model/info":
            return httpx.Response(200, json={"data": []})
        return httpx.Response(200, json={"ok": True})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        lifecycle = LiteLlmRouteLifecycle(
            proxy=LiteLlmProxyClient(
                base_url="https://gateway.test", master_key="sk-master", http=http
            ),
            secrets=LocalFileSecretStore(tmp_path / "secrets"),
        )
        await lifecycle.register_login_model(
            replace(_login_registration(), cache_markers=True)
        )
        await lifecycle.register_login_model(_login_registration())

    assert bodies[0]["litellm_params"]["cache_control_injection_points"] == [
        {"location": "message", "role": "system"},
        {"location": "message", "index": -1},
    ]
    assert "cache_control_injection_points" not in bodies[1]["litellm_params"]


async def test_a_login_entry_carries_the_fields_its_provider_refuses(
    tmp_path: Path,
) -> None:
    """A provider's refused fields reach LiteLLM on its entry; others send none."""
    bodies: list[dict] = []

    def respond(request: httpx.Request) -> httpx.Response:
        """Record each write and answer as a gateway with no such entry yet."""
        if request.url.path == "/model/new":
            bodies.append(json.loads(request.read()))
        if request.url.path == "/model/update":
            return httpx.Response(400, json={"error": {"message": "model not found"}})
        if request.url.path == "/model/info":
            return httpx.Response(200, json={"data": []})
        return httpx.Response(200, json={"ok": True})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        lifecycle = LiteLlmRouteLifecycle(
            proxy=LiteLlmProxyClient(
                base_url="https://gateway.test", master_key="sk-master", http=http
            ),
            secrets=LocalFileSecretStore(tmp_path / "secrets"),
        )
        await lifecycle.register_login_model(
            replace(_login_registration(), drop_params=("response_format",))
        )
        await lifecycle.register_login_model(_login_registration())

    assert bodies[0]["litellm_params"]["additional_drop_params"] == ["response_format"]
    assert "additional_drop_params" not in bodies[1]["litellm_params"]


async def test_a_login_entry_keeps_system_only_points(tmp_path: Path) -> None:
    """Explicit system-only points are not widened to the default pair."""
    bodies: list[dict] = []

    def respond(request: httpx.Request) -> httpx.Response:
        """Record each write and answer as a gateway with no such entry yet."""
        if request.url.path == "/model/new":
            bodies.append(json.loads(request.read()))
        if request.url.path == "/model/update":
            return httpx.Response(400, json={"error": {"message": "model not found"}})
        if request.url.path == "/model/info":
            return httpx.Response(200, json={"data": []})
        return httpx.Response(200, json={"ok": True})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        lifecycle = LiteLlmRouteLifecycle(
            proxy=LiteLlmProxyClient(
                base_url="https://gateway.test", master_key="sk-master", http=http
            ),
            secrets=LocalFileSecretStore(tmp_path / "secrets"),
        )
        await lifecycle.register_login_model(
            replace(
                _login_registration(),
                cache_markers=True,
                cache_control_injection_points=(
                    {"location": "message", "role": "system"},
                ),
            )
        )

    assert bodies[0]["litellm_params"]["cache_control_injection_points"] == [
        {"location": "message", "role": "system"}
    ]


async def test_own_key_mint_failure_leaves_the_login_entry_alone(
    tmp_path: Path,
) -> None:
    """A failed key mint must not delete an entry other runs of the login use."""
    calls: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        """Record the gateway call and answer as the proxy would."""
        calls.append(request.url.path)
        if request.url.path == "/key/list":
            return key_list(KEY_ALIAS)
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
            await lifecycle.prepare(_own_key_request())

    assert not [path for path in calls if path.startswith("/model/")]


def test_a_route_entry_may_not_be_named_like_the_model() -> None:
    """The job's model is the real name; an entry that reuses it is a stale row."""
    with pytest.raises(ValueError, match="must differ from the model name"):
        GatewayRouteRequest(
            job_id=JOB_ID,
            user_id="user-a",
            model="ge-ci-11111111111111111111111111111111",
            deployment_alias="ge-ci-11111111111111111111111111111111",
        )


def test_a_login_registration_refuses_a_negative_price() -> None:
    """Prices feed the gateway's spend numbers, so they must be real numbers."""
    with pytest.raises(ValueError, match="finite and nonnegative"):
        LoginModelRegistration(
            alias=LOGIN_ENTRY,
            upstream_model="openai/gpt-4.1-nano",
            api_base="https://api.cheaperinference.com/v1",
            api_key=SecretStr("ci-private-key"),
            input_cost_per_token=-1.0,
            output_cost_per_token=0.0,
        )


@pytest.mark.parametrize(
    ("model", "deployment_alias", "aliases", "expected_models", "expected_aliases"),
    [
        (
            "openrouter/inclusionai/ling-3.0-flash-fin:free",
            None,
            {
                "ling-3.0-flash-fin:free": (
                    "openrouter/inclusionai/ling-3.0-flash-fin:free"
                )
            },
            ["openrouter/inclusionai/ling-3.0-flash-fin:free"],
            {
                "ling-3.0-flash-fin:free": (
                    "openrouter/inclusionai/ling-3.0-flash-fin:free"
                )
            },
        ),
        (
            REAL_MODEL,
            LOGIN_ENTRY,
            {"gpt-4.1-nano": LOGIN_ENTRY},
            [LOGIN_ENTRY],
            {REAL_MODEL: LOGIN_ENTRY, "gpt-4.1-nano": LOGIN_ENTRY},
        ),
    ],
)
async def test_prepare_forwards_team_short_model_alias_and_allowlist(
    tmp_path: Path,
    model: str,
    deployment_alias: str | None,
    aliases: dict[str, str],
    expected_models: list[str],
    expected_aliases: dict[str, str],
) -> None:
    """Team routes alias `short_model` onto the admitted model in `/key/generate`."""
    generate_payloads: list[dict[str, object]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        """Record `/key/generate` payloads and answer stub LiteLLM responses."""
        if request.url.path == "/key/list":
            return key_list(KEY_ALIAS)
        if request.url.path == "/key/generate":
            generate_payloads.append(json.loads(request.read()))
            return httpx.Response(
                200, json={"key": "sk-team-secret", "token_id": "tok-team-1"}
            )
        return httpx.Response(200, json={"ok": True})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        lifecycle = LiteLlmRouteLifecycle(
            proxy=LiteLlmProxyClient(
                base_url="https://gateway.test", master_key="sk-master", http=http
            ),
            secrets=LocalFileSecretStore(tmp_path / "secrets"),
        )
        await lifecycle.prepare(
            GatewayRouteRequest(
                job_id=JOB_ID,
                user_id="contributor-7",
                model=model,
                deployment_alias=deployment_alias,
                aliases=aliases,
            )
        )

    assert len(generate_payloads) == 1
    assert generate_payloads[0]["models"] == expected_models
    assert generate_payloads[0]["aliases"] == expected_aliases


@pytest.mark.parametrize(
    "reserved",
    ["all-proxy-models", "ALL-TEAM-MODELS", "no-default-models", "*"],
)
async def test_reserved_litellm_wildcards_are_rejected_as_route_aliases(
    reserved: str,
) -> None:
    """Reserved LiteLLM wildcard names cannot enter scoped virtual-key models."""
    with pytest.raises(ValueError, match="reserved LiteLLM wildcard"):
        GatewayRouteRequest(
            job_id=JOB_ID,
            user_id="contributor-7",
            model=f"self-hosted/{reserved}",
            aliases={reserved: f"self-hosted/{reserved}"},
        )
    proxy = LiteLlmProxyClient(base_url="https://gateway.test", master_key="sk-master")
    with pytest.raises(ValueError, match="reserved model"):
        await proxy.mint_scoped_key(
            alias=KEY_ALIAS,
            models=("self-hosted/model", reserved),
            max_budget_usd=None,
            duration="1h",
            metadata={"job_id": str(JOB_ID)},
        )
