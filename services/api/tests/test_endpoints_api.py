"""Self-hosted endpoints over HTTP: allocate, probe, register, revoke (144)."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from uuid import UUID

import httpx
import pytest
import sqlalchemy as sa
from pydantic import ValidationError

from ge_api.testing import as_user
from ge_core.adapters import self_hosted_probe
from ge_core.adapters.litellm_proxy import LiteLlmProxyClient
from ge_core.adapters.local_secrets import LocalFileSecretStore
from ge_core.adapters.self_hosted_probe import HttpResponse
from ge_core.config import RelaySettings
from ge_core.models.load_settings import over_copied_budget

LMSTUDIO_V1 = {
    "models": [
        {
            "type": "llm",
            "key": "qwen/qwen3.8-27b",
            "display_name": "Qwen 3.8 27B",
            "max_context_length": 40553,
            "loaded_instances": [{"id": "x"}],
            "capabilities": {"vision": False, "trained_for_tool_use": True},
        }
    ]
}
LLAMA_CPP_MODELS = {
    "data": [
        {
            "id": "unsloth/Qwen3.8-Flash-Next-GGUF",
            "meta": {
                "n_ctx": 128512,
                "n_ctx_train": 262144,
                "n_params": 176943899520,
                "size": 74527731200,
                "ftype": "IQ1_M - 1.75 bpw",
            },
        }
    ]
}
LLAMA_CPP_PROPS = {
    "model_path": "/Users/example/models/UD-IQ1_M/model.gguf",
    "model_alias": "unsloth/Qwen3.8-Flash-Next-GGUF",
    "modalities": {"vision": True, "video": True, "audio": False},
    "total_slots": 4,
    "build_info": "b10840-58670d128",
    "chat_template_caps": {
        "supports_tools": True,
        "supports_reasoning_effort": True,
    },
}
LLAMA_CPP_SLOTS = [
    {"id": slot, "n_ctx": 128512, "speculative": True, "is_processing": False}
    for slot in range(4)
]


PLUGIN = "plugin-secret-endpoints"


def _fake_ca(tmp_path: Path) -> Path:
    ca = tmp_path / "ca.pem"
    ca.write_text("-----BEGIN CERTIFICATE-----\nfake\n-----END CERTIFICATE-----\n")
    return ca


def _relay_identity(created: dict[str, Any]) -> tuple[str, str, int]:
    lines = created["connector"]["frpc_toml"].splitlines()
    token = next(line.split('"')[1] for line in lines if line.startswith("token = "))
    user = next(line.split('"')[1] for line in lines if line.startswith("user = "))
    return user, token, created["connector"]["assigned_port"]


def _proxy_op(op: str, user: str, token: str, **content: Any) -> dict[str, Any]:
    return {
        "version": "0.1.0",
        "op": op,
        "content": {
            "user": {"user": user, "metas": {"token": token}, "run_id": "r1"},
            **content,
        },
    }


class FakeServer:
    def __init__(self, routes: Mapping[tuple[str, str], tuple[int, Any]]) -> None:
        self.routes = dict(routes)
        self.calls: list[tuple[str, str, str]] = []

    async def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str],
        resolved_ip: str,
        server_hostname: str,
        json_body: Mapping[str, Any] | None = None,
    ) -> HttpResponse:
        origin, _, path = url.split("://", 1)[1].partition("/")
        self.calls.append((method, origin, f"/{path}"))
        status, body = self.routes.get((method, f"/{path}"), (404, {}))
        return HttpResponse(status, json.dumps(body).encode())


class FakeResolver:
    def __init__(self, mapping: Mapping[str, tuple[str, ...]]) -> None:
        self.mapping = dict(mapping)

    async def resolve(self, host: str) -> tuple[str, ...]:
        return self.mapping.get(host, (host,))


@pytest.fixture(autouse=True)
def relay_services(api_app, tmp_path):
    """Relay on, a temp secret store, and a mocked LiteLLM control plane."""
    seen: list[tuple[str, dict[str, Any]]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content or b"{}")
        seen.append((request.url.path, body))
        if request.url.path == "/model/update":
            return httpx.Response(
                400,
                json={
                    "error": {
                        "message": "Authentication Error, model not found",
                        "type": "auth_error",
                        "param": "None",
                        "code": "400",
                    }
                },
            )
        if request.url.path == "/model/delete":
            return httpx.Response(
                400,
                json={
                    "error": {
                        "message": "{'error': 'Model with id=x not found in db'}",
                        "type": "auth_error",
                        "param": "None",
                        "code": "400",
                    }
                },
            )
        if request.url.path == "/key/generate":
            return httpx.Response(200, json={"key": "sk-virtual", "token_id": "tok-1"})
        return httpx.Response(200, json={})

    http = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    proxy = LiteLlmProxyClient(
        base_url="http://localhost:4000", master_key="sk-master", http=http
    )
    services = api_app.state.services
    settings = services.settings.model_copy(
        update={
            "relay": RelaySettings(
                public_host="relay.example.com",
                port_range="23000-23001",
                plugin_token=PLUGIN,
                tls_ca_file=_fake_ca(tmp_path),
            )
        }
    )
    api_app.state.services = dataclasses.replace(
        services,
        settings=settings,
        secrets=LocalFileSecretStore(tmp_path / "secrets"),
        litellm_proxy=proxy,
    )
    api_app.state.endpoint_resolver = FakeResolver(
        {"models.example.com": ("203.0.113.9",), "evil.example.com": ("10.0.0.5",)}
    )
    api_app.state.endpoint_transport = FakeServer(
        {
            ("GET", "/api/v1/models"): (200, LMSTUDIO_V1),
            ("POST", "/v1/messages"): (400, {}),
        }
    )
    yield seen
    api_app.state.endpoint_transport = None
    api_app.state.endpoint_resolver = None


def test_a_pasted_upstream_key_loses_its_whitespace() -> None:
    """PR 1666: this key is sent as a bearer, so a pasted line break fails the call."""
    from ge_api.schemas import EndpointCreate, EndpointUpdate

    pasted = "\n  lm-studio-token\n-abcdef\r\n"

    created = EndpointCreate(access="relay", local_port=1234, upstream_api_key=pasted)
    assert created.upstream_api_key == "lm-studio-token-abcdef"
    assert EndpointUpdate(upstream_api_key=pasted).upstream_api_key == (
        "lm-studio-token-abcdef"
    )
    with pytest.raises(ValidationError):
        EndpointCreate(access="relay", local_port=1234, upstream_api_key=" \n ")


async def test_relay_endpoint_gets_the_next_port_and_a_one_time_connector(
    client: httpx.AsyncClient, users: dict[str, str]
) -> None:
    headers = as_user(users["contributor"])
    first = await client.post(
        "/settings/endpoints",
        json={"label": "desk", "access": "relay", "local_port": 1234},
        headers=headers,
    )
    assert first.status_code == 201, first.text
    payload = first.json()
    assert payload["endpoint"]["relay_port"] == 23000
    assert payload["endpoint"]["status"] == "pending"
    connector = payload["connector"]
    assert connector["assigned_port"] == 23000
    assert 'serverAddr = "relay.example.com"' in connector["frpc_toml"]
    assert "remotePort = 23000" in connector["frpc_toml"]
    token = next(
        line.split('"')[1]
        for line in connector["frpc_toml"].splitlines()
        if line.startswith("token = ")
    )

    second = await client.post(
        "/settings/endpoints",
        json={"access": "relay", "local_port": 11434},
        headers=headers,
    )
    assert second.json()["endpoint"]["relay_port"] == 23001

    third = await client.post(
        "/settings/endpoints",
        json={"access": "relay", "local_port": 8000},
        headers=headers,
    )
    assert third.status_code == 422 and "free relay port" in third.text

    listed = await client.get("/settings/endpoints", headers=headers)
    assert [row["relay_port"] for row in listed.json()] == [23000, 23001]
    assert token not in listed.text
    one = await client.get(
        f"/settings/endpoints/{payload['endpoint']['endpoint_id']}", headers=headers
    )
    assert token not in one.text and one.status_code == 200

    other = await client.get(
        f"/settings/endpoints/{payload['endpoint']['endpoint_id']}",
        headers=as_user(users["admin"]),
    )
    assert other.status_code == 403


async def test_public_url_policy_is_enforced_at_registration(
    client: httpx.AsyncClient, users: dict[str, str]
) -> None:
    headers = as_user(users["contributor"])
    for url in (
        "http://models.example.com",
        "https://192.168.1.4:1234",
        "https://localhost",
    ):
        refused = await client.post(
            "/settings/endpoints",
            json={"access": "public_url", "public_url": url},
            headers=headers,
        )
        assert refused.status_code == 422, url
    mixed = await client.post(
        "/settings/endpoints",
        json={
            "access": "public_url",
            "public_url": "https://x.example",
            "local_port": 1,
        },
        headers=headers,
    )
    assert mixed.status_code == 422
    accepted = await client.post(
        "/settings/endpoints",
        json={
            "access": "public_url",
            "public_url": "https://models.example.com/",
            "upstream_api_key": "lm-studio-token-abcdef",
        },
        headers=headers,
    )
    assert accepted.status_code == 201, accepted.text
    body = accepted.json()
    assert body["connector"] is None
    assert body["endpoint"]["public_url"] == "https://models.example.com"
    assert body["endpoint"]["has_upstream_key"] is True
    assert "lm-studio-token" not in accepted.text


async def test_public_llama_cpp_model_preserves_reproducibility_metadata(
    client: httpx.AsyncClient, users: dict[str, str], api_app
) -> None:
    api_app.state.endpoint_resolver = FakeResolver({"models.example.com": ("1.1.1.1",)})
    api_app.state.endpoint_transport = FakeServer(
        {
            ("GET", "/v1/models"): (200, LLAMA_CPP_MODELS),
            ("GET", "/props"): (200, LLAMA_CPP_PROPS),
            ("GET", "/slots"): (200, LLAMA_CPP_SLOTS),
        }
    )
    headers = as_user(users["contributor"])
    created = await client.post(
        "/settings/endpoints",
        json={
            "label": "Unsloth",
            "access": "public_url",
            "public_url": "https://models.example.com",
        },
        headers=headers,
    )
    endpoint_id = created.json()["endpoint"]["endpoint_id"]
    refreshed = await client.post(
        f"/settings/endpoints/{endpoint_id}/refresh", headers=headers
    )
    assert refreshed.status_code == 200, refreshed.text
    assert refreshed.json()["has_upstream_key"] is False
    assert refreshed.json()["models"], refreshed.text
    (model,) = refreshed.json()["models"]
    assert model["model_format"] == "gguf"
    assert model["quantization"] == "UD-IQ1_M"
    assert model["context_length"] == 128512
    assert model["training_context_length"] == 262144
    assert model["parameter_count"] == 176943899520
    assert model["size_bytes"] == 74527731200
    assert model["supports_vision"] is True
    assert model["supports_tools"] is True
    assert model["supports_reasoning"] is True
    assert model["parallel_slots"] == 4
    assert model["speculative_decoding"] is True
    assert model["server_build"] == "b10840-58670d128"
    assert "/Users/example" not in refreshed.text

    class Judge:
        async def post(self, url, *, headers, json_body):
            content = '{"verdict": "pass", "reason": "READY"}'
            return 200, json.dumps(
                {"choices": [{"message": {"content": content}}]}
            ).encode()

    api_app.state.judge_transport = Judge()
    certified = await client.post(
        f"/settings/endpoints/{endpoint_id}/models/{model['gateway_alias']}/certify-judge",
        headers=headers,
    )
    assert certified.json()["judge_certified"] is True

    # A transient failure of optional llama.cpp metadata must neither degrade
    # the exact UD quantization nor revoke a working judge certification.
    api_app.state.endpoint_transport.routes[("GET", "/props")] = (503, {})
    refreshed = await client.post(
        f"/settings/endpoints/{endpoint_id}/refresh", headers=headers
    )
    (model,) = refreshed.json()["models"]
    assert model["quantization"] == "UD-IQ1_M"
    assert model["parallel_slots"] == 4
    assert model["speculative_decoding"] is True
    assert model["judge_certified"] is True

    changed = json.loads(json.dumps(LLAMA_CPP_MODELS))
    changed["data"][0]["meta"]["ftype"] = "Q4_K_M - 4.8 bpw"
    api_app.state.endpoint_transport.routes[("GET", "/v1/models")] = (200, changed)
    refreshed = await client.post(
        f"/settings/endpoints/{endpoint_id}/refresh", headers=headers
    )
    (model,) = refreshed.json()["models"]
    assert model["quantization"] == "Q4_K_M"
    assert model["judge_certified"] is False


async def test_refresh_probes_registers_models_and_revoke_releases_everything(
    client: httpx.AsyncClient, users: dict[str, str], relay_services, api_app
) -> None:
    headers = as_user(users["contributor"])
    created = await client.post(
        "/settings/endpoints",
        json={"access": "relay", "local_port": 1234},
        headers=headers,
    )
    endpoint_id = created.json()["endpoint"]["endpoint_id"]

    refreshed = await client.post(
        f"/settings/endpoints/{endpoint_id}/refresh", headers=headers
    )
    assert refreshed.status_code == 200, refreshed.text
    body = refreshed.json()
    assert body["status"] == "connected"
    assert body["server_kind"] == "lmstudio"
    assert body["anthropic_dialect"] is True
    assert body["probe_reason"] is None
    (model,) = body["models"]
    assert model["model_id"] == "qwen/qwen3.8-27b"
    assert model["gateway_alias"].startswith(f"sh-{endpoint_id.replace('-', '')[:8]}-")
    assert model["harbor_model_name"] == f"openai/{model['gateway_alias']}"
    assert model["supports_tools"] is True and model["loaded"] is True
    assert model["judge_certified"] is False

    # The probe went to the relay's internal address, never a user URL.
    origins = {call[1] for call in api_app.state.endpoint_transport.calls}
    assert origins == {"127.0.0.1:23000"}

    registered = [body for path, body in relay_services if path == "/model/new"]
    assert len(registered) == 1
    params = registered[0]["litellm_params"]
    assert params["model"] == "openai/qwen/qwen3.8-27b"
    assert params["api_base"] == "http://127.0.0.1:23000/v1"
    assert params["drop_params"] is True and params["input_cost_per_token"] == 0.0
    assert registered[0]["model_info"]["ge_user_id"] == users["contributor"]

    # Judge certification runs the exact RewardKit-shaped call and records it.
    class Judge:
        async def post(self, url, *, headers, json_body):
            assert url == "http://localhost:4000/v1/chat/completions"
            assert headers["Authorization"] == "Bearer sk-virtual"
            assert json_body["model"] == model["gateway_alias"]
            content = '{"verdict": "pass", "reason": "READY"}'
            return 200, json.dumps(
                {"choices": [{"message": {"content": content}}]}
            ).encode()

    api_app.state.judge_transport = Judge()
    certified = await client.post(
        f"/settings/endpoints/{endpoint_id}/models/{model['gateway_alias']}/certify-judge",
        headers=headers,
    )
    assert certified.status_code == 200, certified.text
    assert certified.json()["judge_certified"] is True
    (key_request,) = [body for path, body in relay_services if path == "/key/generate"]
    assert key_request["models"] == [model["gateway_alias"]]
    assert key_request["max_budget"] == 0.01 and key_request["duration"] == "10m"
    assert any(path == "/key/delete" for path, _ in relay_services)

    revoked = await client.delete(f"/settings/endpoints/{endpoint_id}", headers=headers)
    assert revoked.status_code == 200
    assert revoked.json()["status"] == "revoked" and revoked.json()["models"] == []
    deletes = [body for path, body in relay_services if path == "/model/delete"]
    assert any(body.get("id") == model["gateway_alias"] for body in deletes)

    # The released port cools down for one heartbeat window (the tunnel may
    # still be up), so the next registration takes the other one.
    again = await client.post(
        "/settings/endpoints",
        json={"access": "relay", "local_port": 1234},
        headers=headers,
    )
    assert again.json()["endpoint"]["relay_port"] == 23001
    listed = await client.get("/settings/endpoints", headers=headers)
    assert [row["endpoint_id"] for row in listed.json()] == [
        again.json()["endpoint"]["endpoint_id"]
    ]
    stale = await client.post(
        f"/settings/endpoints/{endpoint_id}/refresh", headers=headers
    )
    assert stale.status_code == 409


async def test_public_hostname_resolving_privately_is_refused_at_fetch(
    client: httpx.AsyncClient, users: dict[str, str], api_app
) -> None:
    headers = as_user(users["contributor"])
    created = await client.post(
        "/settings/endpoints",
        json={"access": "public_url", "public_url": "https://evil.example.com"},
        headers=headers,
    )
    endpoint_id = created.json()["endpoint"]["endpoint_id"]
    refreshed = await client.post(
        f"/settings/endpoints/{endpoint_id}/refresh", headers=headers
    )
    assert refreshed.status_code == 200
    # A public server that could not be reached is disconnected, not waiting.
    assert refreshed.json()["status"] == "disconnected"
    assert refreshed.json()["probe_reason"] == "provider_unavailable"
    assert api_app.state.endpoint_transport.calls == []


async def test_a_changed_or_revived_model_must_be_certified_again(
    client: httpx.AsyncClient, users: dict[str, str], relay_services, api_app
) -> None:
    headers = as_user(users["contributor"])
    created = await client.post(
        "/settings/endpoints",
        json={"access": "relay", "local_port": 1234},
        headers=headers,
    )
    endpoint_id = created.json()["endpoint"]["endpoint_id"]
    refreshed = await client.post(
        f"/settings/endpoints/{endpoint_id}/refresh", headers=headers
    )
    (model,) = refreshed.json()["models"]
    alias = model["gateway_alias"]

    class Judge:
        async def post(self, url, *, headers, json_body):
            content = '{"verdict": "pass", "reason": "READY"}'
            return 200, json.dumps(
                {"choices": [{"message": {"content": content}}]}
            ).encode()

    api_app.state.judge_transport = Judge()
    certified = await client.post(
        f"/settings/endpoints/{endpoint_id}/models/{alias}/certify-judge",
        headers=headers,
    )
    assert certified.json()["judge_certified"] is True

    # Same key, same facts, only the load state moved: certification holds.
    routes = api_app.state.endpoint_transport.routes
    same = json.loads(json.dumps(LMSTUDIO_V1))
    same["models"][0]["loaded_instances"] = []
    routes[("GET", "/api/v1/models")] = (200, same)
    again = await client.post(
        f"/settings/endpoints/{endpoint_id}/refresh", headers=headers
    )
    assert again.json()["models"][0]["judge_certified"] is True

    # A different served model under the same key needs a new certification.
    changed = json.loads(json.dumps(LMSTUDIO_V1))
    changed["models"][0]["max_context_length"] = 8192
    routes[("GET", "/api/v1/models")] = (200, changed)
    again = await client.post(
        f"/settings/endpoints/{endpoint_id}/refresh", headers=headers
    )
    (row,) = again.json()["models"]
    assert row["judge_certified"] is False
    assert "certify again" in row["judge_certification_reason"]

    # Certify, let it disappear, let it come back: still not certified.
    await client.post(
        f"/settings/endpoints/{endpoint_id}/models/{alias}/certify-judge",
        headers=headers,
    )
    routes[("GET", "/api/v1/models")] = (200, {"models": []})
    gone = await client.post(
        f"/settings/endpoints/{endpoint_id}/refresh", headers=headers
    )
    assert gone.json()["models"] == []
    routes[("GET", "/api/v1/models")] = (200, changed)
    back = await client.post(
        f"/settings/endpoints/{endpoint_id}/refresh", headers=headers
    )
    (row,) = back.json()["models"]
    assert row["judge_certified"] is False


async def test_public_ipv6_literal_is_probed_at_its_own_address(
    client: httpx.AsyncClient, users: dict[str, str], api_app
) -> None:
    headers = as_user(users["contributor"])
    created = await client.post(
        "/settings/endpoints",
        json={"access": "public_url", "public_url": "https://[2606:4700::1111]:8443"},
        headers=headers,
    )
    assert created.status_code == 201, created.text
    endpoint_id = created.json()["endpoint"]["endpoint_id"]
    refreshed = await client.post(
        f"/settings/endpoints/{endpoint_id}/refresh", headers=headers
    )
    assert refreshed.status_code == 200, refreshed.text
    assert refreshed.json()["server_kind"] == "lmstudio"
    origins = {call[1] for call in api_app.state.endpoint_transport.calls}
    assert origins == {"[2606:4700::1111]:8443"}


async def test_a_user_holds_a_bounded_endpoint_inventory(
    client: httpx.AsyncClient, users: dict[str, str]
) -> None:
    from ge_api.services.endpoints import MAX_LIVE_ENDPOINTS

    headers = as_user(users["contributor"])
    for index in range(MAX_LIVE_ENDPOINTS):
        created = await client.post(
            "/settings/endpoints",
            json={
                "access": "public_url",
                "public_url": f"https://m{index}.example.net",
            },
            headers=headers,
        )
        assert created.status_code == 201, created.text
    over = await client.post(
        "/settings/endpoints",
        json={"access": "public_url", "public_url": "https://one-too-many.example.net"},
        headers=headers,
    )
    assert over.status_code == 422 and "live endpoints" in over.text


async def test_a_gateway_refusal_mid_refresh_keeps_registered_rows(
    client: httpx.AsyncClient, users: dict[str, str], api_app
) -> None:
    headers = as_user(users["contributor"])
    two = json.loads(json.dumps(LMSTUDIO_V1))
    # The refused model sorts first, so the sibling after it must still register.
    two["models"].append({"type": "llm", "key": "alpha", "display_name": "Alpha"})
    api_app.state.endpoint_transport.routes[("GET", "/api/v1/models")] = (200, two)
    registered: list[str] = []

    def flaky(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content or b"{}")
        if request.url.path == "/model/update":
            return httpx.Response(
                400,
                json={"error": {"message": "Authentication Error, model not found"}},
            )
        if request.url.path == "/model/new":
            if body["model_name"].endswith("-alpha"):
                return httpx.Response(500, json={"error": "db"})
            registered.append(body["model_name"])
        return httpx.Response(200, json={})

    services = api_app.state.services
    api_app.state.services = dataclasses.replace(
        services,
        litellm_proxy=LiteLlmProxyClient(
            base_url="http://localhost:4000",
            master_key="sk-master",
            http=httpx.AsyncClient(transport=httpx.MockTransport(flaky)),
        ),
    )
    try:
        created = await client.post(
            "/settings/endpoints",
            json={"access": "relay", "local_port": 1234},
            headers=headers,
        )
        endpoint_id = created.json()["endpoint"]["endpoint_id"]
        refused = await client.post(
            f"/settings/endpoints/{endpoint_id}/refresh", headers=headers
        )
        assert refused.status_code == 409
        # The owner reads the model's own name, never the internal gateway alias.
        assert "Alpha" in refused.json()["detail"]
        assert "sh-" not in refused.json()["detail"]
        listed = await client.get(f"/settings/endpoints/{endpoint_id}", headers=headers)
        # The deployment that did register has its row; the refused one does not.
        assert [m["gateway_alias"] for m in listed.json()["models"]] == registered
        assert registered and registered[0].endswith("-qwen-qwen3.8-27b")
    finally:
        api_app.state.services = services


async def test_a_refused_registration_logs_the_gateways_reason(
    client: httpx.AsyncClient,
    users: dict[str, str],
    api_app,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A model the gateway refuses is named in the log with the gateway's own reason."""
    headers = as_user(users["contributor"])

    def broken(request: httpx.Request) -> httpx.Response:
        """Fail every registration with the gateway's own error text."""
        if request.url.path in ("/model/update", "/model/new"):
            return httpx.Response(
                500, json={"error": {"message": "database is locked"}}
            )
        return httpx.Response(200, json={})

    services = api_app.state.services
    api_app.state.services = dataclasses.replace(
        services,
        litellm_proxy=LiteLlmProxyClient(
            base_url="http://localhost:4000",
            master_key="sk-master",
            http=httpx.AsyncClient(transport=httpx.MockTransport(broken)),
        ),
    )
    try:
        created = await client.post(
            "/settings/endpoints",
            json={"access": "relay", "local_port": 1234},
            headers=headers,
        )
        endpoint_id = created.json()["endpoint"]["endpoint_id"]
        with caplog.at_level(logging.WARNING, logger="ge_api.services.endpoints"):
            refused = await client.post(
                f"/settings/endpoints/{endpoint_id}/refresh", headers=headers
            )
        assert refused.status_code == 409
        lines = [r.getMessage() for r in caplog.records if "refused" in r.getMessage()]
        assert any(
            "qwen3.8-27b" in line
            and "database is locked" in line
            and "HTTP 500" in line
            for line in lines
        ), lines
    finally:
        api_app.state.services = services


async def test_concurrent_registrations_respect_the_cap(
    api_app, isolated_engine
) -> None:
    import asyncio

    from sqlalchemy.ext.asyncio import async_sessionmaker

    from ge_api.services.endpoints import (
        MAX_LIVE_ENDPOINTS,
        EndpointRefused,
        create_endpoint,
    )
    from ge_core.models.self_hosted import EndpointAccess

    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    services = api_app.state.services
    async with factory() as setup, setup.begin():
        from ge_api.db.tables import User
        from ge_core.ports.identity import Role

        setup.add(User(user_id="racer", role=Role.CONTRIBUTOR, display_name="Racer"))

    async def register(index: int):
        async with factory() as session, session.begin():
            try:
                await create_endpoint(
                    session,
                    services.secrets,
                    services.settings,
                    user_id="racer",
                    label=f"c{index}",
                    access=EndpointAccess.PUBLIC_URL,
                    local_port=None,
                    public_url=f"https://c{index}.example.net",
                    upstream_api_key=None,
                )
                return True
            except EndpointRefused:
                return False

    results = await asyncio.gather(
        *(register(i) for i in range(MAX_LIVE_ENDPOINTS + 6))
    )
    assert results.count(True) == MAX_LIVE_ENDPOINTS


async def test_a_failed_gateway_delete_is_retried_until_the_deployment_is_gone(
    client: httpx.AsyncClient, users: dict[str, str], relay_services, api_app
) -> None:
    headers = as_user(users["contributor"])
    two = json.loads(json.dumps(LMSTUDIO_V1))
    two["models"].append({"type": "llm", "key": "zeta", "display_name": "Zeta"})
    api_app.state.endpoint_transport.routes[("GET", "/api/v1/models")] = (200, two)
    created = await client.post(
        "/settings/endpoints",
        json={"access": "relay", "local_port": 1234},
        headers=headers,
    )
    endpoint_id = created.json()["endpoint"]["endpoint_id"]
    first = await client.post(
        f"/settings/endpoints/{endpoint_id}/refresh", headers=headers
    )
    zeta = next(m for m in first.json()["models"] if m["model_id"] == "zeta")

    def failing(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/model/delete":
            return httpx.Response(500, json={"error": "db"})
        return httpx.Response(200, json={})

    services = api_app.state.services
    api_app.state.services = dataclasses.replace(
        services,
        litellm_proxy=LiteLlmProxyClient(
            base_url="http://localhost:4000",
            master_key="sk-master",
            http=httpx.AsyncClient(transport=httpx.MockTransport(failing)),
        ),
    )
    api_app.state.endpoint_transport.routes[("GET", "/api/v1/models")] = (
        200,
        LMSTUDIO_V1,
    )
    second = await client.post(
        f"/settings/endpoints/{endpoint_id}/refresh", headers=headers
    )
    assert second.status_code == 200, second.text
    assert "zeta" not in {m["model_id"] for m in second.json()["models"]}

    api_app.state.services = services
    revoked = await client.delete(f"/settings/endpoints/{endpoint_id}", headers=headers)
    assert revoked.status_code == 200, revoked.text
    # The gateway that failed earlier is asked again for the unlisted model.
    assert ("/model/delete", {"id": zeta["gateway_alias"]}) in relay_services


async def test_a_revoked_endpoint_refuses_refresh_and_certification(
    client: httpx.AsyncClient, users: dict[str, str]
) -> None:
    headers = as_user(users["contributor"])
    created = await client.post(
        "/settings/endpoints",
        json={"access": "relay", "local_port": 1234},
        headers=headers,
    )
    endpoint_id = created.json()["endpoint"]["endpoint_id"]
    refreshed = await client.post(
        f"/settings/endpoints/{endpoint_id}/refresh", headers=headers
    )
    alias = refreshed.json()["models"][0]["gateway_alias"]
    assert (
        await client.delete(f"/settings/endpoints/{endpoint_id}", headers=headers)
    ).status_code == 200
    again = await client.post(
        f"/settings/endpoints/{endpoint_id}/refresh", headers=headers
    )
    assert again.status_code == 409 and "revoked" in again.text
    certify = await client.post(
        f"/settings/endpoints/{endpoint_id}/models/{alias}/certify-judge",
        headers=headers,
    )
    assert certify.status_code == 409 and "revoked" in certify.text


async def test_edit_changes_label_without_probing(
    client: httpx.AsyncClient, users: dict[str, str], relay_services, api_app
) -> None:
    headers = as_user(users["contributor"])
    api_app.state.endpoint_resolver = FakeResolver({"models.example.com": ("1.1.1.1",)})
    created = await client.post(
        "/settings/endpoints",
        json={
            "access": "public_url",
            "public_url": "https://models.example.com",
            "label": "before",
        },
        headers=headers,
    )
    endpoint_id = created.json()["endpoint"]["endpoint_id"]
    refreshed = await client.post(
        f"/settings/endpoints/{endpoint_id}/refresh", headers=headers
    )
    assert refreshed.status_code == 200, refreshed.text
    before_probe_at = refreshed.json()["last_probe_at"]
    assert before_probe_at is not None
    calls_before = len(api_app.state.endpoint_transport.calls)

    patched = await client.patch(
        f"/settings/endpoints/{endpoint_id}", json={"label": "after"}, headers=headers
    )
    assert patched.status_code == 200, patched.text
    body = patched.json()
    assert body["label"] == "after"
    assert body["last_probe_at"] == before_probe_at
    assert len(api_app.state.endpoint_transport.calls) == calls_before


async def test_edit_public_url_reprobes_and_reregisters_deployments(
    client: httpx.AsyncClient, users: dict[str, str], relay_services, api_app
) -> None:
    headers = as_user(users["contributor"])
    api_app.state.endpoint_resolver = FakeResolver(
        {
            "models.example.com": ("1.1.1.1",),
            "models2.example.com": ("8.8.8.8",),
        }
    )
    created = await client.post(
        "/settings/endpoints",
        json={"access": "public_url", "public_url": "https://models.example.com"},
        headers=headers,
    )
    endpoint_id = created.json()["endpoint"]["endpoint_id"]
    first = await client.post(
        f"/settings/endpoints/{endpoint_id}/refresh", headers=headers
    )
    assert first.status_code == 200, first.text
    alias = first.json()["models"][0]["gateway_alias"]
    before = [
        body for path, body in relay_services if path in ("/model/new", "/model/update")
    ]
    assert before[-1]["litellm_params"]["api_base"] == "https://models.example.com/v1"

    edited = await client.patch(
        f"/settings/endpoints/{endpoint_id}",
        json={"public_url": "https://models2.example.com"},
        headers=headers,
    )
    assert edited.status_code == 200, edited.text
    body = edited.json()
    assert body["public_url"] == "https://models2.example.com"
    assert body["last_probe_at"] is not None
    (model,) = body["models"]
    assert model["gateway_alias"] == alias

    after = [
        body for path, body in relay_services if path in ("/model/new", "/model/update")
    ]
    assert after[-1]["litellm_params"]["api_base"] == "https://models2.example.com/v1"


async def test_edit_token_replaces_and_destroys_the_old_material(
    client: httpx.AsyncClient, users: dict[str, str], relay_services, tmp_path
) -> None:
    headers = as_user(users["contributor"])
    created = await client.post(
        "/settings/endpoints",
        json={
            "access": "public_url",
            "public_url": "https://models.example.com",
            "upstream_api_key": "lm-studio-token-abcdef",
        },
        headers=headers,
    )
    endpoint_id = created.json()["endpoint"]["endpoint_id"]
    assert created.json()["endpoint"]["has_upstream_key"] is True
    assert _stored_secret_files(tmp_path) == 1

    replaced = await client.patch(
        f"/settings/endpoints/{endpoint_id}",
        json={"upstream_api_key": "lm-studio-token-zyxwvu"},
        headers=headers,
    )
    assert replaced.status_code == 200, replaced.text
    assert replaced.json()["has_upstream_key"] is True
    assert "lm-studio-token-zyxwvu" not in replaced.text
    assert _stored_secret_files(tmp_path) == 1

    cleared = await client.patch(
        f"/settings/endpoints/{endpoint_id}",
        json={"upstream_api_key": None},
        headers=headers,
    )
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["has_upstream_key"] is False
    assert _stored_secret_files(tmp_path) == 0


async def test_edit_refuses_relay_url_revoked_row_and_empty_body(
    client: httpx.AsyncClient, users: dict[str, str], relay_services
) -> None:
    headers = as_user(users["contributor"])
    relay = await client.post(
        "/settings/endpoints",
        json={"access": "relay", "local_port": 1234},
        headers=headers,
    )
    relay_id = relay.json()["endpoint"]["endpoint_id"]
    relay_refused = await client.patch(
        f"/settings/endpoints/{relay_id}",
        json={"public_url": "https://models.example.com"},
        headers=headers,
    )
    assert relay_refused.status_code == 409 and "public URL" in relay_refused.text

    public = await client.post(
        "/settings/endpoints",
        json={"access": "public_url", "public_url": "https://models.example.com"},
        headers=headers,
    )
    public_id = public.json()["endpoint"]["endpoint_id"]
    assert (
        await client.delete(f"/settings/endpoints/{public_id}", headers=headers)
    ).status_code == 200
    revoked_refused = await client.patch(
        f"/settings/endpoints/{public_id}", json={"label": "renamed"}, headers=headers
    )
    assert revoked_refused.status_code == 409 and "revoked" in revoked_refused.text

    empty_body = await client.patch(
        f"/settings/endpoints/{relay_id}", json={}, headers=headers
    )
    assert empty_body.status_code == 422


async def test_edit_with_a_failing_probe_keeps_the_edit(
    client: httpx.AsyncClient, users: dict[str, str], relay_services, api_app
) -> None:
    headers = as_user(users["contributor"])
    api_app.state.endpoint_resolver = FakeResolver(
        {
            "models.example.com": ("1.1.1.1",),
            "bad.example.com": ("9.9.9.9",),
        }
    )
    created = await client.post(
        "/settings/endpoints",
        json={"access": "public_url", "public_url": "https://models.example.com"},
        headers=headers,
    )
    endpoint_id = created.json()["endpoint"]["endpoint_id"]
    await client.post(f"/settings/endpoints/{endpoint_id}/refresh", headers=headers)

    api_app.state.endpoint_transport = FakeServer({})
    edited = await client.patch(
        f"/settings/endpoints/{endpoint_id}",
        json={"public_url": "https://bad.example.com"},
        headers=headers,
    )
    assert edited.status_code == 200, edited.text
    body = edited.json()
    assert body["public_url"] == "https://bad.example.com"
    assert body["last_probe_at"] is None
    assert body["probe_reason"] is not None


async def test_edit_refusal_persists_nothing(
    client: httpx.AsyncClient, users: dict[str, str], relay_services
) -> None:
    headers = as_user(users["contributor"])
    created = await client.post(
        "/settings/endpoints",
        json={"access": "public_url", "public_url": "https://models.example.com"},
        headers=headers,
    )
    endpoint_id = created.json()["endpoint"]["endpoint_id"]
    before_probe_at = created.json()["endpoint"]["last_probe_at"]

    refused = await client.patch(
        f"/settings/endpoints/{endpoint_id}",
        json={"public_url": "https://new.example.com", "upstream_api_key": "bad"},
        headers=headers,
    )
    assert refused.status_code == 409, refused.text

    again = await client.get(f"/settings/endpoints/{endpoint_id}", headers=headers)
    assert again.json()["public_url"] == "https://models.example.com"
    assert again.json()["last_probe_at"] == before_probe_at
    updates = [body for path, body in relay_services if path == "/model/update"]
    assert updates == []


async def test_a_failed_reprobe_after_an_edit_detaches_stale_deployments(
    client: httpx.AsyncClient, users: dict[str, str], relay_services, api_app
) -> None:
    headers = as_user(users["contributor"])
    api_app.state.endpoint_resolver = FakeResolver({"models.example.com": ("1.1.1.1",)})
    created = await client.post(
        "/settings/endpoints",
        json={
            "access": "public_url",
            "public_url": "https://models.example.com",
            "upstream_api_key": "lm-studio-token-abcdef",
        },
        headers=headers,
    )
    endpoint_id = created.json()["endpoint"]["endpoint_id"]
    first = await client.post(
        f"/settings/endpoints/{endpoint_id}/refresh", headers=headers
    )
    assert first.status_code == 200, first.text
    (model,) = first.json()["models"]
    alias = model["gateway_alias"]
    registered = [
        body for path, body in relay_services if path in ("/model/new", "/model/update")
    ]
    assert registered, "expected the model to have been registered once"

    api_app.state.endpoint_transport = FakeServer(
        {("GET", "/api/v1/models"): (401, {})}
    )
    edited = await client.patch(
        f"/settings/endpoints/{endpoint_id}",
        json={"upstream_api_key": "lm-studio-token-zyxwvu"},
        headers=headers,
    )
    assert edited.status_code == 200, edited.text
    assert edited.json()["probe_reason"] is not None
    deletes = [body for path, body in relay_services if path == "/model/delete"]
    assert any(body.get("id") == alias for body in deletes)


async def test_refresh_reads_the_routing_fields_committed_by_a_newer_edit(
    isolated_engine,
) -> None:
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from ge_api.db.tables import ModelEndpoint, User
    from ge_api.services.endpoints import _lock
    from ge_core.models.self_hosted import EndpointAccess, EndpointStatus
    from ge_core.ports.identity import Role

    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as setup, setup.begin():
        setup.add(User(user_id="editor", role=Role.CONTRIBUTOR, display_name="Editor"))
        await setup.flush()
        endpoint = ModelEndpoint(
            user_id="editor",
            label="before",
            access=EndpointAccess.PUBLIC_URL,
            public_url="https://old.example.com",
            status=EndpointStatus.PENDING,
        )
        setup.add(endpoint)

    async with factory() as session_a, session_a.begin():
        held = await session_a.get(ModelEndpoint, endpoint.endpoint_id)
        async with factory() as session_b, session_b.begin():
            newer = await session_b.get(ModelEndpoint, endpoint.endpoint_id)
            newer.public_url = "https://new.example.com"
        await _lock(session_a, held)
        assert held.public_url == "https://new.example.com"


def _proxy_answering(api_app, respond):
    """Swap the fake LiteLLM control plane; returns the services to restore."""
    services = api_app.state.services
    api_app.state.services = dataclasses.replace(
        services,
        litellm_proxy=LiteLlmProxyClient(
            base_url="http://localhost:4000",
            master_key="sk-master",
            http=httpx.AsyncClient(transport=httpx.MockTransport(respond)),
        ),
    )
    return services


async def _registered_studio_alias(client, api_app, headers) -> tuple[str, str]:
    api_app.state.endpoint_resolver = FakeResolver({"models.example.com": ("1.1.1.1",)})
    created = await client.post(
        "/settings/endpoints",
        json={
            "access": "public_url",
            "public_url": "https://models.example.com",
            "upstream_api_key": "lm-studio-token-abcdef",
        },
        headers=headers,
    )
    endpoint_id = created.json()["endpoint"]["endpoint_id"]
    first = await client.post(
        f"/settings/endpoints/{endpoint_id}/refresh", headers=headers
    )
    assert first.status_code == 200, first.text
    (model,) = first.json()["models"]
    return endpoint_id, model["gateway_alias"]


async def test_a_refused_re_registration_after_an_edit_detaches_the_old_deployment(
    client: httpx.AsyncClient, users: dict[str, str], api_app
) -> None:
    """PR 401 r2: the probe passes but the gateway refuses the new api_base."""
    headers = as_user(users["contributor"])
    endpoint_id, alias = await _registered_studio_alias(client, api_app, headers)
    deleted: list[str] = []

    def refusing(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content or b"{}")
        if request.url.path in ("/model/update", "/model/new"):
            return httpx.Response(500, json={"error": "db"})
        if request.url.path == "/model/delete":
            deleted.append(body["id"])
        return httpx.Response(200, json={})

    api_app.state.endpoint_resolver = FakeResolver(
        {"models.example.com": ("1.1.1.1",), "moved.example.com": ("1.1.1.2",)}
    )
    services = _proxy_answering(api_app, refusing)
    try:
        edited = await client.patch(
            f"/settings/endpoints/{endpoint_id}",
            json={"public_url": "https://moved.example.com"},
            headers=headers,
        )
    finally:
        api_app.state.services = services
    assert edited.status_code == 200, edited.text
    assert edited.json()["public_url"] == "https://moved.example.com"
    assert edited.json()["probe_reason"] is None, "the probe itself succeeded"
    assert deleted == [alias]


async def test_a_failed_detach_after_an_edit_is_retried_by_the_sweep(
    client: httpx.AsyncClient, users: dict[str, str], api_app
) -> None:
    """PR 401 r2: the sweep covered revoked endpoints only, never an edited one."""
    headers = as_user(users["contributor"])
    endpoint_id, alias = await _registered_studio_alias(client, api_app, headers)

    def delete_down(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/model/delete":
            return httpx.Response(500, json={"error": "db"})
        return httpx.Response(200, json={})

    api_app.state.endpoint_transport = FakeServer(
        {("GET", "/api/v1/models"): (401, {})}
    )
    services = _proxy_answering(api_app, delete_down)
    try:
        edited = await client.patch(
            f"/settings/endpoints/{endpoint_id}",
            json={"upstream_api_key": "lm-studio-token-zyxwvu"},
            headers=headers,
        )
        assert edited.status_code == 200, edited.text
    finally:
        api_app.state.services = services

    deleted: list[str] = []

    def delete_up(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content or b"{}")
        if request.url.path == "/model/delete":
            deleted.append(body["id"])
        return httpx.Response(200, json={})

    services = _proxy_answering(api_app, delete_up)
    try:
        # The user's next mutation runs the sweep.
        again = await client.post(
            "/settings/endpoints",
            json={"access": "public_url", "public_url": "https://other.example.com"},
            headers=headers,
        )
        assert again.status_code == 201, again.text
    finally:
        api_app.state.services = services
    assert alias in deleted


async def test_a_whitespace_only_label_is_refused_on_edit(
    client: httpx.AsyncClient, users: dict[str, str]
) -> None:
    """PR 401 r2: min_length=1 let "   " through and persisted a blank label."""
    headers = as_user(users["contributor"])
    created = await client.post(
        "/settings/endpoints",
        json={
            "access": "public_url",
            "public_url": "https://models.example.com",
            "label": "Studio",
        },
        headers=headers,
    )
    endpoint_id = created.json()["endpoint"]["endpoint_id"]
    refused = await client.patch(
        f"/settings/endpoints/{endpoint_id}", json={"label": "   "}, headers=headers
    )
    assert refused.status_code == 409, refused.text
    again = await client.get(f"/settings/endpoints/{endpoint_id}", headers=headers)
    assert again.json()["label"] == "Studio"
    trimmed = await client.patch(
        f"/settings/endpoints/{endpoint_id}", json={"label": "  Mac  "}, headers=headers
    )
    assert trimmed.status_code == 200 and trimmed.json()["label"] == "Mac"


async def test_an_explicit_null_label_is_rejected(
    client: httpx.AsyncClient, users: dict[str, str]
) -> None:
    """PR 401 r3: `label: null` must not be a silent no-op 200."""
    headers = as_user(users["contributor"])
    created = await client.post(
        "/settings/endpoints",
        json={"access": "public_url", "public_url": "https://models.example.com"},
        headers=headers,
    )
    endpoint_id = created.json()["endpoint"]["endpoint_id"]
    refused = await client.patch(
        f"/settings/endpoints/{endpoint_id}", json={"label": None}, headers=headers
    )
    assert refused.status_code == 422, refused.text


async def test_an_edit_that_changes_no_routing_does_not_reprobe(
    client: httpx.AsyncClient, users: dict[str, str], api_app
) -> None:
    """PR 401 r3: clearing an absent token or re-sending the same URL keeps the
    dated catalog; a needless probe could disconnect a working endpoint."""
    headers = as_user(users["contributor"])
    api_app.state.endpoint_resolver = FakeResolver({"models.example.com": ("1.1.1.1",)})
    created = await client.post(
        "/settings/endpoints",
        json={"access": "public_url", "public_url": "https://models.example.com"},
        headers=headers,
    )
    endpoint_id = created.json()["endpoint"]["endpoint_id"]
    probed = await client.post(
        f"/settings/endpoints/{endpoint_id}/refresh", headers=headers
    )
    dated = probed.json()["last_probe_at"]
    assert dated is not None

    cleared = await client.patch(
        f"/settings/endpoints/{endpoint_id}",
        json={"upstream_api_key": None},
        headers=headers,
    )
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["last_probe_at"] == dated
    same_url = await client.patch(
        f"/settings/endpoints/{endpoint_id}",
        json={"public_url": "https://models.example.com/"},
        headers=headers,
    )
    assert same_url.status_code == 200, same_url.text
    assert same_url.json()["last_probe_at"] == dated


async def test_a_superseded_edit_is_detected_before_it_cleans_up(
    isolated_engine,
) -> None:
    """PR 401 r3: an older PATCH must not detach what a newer PATCH installed."""
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from ge_api.db.tables import ModelEndpoint, User
    from ge_api.services.endpoints import edit_still_current, routing_snapshot
    from ge_core.models.self_hosted import EndpointAccess, EndpointStatus
    from ge_core.ports.identity import Role

    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as setup, setup.begin():
        setup.add(User(user_id="editor", role=Role.CONTRIBUTOR, display_name="Editor"))
        await setup.flush()
        endpoint = ModelEndpoint(
            user_id="editor",
            label="before",
            access=EndpointAccess.PUBLIC_URL,
            public_url="https://old.example.com",
            status=EndpointStatus.PENDING,
        )
        setup.add(endpoint)

    async with factory() as older, older.begin():
        held = await older.get(ModelEndpoint, endpoint.endpoint_id)
        snapshot = routing_snapshot(held)
        assert await edit_still_current(older, held, snapshot)
        async with factory() as newer, newer.begin():
            row = await newer.get(ModelEndpoint, endpoint.endpoint_id)
            row.public_url = "https://new.example.com"
        assert not await edit_still_current(older, held, snapshot)


async def test_the_detach_sweep_rechecks_a_row_under_the_endpoint_lock(
    client: httpx.AsyncClient, users: dict[str, str], api_app, monkeypatch
) -> None:
    """PR 401 r3: a refresh that re-registered the alias between the sweep's
    select and its delete must win; the sweep locks and rechecks first."""
    from ge_api.services import endpoints as svc

    headers = as_user(users["contributor"])
    endpoint_id, alias = await _registered_studio_alias(client, api_app, headers)

    def delete_down(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/model/delete":
            return httpx.Response(500, json={"error": "db"})
        return httpx.Response(200, json={})

    api_app.state.endpoint_transport = FakeServer(
        {("GET", "/api/v1/models"): (401, {})}
    )
    services = _proxy_answering(api_app, delete_down)
    try:
        edited = await client.patch(
            f"/settings/endpoints/{endpoint_id}",
            json={"upstream_api_key": "lm-studio-token-zyxwvu"},
            headers=headers,
        )
        assert edited.status_code == 200, edited.text
    finally:
        api_app.state.services = services

    real_lock = svc._lock  # noqa: SLF001

    async def lock_then_reregister(session, endpoint):
        # A concurrent refresh re-registered the alias while the sweep waited.
        await real_lock(session, endpoint)
        for model in endpoint.models:
            if model.gateway_alias == alias:
                model.disappeared_at = None
                model.gateway_detached_at = None
        await session.flush()

    monkeypatch.setattr(svc, "_lock", lock_then_reregister)
    deleted: list[str] = []

    def delete_up(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content or b"{}")
        if request.url.path == "/model/delete":
            deleted.append(body["id"])
        return httpx.Response(200, json={})

    services = _proxy_answering(api_app, delete_up)
    try:
        again = await client.post(
            "/settings/endpoints",
            json={"access": "public_url", "public_url": "https://other.example.com"},
            headers=headers,
        )
        assert again.status_code == 201, again.text
    finally:
        api_app.state.services = services
    assert alias not in deleted


async def test_a_route_change_revokes_the_judge_certification(
    client: httpx.AsyncClient, users: dict[str, str], api_app
) -> None:
    """PR 401 security review: a new URL or token is a different server; a judge
    certified against the old route must not keep grading through the new one."""
    headers = as_user(users["contributor"])
    endpoint_id, alias = await _registered_studio_alias(client, api_app, headers)

    class Judge:
        async def post(self, url, *, headers, json_body):
            content = '{"verdict": "pass", "reason": "READY"}'
            return 200, json.dumps(
                {"choices": [{"message": {"content": content}}]}
            ).encode()

    api_app.state.judge_transport = Judge()
    certified = await client.post(
        f"/settings/endpoints/{endpoint_id}/models/{alias}/certify-judge",
        headers=headers,
    )
    assert certified.json()["judge_certified"] is True

    api_app.state.endpoint_resolver = FakeResolver(
        {"models.example.com": ("1.1.1.1",), "moved.example.com": ("1.1.1.2",)}
    )
    moved = await client.patch(
        f"/settings/endpoints/{endpoint_id}",
        json={"public_url": "https://moved.example.com"},
        headers=headers,
    )
    assert moved.status_code == 200, moved.text
    (row,) = [m for m in moved.json()["models"] if m["gateway_alias"] == alias]
    assert row["judge_certified"] is False
    assert "route changed" in row["judge_certification_reason"]


async def test_a_gguf_quantization_cannot_be_declared_on_a_known_non_gguf_model(
    client: httpx.AsyncClient, users: dict[str, str], api_app
) -> None:
    """PR 400 review r2: a GGUF token on an MLX row would forge a build fact."""
    api_app.state.endpoint_resolver = FakeResolver({"models.example.com": ("1.1.1.1",)})
    api_app.state.endpoint_transport = FakeServer(
        {
            ("GET", "/v1/status"): (200, UNSLOTH_STUDIO_STATUS_IDLE),
            ("GET", "/v1/models"): (200, {"data": [UNSLOTH_STUDIO_MLX_MODEL]}),
            ("POST", "/v1/messages"): (400, {}),
        }
    )
    headers = as_user(users["contributor"])
    created = await client.post(
        "/settings/endpoints",
        json={"access": "public_url", "public_url": "https://models.example.com"},
        headers=headers,
    )
    endpoint_id = created.json()["endpoint"]["endpoint_id"]
    refreshed = await client.post(
        f"/settings/endpoints/{endpoint_id}/refresh", headers=headers
    )
    (model,) = refreshed.json()["models"]
    refused = await client.patch(
        f"/settings/endpoints/{endpoint_id}/models/{model['gateway_alias']}",
        json={"declared_quantization": "Q4_K_M"},
        headers=headers,
    )
    assert refused.status_code == 409, refused.text
    assert "not a GGUF model" in refused.json()["detail"]
    listed = await client.get(f"/settings/endpoints/{endpoint_id}", headers=headers)
    (kept,) = listed.json()["models"]
    assert kept["quantization"] is None and kept["quantization_source"] is None


def test_an_explicit_non_gguf_format_beats_a_gguf_hint_in_the_model_id() -> None:
    """PR 400 r3: the probe's format is the fact; the id is only a hint."""
    from ge_api.db.tables import EndpointModel
    from ge_api.services.endpoints import gguf_format

    row = EndpointModel(
        endpoint_id=UUID("1a2b3c4d-0000-4000-8000-000000000001"),
        model_id="team/Qwen3-GGUF-Reupload",
        display_name="x",
        gateway_alias="sh-1a2b3c4d-team-qwen3-gguf-reupload-00000000",
        model_format="safetensors",
    )
    assert gguf_format(row) is False
    row.model_format = None
    assert gguf_format(row) is True
    row.model_format = "gguf"
    row.model_id = "team/Qwen3-MLX-4bit"
    assert gguf_format(row) is True


UNSLOTH_STUDIO_MLX_MODEL = {
    "id": "lmstudio-community/Qwen3.8-27B-MLX-4bit",
    "object": "model",
    "owned_by": "unsloth-studio",
    "loaded": False,
    "quant": None,
    "display_name": "Qwen3.8-27B-MLX-4bit",
}


UNSLOTH_STUDIO_STATUS_IDLE = {
    "active_model": None,
    "model_identifier": None,
    "loaded": [],
    "is_gguf": False,
    "gguf_variant": None,
    "llama_cpp_installed_tag": "b10909",
}


UNSLOTH_STUDIO_MODELS = {
    "data": [
        {
            "id": "unsloth/Qwen3.8-Flash-Next-GGUF",
            "object": "model",
            "owned_by": "unsloth-studio",
            "loaded": False,
            "quant": "UD-IQ1_M",
            "display_name": "Qwen3.8-Flash-Next-GGUF",
        },
        {
            "id": "lmstudio-community/Muse-Glimmer-30B-GGUF",
            "object": "model",
            "owned_by": "unsloth-studio",
            "loaded": False,
            "display_name": "Muse-Glimmer-30B-GGUF",
        },
        {
            "id": "openai/whisper-base",
            "object": "model",
            "owned_by": "unsloth-studio",
            "task": "automatic-speech-recognition",
            "loaded": False,
        },
    ]
}


async def test_a_studio_endpoint_reads_quant_and_a_declaration_fills_the_rest(
    client: httpx.AsyncClient, users: dict[str, str], api_app, session
) -> None:
    from ge_api.services.endpoints import endpoint_catalog

    async def offered() -> set[str]:
        catalog = await endpoint_catalog(session, user_id=users["contributor"])
        return {model.provider_model_id for model in catalog.models}

    api_app.state.endpoint_resolver = FakeResolver({"models.example.com": ("1.1.1.1",)})
    api_app.state.endpoint_transport = FakeServer(
        {
            ("GET", "/v1/status"): (200, UNSLOTH_STUDIO_STATUS_IDLE),
            ("GET", "/version"): (200, {"version": "0.1"}),
            ("GET", "/v1/models"): (200, UNSLOTH_STUDIO_MODELS),
            ("POST", "/v1/messages"): (400, {}),
        }
    )
    headers = as_user(users["contributor"])
    created = await client.post(
        "/settings/endpoints",
        json={
            "label": "Unsloth Studio",
            "access": "public_url",
            "public_url": "https://models.example.com",
            "upstream_api_key": "sk-unsloth-" + "0" * 32,
        },
        headers=headers,
    )
    endpoint_id = created.json()["endpoint"]["endpoint_id"]
    refreshed = await client.post(
        f"/settings/endpoints/{endpoint_id}/refresh", headers=headers
    )
    assert refreshed.status_code == 200, refreshed.text
    body = refreshed.json()
    assert body["server_kind"] == "unsloth_studio"
    by_id = {model["model_id"]: model for model in body["models"]}
    # Speech models cannot chat and are not registered.
    assert set(by_id) == {
        "unsloth/Qwen3.8-Flash-Next-GGUF",
        "lmstudio-community/Muse-Glimmer-30B-GGUF",
    }
    described = by_id["unsloth/Qwen3.8-Flash-Next-GGUF"]
    assert described["quantization"] == "UD-IQ1_M"
    assert described["quantization_source"] == "probed"
    assert described["loaded"] is False
    bare = by_id["lmstudio-community/Muse-Glimmer-30B-GGUF"]
    assert bare["quantization"] is None and bare["quantization_source"] is None

    # A bare GGUF row is not offered for runs until its quantization is known.
    assert described["gateway_alias"] in await offered()
    assert bare["gateway_alias"] not in await offered()

    alias = bare["gateway_alias"]
    refused = await client.patch(
        f"/settings/endpoints/{endpoint_id}/models/{alias}",
        json={"declared_quantization": "4bit"},
        headers=headers,
    )
    assert refused.status_code == 409
    assert "not a recognized GGUF quantization" in refused.json()["detail"]

    declared = await client.patch(
        f"/settings/endpoints/{endpoint_id}/models/{alias}",
        json={"declared_quantization": "q4_k_m"},
        headers=headers,
    )
    assert declared.status_code == 200, declared.text
    assert declared.json()["quantization"] == "Q4_K_M"
    assert declared.json()["declared_quantization"] == "Q4_K_M"
    assert declared.json()["quantization_source"] == "declared"
    assert alias in await offered()

    # A later probe that still says nothing keeps the declaration.
    refreshed = await client.post(
        f"/settings/endpoints/{endpoint_id}/refresh", headers=headers
    )
    bare_id = "lmstudio-community/Muse-Glimmer-30B-GGUF"
    kept = next(m for m in refreshed.json()["models"] if m["model_id"] == bare_id)
    assert (
        kept["quantization"] == "Q4_K_M" and kept["quantization_source"] == "declared"
    )
    # The next refresh names the declared build in the alias.
    assert kept["gateway_alias"] == f"{alias}-q4-k-m"

    # A probe that does describe the build wins over the declaration.
    described_now = json.loads(json.dumps(UNSLOTH_STUDIO_MODELS))
    described_now["data"][1]["quant"] = "Q5_K_M"
    api_app.state.endpoint_transport.routes[("GET", "/v1/models")] = (
        200,
        described_now,
    )
    refreshed = await client.post(
        f"/settings/endpoints/{endpoint_id}/refresh", headers=headers
    )
    probed = next(m for m in refreshed.json()["models"] if m["model_id"] == bare_id)
    assert (
        probed["quantization"] == "Q5_K_M" and probed["quantization_source"] == "probed"
    )
    assert probed["gateway_alias"] == f"{alias}-q5-k-m"
    alias = probed["gateway_alias"]

    # Another user cannot declare on this endpoint; an unknown alias is 404.
    foreign = await client.patch(
        f"/settings/endpoints/{endpoint_id}/models/{alias}",
        json={"declared_quantization": "Q4_K_M"},
        headers=as_user(users["admin"]),
    )
    assert foreign.status_code == 403
    missing = await client.patch(
        f"/settings/endpoints/{endpoint_id}/models/sh-00000000-nope",
        json={"declared_quantization": "Q4_K_M"},
        headers=headers,
    )
    assert missing.status_code == 404

    cleared = await client.patch(
        f"/settings/endpoints/{endpoint_id}/models/{alias}",
        json={"declared_quantization": None},
        headers=headers,
    )
    assert cleared.status_code == 200
    assert cleared.json()["declared_quantization"] is None
    assert cleared.json()["quantization"] == "Q5_K_M"


async def test_a_changed_declaration_revokes_the_judge_certification(
    client: httpx.AsyncClient, users: dict[str, str], api_app
) -> None:
    api_app.state.endpoint_resolver = FakeResolver({"models.example.com": ("1.1.1.1",)})
    bare_only = {"data": [UNSLOTH_STUDIO_MODELS["data"][1]]}
    api_app.state.endpoint_transport = FakeServer(
        {
            ("GET", "/v1/status"): (200, UNSLOTH_STUDIO_STATUS_IDLE),
            ("GET", "/v1/models"): (200, bare_only),
            ("POST", "/v1/messages"): (400, {}),
        }
    )
    headers = as_user(users["contributor"])
    created = await client.post(
        "/settings/endpoints",
        json={"access": "public_url", "public_url": "https://models.example.com"},
        headers=headers,
    )
    endpoint_id = created.json()["endpoint"]["endpoint_id"]
    refreshed = await client.post(
        f"/settings/endpoints/{endpoint_id}/refresh", headers=headers
    )
    (model,) = refreshed.json()["models"]
    alias = model["gateway_alias"]
    await client.patch(
        f"/settings/endpoints/{endpoint_id}/models/{alias}",
        json={"declared_quantization": "Q4_K_M"},
        headers=headers,
    )

    class Judge:
        async def post(self, url, *, headers, json_body):
            content = '{"verdict": "pass", "reason": "READY"}'
            return 200, json.dumps(
                {"choices": [{"message": {"content": content}}]}
            ).encode()

    api_app.state.judge_transport = Judge()
    certified = await client.post(
        f"/settings/endpoints/{endpoint_id}/models/{alias}/certify-judge",
        headers=headers,
    )
    assert certified.json()["judge_certified"] is True

    same = await client.patch(
        f"/settings/endpoints/{endpoint_id}/models/{alias}",
        json={"declared_quantization": "Q4_K_M"},
        headers=headers,
    )
    assert same.json()["judge_certified"] is True
    changed = await client.patch(
        f"/settings/endpoints/{endpoint_id}/models/{alias}",
        json={"declared_quantization": "Q8_0"},
        headers=headers,
    )
    assert changed.json()["judge_certified"] is False
    assert "certify again" in changed.json()["judge_certification_reason"]


async def test_declaring_a_quantization_requires_an_explicit_value(
    client: httpx.AsyncClient, users: dict[str, str], api_app
) -> None:
    """PR 400 review: an omitted field must never clear a declaration."""
    api_app.state.endpoint_resolver = FakeResolver({"models.example.com": ("1.1.1.1",)})
    api_app.state.endpoint_transport = FakeServer(
        {
            ("GET", "/v1/status"): (200, UNSLOTH_STUDIO_STATUS_IDLE),
            ("GET", "/v1/models"): (200, {"data": [UNSLOTH_STUDIO_MODELS["data"][1]]}),
            ("POST", "/v1/messages"): (400, {}),
        }
    )
    headers = as_user(users["contributor"])
    created = await client.post(
        "/settings/endpoints",
        json={"access": "public_url", "public_url": "https://models.example.com"},
        headers=headers,
    )
    endpoint_id = created.json()["endpoint"]["endpoint_id"]
    refreshed = await client.post(
        f"/settings/endpoints/{endpoint_id}/refresh", headers=headers
    )
    (model,) = refreshed.json()["models"]
    alias = model["gateway_alias"]
    declared = await client.patch(
        f"/settings/endpoints/{endpoint_id}/models/{alias}",
        json={"declared_quantization": "Q4_K_M"},
        headers=headers,
    )
    assert declared.json()["quantization"] == "Q4_K_M"

    omitted = await client.patch(
        f"/settings/endpoints/{endpoint_id}/models/{alias}", json={}, headers=headers
    )
    assert omitted.status_code == 422
    listed = await client.get(f"/settings/endpoints/{endpoint_id}", headers=headers)
    (kept,) = listed.json()["models"]
    assert (
        kept["quantization"] == "Q4_K_M" and kept["quantization_source"] == "declared"
    )


async def test_a_label_only_edit_never_probes_an_undated_endpoint(
    client: httpx.AsyncClient, users: dict[str, str], api_app
) -> None:
    """PR 401 r4: a never-probed endpoint has no probe date, which must not read
    as a routing change; a label edit stays metadata-only."""
    headers = as_user(users["contributor"])
    api_app.state.endpoint_resolver = FakeResolver({"models.example.com": ("1.1.1.1",)})
    created = await client.post(
        "/settings/endpoints",
        json={"access": "public_url", "public_url": "https://models.example.com"},
        headers=headers,
    )
    endpoint_id = created.json()["endpoint"]["endpoint_id"]
    assert created.json()["endpoint"]["last_probe_at"] is None
    calls_before = len(api_app.state.endpoint_transport.calls)

    renamed = await client.patch(
        f"/settings/endpoints/{endpoint_id}", json={"label": "Studio"}, headers=headers
    )
    assert renamed.status_code == 200, renamed.text
    assert renamed.json()["status"] == "pending"
    assert renamed.json()["models"] == []
    assert len(api_app.state.endpoint_transport.calls) == calls_before


async def test_a_superseded_reprobe_mutates_nothing(isolated_engine, api_app) -> None:
    """PR 401 r5: the older edit's redundant probe must not clear the probe date or
    disconnect the endpoint a newer edit already refreshed."""
    from datetime import UTC, datetime

    from sqlalchemy.ext.asyncio import async_sessionmaker

    from ge_api.db.tables import ModelEndpoint, User
    from ge_api.services.endpoints import (
        EditSuperseded,
        refresh_endpoint,
        routing_snapshot,
    )
    from ge_core.models.self_hosted import EndpointAccess, EndpointStatus
    from ge_core.ports.identity import Role

    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    dated = datetime(2026, 9, 15, 20, tzinfo=UTC)
    async with factory() as setup, setup.begin():
        setup.add(User(user_id="editor", role=Role.CONTRIBUTOR, display_name="Editor"))
        await setup.flush()
        endpoint = ModelEndpoint(
            user_id="editor",
            label="before",
            access=EndpointAccess.PUBLIC_URL,
            public_url="https://old.example.com",
            status=EndpointStatus.CONNECTED,
            last_probe_at=dated,
        )
        setup.add(endpoint)

    async with factory() as older, older.begin():
        held = await older.get(ModelEndpoint, endpoint.endpoint_id)
        installed = routing_snapshot(held)
        async with factory() as newer, newer.begin():
            row = await newer.get(ModelEndpoint, endpoint.endpoint_id)
            row.public_url = "https://new.example.com"
        with pytest.raises(EditSuperseded):
            await refresh_endpoint(
                older,
                api_app.state.services.secrets,
                api_app.state.services.settings,
                None,
                held,
                transport=FakeServer({("GET", "/api/v1/models"): (500, {})}),
                resolver=FakeResolver({"new.example.com": ("1.1.1.2",)}),
                expected_routing=installed,
            )
        assert held.last_probe_at == dated
        assert held.status is EndpointStatus.CONNECTED


async def test_endpoint_and_judge_catalogs_are_private_reads(
    client: httpx.AsyncClient, users: dict[str, str]
) -> None:
    headers = as_user(users["contributor"])
    listed = await client.get("/settings/endpoints", headers=headers)
    judges = await client.get("/judges/models", headers=headers)
    assert listed.headers["cache-control"] == "private, no-store"
    assert judges.headers["cache-control"] == "private, no-store"


async def test_gateway_work_never_blocks_a_relay_heartbeat(isolated_engine) -> None:
    import asyncio
    from datetime import UTC, datetime

    from sqlalchemy.ext.asyncio import async_sessionmaker

    from ge_api.db.tables import ModelEndpoint, User
    from ge_api.services.endpoints import _lock
    from ge_core.models.self_hosted import EndpointAccess, EndpointStatus
    from ge_core.ports.identity import Role

    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as setup, setup.begin():
        setup.add(User(user_id="beat", role=Role.CONTRIBUTOR, display_name="Beat"))
        await setup.flush()
        endpoint = ModelEndpoint(
            user_id="beat",
            label="beat",
            access=EndpointAccess.RELAY,
            connector_secret_ref="file:beat",
            status=EndpointStatus.PENDING,
        )
        setup.add(endpoint)
    async with factory() as working, working.begin():
        held = await working.get(ModelEndpoint, endpoint.endpoint_id)
        await _lock(working, held)
        # A heartbeat from the plugin commits while the gateway work is held.
        async with factory() as beat, beat.begin():
            row = await beat.get(ModelEndpoint, endpoint.endpoint_id)
            row.last_seen_at = datetime.now(UTC)
            await asyncio.wait_for(beat.flush(), timeout=5)


class _TransitionDuringProbe(FakeServer):
    """Answers the probe only after a relay transition has committed."""

    def __init__(self, routes, client: httpx.AsyncClient, op: dict[str, Any]) -> None:
        super().__init__(routes)
        self.client = client
        self.op = op
        self.fired = False

    async def request(self, method, url, **kwargs):
        if not self.fired:
            self.fired = True
            answered = await self.client.post(f"/relay/plugin/{PLUGIN}", json=self.op)
            assert answered.json()["reject"] is False, answered.text
        return await super().request(method, url, **kwargs)


@pytest.mark.parametrize("ordering", ["close-during-success", "open-during-failure"])
async def test_a_relay_transition_during_a_refresh_is_never_overwritten(
    client: httpx.AsyncClient, users: dict[str, str], api_app, ordering: str
) -> None:
    headers = as_user(users["contributor"])
    created = await client.post(
        "/settings/endpoints",
        json={"access": "relay", "local_port": 1234},
        headers=headers,
    )
    endpoint_id = created.json()["endpoint"]["endpoint_id"]
    user, token, port = _relay_identity(created.json())
    connect = _proxy_op(
        "NewProxy",
        user,
        token,
        proxy_type="tcp",
        remote_port=port,
        proxy_name=f"{user}.models",
    )
    close = _proxy_op("CloseProxy", user, token, proxy_name=f"{user}.models")
    plugin = f"/relay/plugin/{PLUGIN}"
    if ordering == "close-during-success":
        assert (await client.post(plugin, json=connect)).json()["reject"] is False
        routes = {("GET", "/api/v1/models"): (200, LMSTUDIO_V1)}
        during, expected = close, "disconnected"
    else:
        assert (await client.post(plugin, json=connect)).json()["reject"] is False
        assert (await client.post(plugin, json=close)).json()["reject"] is False
        routes = {("GET", "/api/v1/models"): (500, {})}
        during, expected = connect, "connected"
    api_app.state.endpoint_transport = _TransitionDuringProbe(routes, client, during)
    refreshed = await client.post(
        f"/settings/endpoints/{endpoint_id}/refresh", headers=headers
    )
    assert refreshed.status_code == 200, refreshed.text
    assert refreshed.json()["status"] == expected
    listed = await client.get(f"/settings/endpoints/{endpoint_id}", headers=headers)
    assert listed.json()["status"] == expected


async def test_a_failed_probe_under_a_live_heartbeat_unpublishes_the_catalog(
    client: httpx.AsyncClient, users: dict[str, str], api_app, session
) -> None:
    from ge_api.services.endpoints import owned_alias_facts

    headers = as_user(users["contributor"])
    created = await client.post(
        "/settings/endpoints",
        json={"access": "relay", "local_port": 1234},
        headers=headers,
    )
    endpoint_id = created.json()["endpoint"]["endpoint_id"]
    user, token, port = _relay_identity(created.json())
    connect = _proxy_op(
        "NewProxy",
        user,
        token,
        proxy_type="tcp",
        remote_port=port,
        proxy_name=f"{user}.models",
    )
    plugin = f"/relay/plugin/{PLUGIN}"
    assert (await client.post(plugin, json=connect)).json()["reject"] is False
    api_app.state.endpoint_transport = FakeServer(
        {("GET", "/api/v1/models"): (200, LMSTUDIO_V1)}
    )
    good = await client.post(
        f"/settings/endpoints/{endpoint_id}/refresh", headers=headers
    )
    assert good.status_code == 200 and good.json()["last_probe_at"] is not None
    alias = good.json()["models"][0]["gateway_alias"]
    assert alias in await owned_alias_facts(
        session, user_id=users["contributor"], aliases=[alias]
    )

    # The server stops answering while the connector keeps heartbeating.
    ping = _proxy_op("Ping", user, token)
    api_app.state.endpoint_transport = _TransitionDuringProbe(
        {("GET", "/api/v1/models"): (500, {})}, client, ping
    )
    failed = await client.post(
        f"/settings/endpoints/{endpoint_id}/refresh", headers=headers
    )
    assert failed.status_code == 200, failed.text
    assert failed.json()["status"] == "connected"
    assert failed.json()["last_probe_at"] is None
    assert failed.json()["models"], "the catalog is kept for reconciliation"
    assert (
        await owned_alias_facts(session, user_id=users["contributor"], aliases=[alias])
        == {}
    )


async def test_the_connector_bundle_carries_the_relay_ca_to_pin(
    client: httpx.AsyncClient, users: dict[str, str], api_app
) -> None:
    headers = as_user(users["contributor"])
    created = await client.post(
        "/settings/endpoints",
        json={"access": "relay", "local_port": 1234},
        headers=headers,
    )
    assert created.status_code == 201, created.text
    connector = created.json()["connector"]
    assert connector["ca_file_name"] == "ge-relay-ca.pem"
    assert "BEGIN CERTIFICATE" in connector["ca_pem"]
    assert 'transport.tls.trustedCaFile = "ge-relay-ca.pem"' in connector["frpc_toml"]
    assert 'transport.tls.serverName = "relay.example.com"' in connector["frpc_toml"]

    services = api_app.state.services
    settings = services.settings.model_copy(
        update={
            "relay": services.settings.relay.model_copy(update={"tls_ca_file": None})
        }
    )
    api_app.state.services = dataclasses.replace(services, settings=settings)
    try:
        refused = await client.post(
            "/settings/endpoints",
            json={"access": "relay", "local_port": 1235},
            headers=headers,
        )
        assert refused.status_code == 422 and "TLS CA" in refused.text
    finally:
        api_app.state.services = services


async def test_a_released_relay_port_cools_down_before_reuse(
    client: httpx.AsyncClient, users: dict[str, str], session
) -> None:
    from datetime import UTC, datetime, timedelta

    import sqlalchemy as sa

    from ge_api.db.tables.endpoints import RelaySlot

    headers = as_user(users["contributor"])

    async def register(local_port: int) -> httpx.Response:
        return await client.post(
            "/settings/endpoints",
            json={"access": "relay", "local_port": local_port},
            headers=headers,
        )

    first = await register(1234)
    assert first.status_code == 201, first.text
    port = first.json()["connector"]["assigned_port"]
    endpoint_id = first.json()["endpoint"]["endpoint_id"]
    revoked = await client.delete(f"/settings/endpoints/{endpoint_id}", headers=headers)
    assert revoked.status_code == 200
    # The tunnel may still be up for one heartbeat window: the port is skipped.
    second = await register(1235)
    assert (
        second.status_code == 201
        and second.json()["connector"]["assigned_port"] != port
    )
    third = await register(1236)
    assert third.status_code == 422 and "cooling down" in third.text

    await session.execute(
        sa.update(RelaySlot)
        .where(RelaySlot.port == port)
        .values(released_at=datetime.now(UTC) - timedelta(minutes=4))
    )
    await session.commit()
    fourth = await register(1236)
    assert fourth.status_code == 201, fourth.text
    assert fourth.json()["connector"]["assigned_port"] == port


async def test_revocation_proceeds_when_the_gateway_is_unreachable(
    client: httpx.AsyncClient, users: dict[str, str], api_app, session, relay_services
) -> None:
    import sqlalchemy as sa

    from ge_api.db.tables import EndpointModel

    headers = as_user(users["contributor"])
    created = await client.post(
        "/settings/endpoints",
        json={"access": "relay", "local_port": 1234},
        headers=headers,
    )
    endpoint_id = created.json()["endpoint"]["endpoint_id"]
    refreshed = await client.post(
        f"/settings/endpoints/{endpoint_id}/refresh", headers=headers
    )
    assert refreshed.status_code == 200 and refreshed.json()["models"]

    def down(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"error": "gateway down"})

    services = api_app.state.services
    broken = LiteLlmProxyClient(
        base_url="http://localhost:4000",
        master_key="sk-master",
        http=httpx.AsyncClient(transport=httpx.MockTransport(down)),
    )
    api_app.state.services = dataclasses.replace(services, litellm_proxy=broken)
    try:
        revoked = await client.delete(
            f"/settings/endpoints/{endpoint_id}", headers=headers
        )
        assert revoked.status_code == 200, revoked.text
        assert revoked.json()["status"] == "revoked"
    finally:
        api_app.state.services = services
    pending = list(
        await session.scalars(
            sa.select(EndpointModel.gateway_detached_at).where(
                EndpointModel.endpoint_id == UUID(endpoint_id)
            )
        )
    )
    assert pending and all(stamp is None for stamp in pending)

    # The user's next endpoint mutation retries the deletes on the live gateway.
    deletes_before = sum(1 for path, _ in relay_services if path == "/model/delete")
    again = await client.post(
        "/settings/endpoints",
        json={"access": "relay", "local_port": 1235},
        headers=headers,
    )
    assert again.status_code == 201, again.text
    deletes_after = sum(1 for path, _ in relay_services if path == "/model/delete")
    assert deletes_after == deletes_before + len(pending)
    detached = list(
        await session.scalars(
            sa.select(EndpointModel.gateway_detached_at).where(
                EndpointModel.endpoint_id == UUID(endpoint_id)
            )
        )
    )
    assert all(stamp is not None for stamp in detached)


async def test_the_probe_reason_is_persisted_for_every_read(
    client: httpx.AsyncClient, users: dict[str, str], api_app
) -> None:
    headers = as_user(users["contributor"])
    api_app.state.endpoint_transport = FakeServer({})
    created = await client.post(
        "/settings/endpoints",
        json={"access": "public_url", "public_url": "https://[2606:4700::1111]:8443"},
        headers=headers,
    )
    endpoint_id = created.json()["endpoint"]["endpoint_id"]
    failed = await client.post(
        f"/settings/endpoints/{endpoint_id}/refresh", headers=headers
    )
    assert failed.status_code == 200 and failed.json()["probe_reason"] is not None
    listed = await client.get("/settings/endpoints", headers=headers)
    (row,) = listed.json()
    assert row["probe_reason"] == failed.json()["probe_reason"]

    api_app.state.endpoint_transport = FakeServer(
        {
            ("GET", "/api/v1/models"): (200, LMSTUDIO_V1),
            ("POST", "/v1/messages"): (400, {}),
        }
    )
    good = await client.post(
        f"/settings/endpoints/{endpoint_id}/refresh", headers=headers
    )
    assert good.status_code == 200 and good.json()["probe_reason"] is None
    one = await client.get(f"/settings/endpoints/{endpoint_id}", headers=headers)
    assert one.json()["probe_reason"] is None


async def test_a_connector_replaced_mid_probe_discards_that_probe(
    client: httpx.AsyncClient, users: dict[str, str], api_app
) -> None:
    headers = as_user(users["contributor"])
    created = await client.post(
        "/settings/endpoints",
        json={"access": "relay", "local_port": 1234},
        headers=headers,
    )
    endpoint_id = created.json()["endpoint"]["endpoint_id"]
    user, token, port = _relay_identity(created.json())

    def bind(run_id: str) -> dict[str, Any]:
        return {
            "version": "0.1.0",
            "op": "NewProxy",
            "content": {
                "user": {"user": user, "metas": {"token": token}, "run_id": run_id},
                "proxy_name": f"{user}.models",
                "proxy_type": "tcp",
                "remote_port": port,
            },
        }

    plugin = f"/relay/plugin/{PLUGIN}"
    assert (await client.post(plugin, json=bind("laptop"))).json()["reject"] is False
    api_app.state.endpoint_transport = _TransitionDuringProbe(
        {("GET", "/api/v1/models"): (200, LMSTUDIO_V1)}, client, bind("desktop")
    )
    refreshed = await client.post(
        f"/settings/endpoints/{endpoint_id}/refresh", headers=headers
    )
    assert refreshed.status_code == 200, refreshed.text
    body = refreshed.json()
    assert body["status"] == "connected"
    assert body["probe_reason"] == "connector_replaced"
    assert body["last_probe_at"] is None and body["models"] == []


def test_the_alias_check_constraint_is_rendered_from_the_one_pattern() -> None:
    from ge_api.db.tables import EndpointModel
    from ge_core.models.model_shapes import SELF_HOSTED_ALIAS_PATTERN

    checks = {
        str(c.name).removeprefix("ck_endpoint_models_"): str(c.sqltext)
        for c in EndpointModel.__table__.constraints
        if isinstance(c, sa.CheckConstraint)
    }
    assert checks["gateway_alias_shape"] == (
        f"gateway_alias ~ '{SELF_HOSTED_ALIAS_PATTERN}'"
    )
    assert checks["legacy_gateway_alias_shape"] == (
        f"legacy_gateway_alias IS NULL OR legacy_gateway_alias ~ "
        f"'{SELF_HOSTED_ALIAS_PATTERN}'"
    )
    for name in (
        "20260902_1200_144_self_hosted_endpoints.py",
        "20260930_self_hosted_alias_quant.py",
    ):
        migration = (
            Path(__file__).resolve().parents[3]
            / "services/api/migrations/versions"
            / name
        )
        assert migration.read_text().count(f"'{SELF_HOSTED_ALIAS_PATTERN}'") == 1


async def test_a_vanished_model_is_hidden_even_without_a_gateway(
    client: httpx.AsyncClient, users: dict[str, str], api_app
) -> None:
    headers = as_user(users["contributor"])
    services = api_app.state.services
    api_app.state.services = dataclasses.replace(services, litellm_proxy=None)
    try:
        created = await client.post(
            "/settings/endpoints",
            json={"access": "relay", "local_port": 1234},
            headers=headers,
        )
        endpoint_id = created.json()["endpoint"]["endpoint_id"]
        first = await client.post(
            f"/settings/endpoints/{endpoint_id}/refresh", headers=headers
        )
        assert first.status_code == 200 and len(first.json()["models"]) == 1
        api_app.state.endpoint_transport = FakeServer(
            {("GET", "/api/v1/models"): (200, {"models": []})}
        )
        second = await client.post(
            f"/settings/endpoints/{endpoint_id}/refresh", headers=headers
        )
        assert second.status_code == 200, second.text
        assert second.json()["models"] == []
    finally:
        api_app.state.services = services


async def test_the_catalog_is_dated_by_its_oldest_contributing_probe(
    client: httpx.AsyncClient, users: dict[str, str], session
) -> None:
    from datetime import UTC, datetime, timedelta
    from uuid import UUID

    import sqlalchemy as sa

    from ge_api.db.tables import ModelEndpoint
    from ge_api.services.endpoints import endpoint_catalog
    from ge_core.ports.model_gateway import CatalogFreshness

    headers = as_user(users["contributor"])
    ids = []
    for port in (1234, 1235):
        created = await client.post(
            "/settings/endpoints",
            json={"access": "relay", "local_port": port},
            headers=headers,
        )
        endpoint_id = created.json()["endpoint"]["endpoint_id"]
        refreshed = await client.post(
            f"/settings/endpoints/{endpoint_id}/refresh", headers=headers
        )
        assert refreshed.status_code == 200, refreshed.text
        ids.append(endpoint_id)
    old_probe = datetime.now(UTC) - timedelta(hours=23)
    await session.execute(
        sa.update(ModelEndpoint)
        .where(ModelEndpoint.endpoint_id == UUID(ids[1]))
        .values(last_probe_at=old_probe, last_seen_at=datetime.now(UTC))
    )
    await session.flush()
    session.expire_all()
    catalog = await endpoint_catalog(session, user_id=users["contributor"])
    # Both endpoints are live and contribute, so the aggregate is 23 h old.
    assert len(catalog.models) == 2
    assert catalog.observed_at is not None
    assert abs(catalog.observed_at - old_probe) < timedelta(seconds=5)
    assert catalog.freshness is CatalogFreshness.STALE


async def test_revocation_waits_for_a_configured_gateway_to_remove_deployments(
    client: httpx.AsyncClient, users: dict[str, str], api_app
) -> None:
    headers = as_user(users["contributor"])
    created = await client.post(
        "/settings/endpoints",
        json={"access": "relay", "local_port": 1234},
        headers=headers,
    )
    endpoint_id = created.json()["endpoint"]["endpoint_id"]
    assert (
        await client.post(f"/settings/endpoints/{endpoint_id}/refresh", headers=headers)
    ).status_code == 200
    services = api_app.state.services
    api_app.state.services = dataclasses.replace(services, litellm_proxy=None)
    try:
        refused = await client.delete(
            f"/settings/endpoints/{endpoint_id}", headers=headers
        )
        assert refused.status_code == 409 and "not configured" in refused.text
        still = await client.get(f"/settings/endpoints/{endpoint_id}", headers=headers)
        assert still.json()["status"] == "connected"
    finally:
        api_app.state.services = services
    revoked = await client.delete(f"/settings/endpoints/{endpoint_id}", headers=headers)
    assert revoked.status_code == 200 and revoked.json()["status"] == "revoked"


async def test_a_public_server_that_fails_its_first_probe_is_disconnected(
    client: httpx.AsyncClient, users: dict[str, str], api_app
) -> None:
    headers = as_user(users["contributor"])
    api_app.state.endpoint_transport = FakeServer({})
    created = await client.post(
        "/settings/endpoints",
        json={"access": "public_url", "public_url": "https://models.example.com"},
        headers=headers,
    )
    endpoint_id = created.json()["endpoint"]["endpoint_id"]
    refreshed = await client.post(
        f"/settings/endpoints/{endpoint_id}/refresh", headers=headers
    )
    assert refreshed.status_code == 200, refreshed.text
    assert refreshed.json()["status"] == "disconnected"
    assert refreshed.json()["probe_reason"] is not None


def _stored_secret_files(tmp_path) -> int:
    root = tmp_path / "secrets"
    return (
        sum(1 for p in root.rglob("*") if p.is_file() and not p.name.startswith("."))
        if root.exists()
        else 0
    )


async def test_an_ambiguous_create_commit_keeps_the_stored_secrets(
    client: httpx.AsyncClient, users: dict[str, str], tmp_path, monkeypatch
) -> None:
    from ge_api.routers import endpoints as router

    async def failing(session) -> None:
        raise RuntimeError("connection lost mid-commit")

    monkeypatch.setattr(router, "_commit", failing)
    with pytest.raises(RuntimeError):
        await client.post(
            "/settings/endpoints",
            json={
                "access": "relay",
                "local_port": 1234,
                "upstream_api_key": "lm-token",
            },
            headers=as_user(users["contributor"]),
        )
    # The server may have committed; material is kept for the sweep, never destroyed.
    assert _stored_secret_files(tmp_path) == 2


async def test_live_endpoint_secrets_survive_the_orphan_sweep(
    client: httpx.AsyncClient, users: dict[str, str], session, api_app, tmp_path
) -> None:
    from ge_api.services.credentials import collect_orphaned_secrets

    headers = as_user(users["contributor"])
    created = await client.post(
        "/settings/endpoints",
        json={"access": "relay", "local_port": 1234, "upstream_api_key": "lm-token"},
        headers=headers,
    )
    assert created.status_code == 201, created.text
    assert _stored_secret_files(tmp_path) == 2
    store = api_app.state.services.secrets
    orphan = await store.put("orphaned material")
    assert _stored_secret_files(tmp_path) == 3

    swept = await collect_orphaned_secrets(session, store)
    await session.commit()

    assert swept == [orphan]
    assert _stored_secret_files(tmp_path) == 2


async def test_a_failed_secret_delete_is_retried_on_the_next_mutation(
    client: httpx.AsyncClient, users: dict[str, str], session, api_app, tmp_path
) -> None:
    from ge_api.db.tables import ModelEndpoint

    headers = as_user(users["contributor"])
    created = await client.post(
        "/settings/endpoints",
        json={"access": "relay", "local_port": 1234, "upstream_api_key": "lm-token"},
        headers=headers,
    )
    endpoint_id = created.json()["endpoint"]["endpoint_id"]
    store = api_app.state.services.secrets

    class Refusing:
        def __getattr__(self, name):
            return getattr(store, name)

        async def delete(self, ref: str) -> None:
            raise OSError("store offline")

    api_app.state.services = dataclasses.replace(
        api_app.state.services, secrets=Refusing()
    )
    try:
        revoked = await client.delete(
            f"/settings/endpoints/{endpoint_id}", headers=headers
        )
        assert revoked.status_code == 200 and revoked.json()["status"] == "revoked"
    finally:
        api_app.state.services = dataclasses.replace(
            api_app.state.services, secrets=store
        )
    row = await session.get(ModelEndpoint, UUID(endpoint_id))
    assert row is not None and row.connector_secret_ref is not None
    assert _stored_secret_files(tmp_path) == 2

    # The user's next mutation sweeps the pending cleanup.
    again = await client.post(
        "/settings/endpoints",
        json={"access": "relay", "local_port": 1235},
        headers=headers,
    )
    assert again.status_code == 201, again.text
    await session.refresh(row)
    assert row.connector_secret_ref is None and row.upstream_key_secret_ref is None
    assert _stored_secret_files(tmp_path) == 1


from datetime import UTC, datetime, timedelta  # noqa: E402

from ge_api.db.tables import EndpointModel  # noqa: E402
from ge_api.services.endpoints import read_endpoint  # noqa: E402
from ge_core.models.self_hosted import EndpointStatus  # noqa: E402

LLAMA_CPP_ROUTES = {
    ("GET", "/v1/models"): (200, LLAMA_CPP_MODELS),
    ("GET", "/props"): (200, LLAMA_CPP_PROPS),
    ("GET", "/slots"): (200, LLAMA_CPP_SLOTS),
}


async def _public_endpoint(
    client: httpx.AsyncClient, users: dict[str, str], api_app
) -> str:
    api_app.state.endpoint_resolver = FakeResolver({"models.example.com": ("1.1.1.1",)})
    api_app.state.endpoint_transport = FakeServer(LLAMA_CPP_ROUTES)
    headers = as_user(users["contributor"])
    created = await client.post(
        "/settings/endpoints",
        json={
            "label": "Unsloth",
            "access": "public_url",
            "public_url": "https://models.example.com",
        },
        headers=headers,
    )
    endpoint_id = created.json()["endpoint"]["endpoint_id"]
    refreshed = await client.post(
        f"/settings/endpoints/{endpoint_id}/refresh", headers=headers
    )
    assert refreshed.status_code == 200, refreshed.text
    return endpoint_id


async def _backdate_probe(session, endpoint_id: str, age: timedelta) -> None:
    from uuid import UUID as _UUID

    import sqlalchemy as _sa

    from ge_api.db.tables import ModelEndpoint

    await session.execute(
        _sa.update(ModelEndpoint)
        .where(ModelEndpoint.endpoint_id == _UUID(endpoint_id))
        .values(last_probe_at=datetime.now(UTC) - age)
    )
    # Committed (a savepoint under the test transaction) so a rolled-back
    # probe cannot undo the backdate itself.
    await session.commit()
    session.expire_all()


async def _claim_reprobe(session, endpoint_id: str, age: timedelta | None) -> None:
    """Store a re-probe claim `age` old, as another API process or one before a
    restart leaves it on the row; None clears it."""
    import sqlalchemy as _sa

    from ge_api.db.tables import ModelEndpoint

    claimed = None if age is None else datetime.now(UTC) - age
    await session.execute(
        _sa.update(ModelEndpoint)
        .where(ModelEndpoint.endpoint_id == UUID(endpoint_id))
        .values(probe_requested_at=claimed)
    )
    await session.commit()
    session.expire_all()


def _probes(api_app) -> int:
    return sum(
        1 for call in api_app.state.endpoint_transport.calls if call[2] == "/v1/models"
    )


@pytest.fixture
async def beside(api_app, session):
    """Re-probes a read starts beside it run on the test's connection; awaiting the
    returned drain finishes them before the test reads what they wrote."""
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from ge_api.db.background import drain_beside
    from ge_api.db.session import SESSION_AUTOFLUSH

    api_app.state.sessionmaker = async_sessionmaker(
        bind=await session.connection(),
        expire_on_commit=False,
        autoflush=SESSION_AUTOFLUSH,
        join_transaction_mode="create_savepoint",
    )
    yield drain_beside
    await drain_beside()
    api_app.state.sessionmaker = None


class GatedServer(FakeServer):
    """A box whose answers wait for `gate`; `asked` is set on the first request."""

    def __init__(self, routes, host: str | None = None) -> None:
        """Serve `routes`, holding requests for `host` (all when None)."""
        super().__init__(routes)
        self.gate = asyncio.Event()
        self.asked = asyncio.Event()
        self.host = host

    async def request(self, method, url, **kwargs):  # type: ignore[override]
        """Hold requests for `host` (every request when None) until the gate opens."""
        from urllib.parse import urlsplit

        if self.host is None or urlsplit(str(url)).hostname == self.host:
            self.asked.set()
            await self.gate.wait()
        return await super().request(method, url, **kwargs)


class _AskedHost(FakeServer):
    """Sets `asked` once a request reaches `host`."""

    def __init__(self, routes, host: str) -> None:
        """Serve `routes`, watching for the first request to `host`."""
        super().__init__(routes)
        self.host = host
        self.asked = asyncio.Event()

    async def request(self, method, url, **kwargs):  # type: ignore[override]
        """Record that `host` was asked, then answer as the base server does."""
        from urllib.parse import urlsplit

        if urlsplit(str(url)).hostname == self.host:
            self.asked.set()
        return await super().request(method, url, **kwargs)


class _TwoHosts(FakeServer):
    """Routes each request to the server serving its host."""

    def __init__(self, servers: Mapping[str, FakeServer]) -> None:
        """Keep one server per host name."""
        super().__init__({})
        self.servers = dict(servers)

    async def request(self, method, url, **kwargs):  # type: ignore[override]
        """Answer from the host's own server, recording the call here too."""
        from urllib.parse import urlsplit

        server = self.servers[urlsplit(str(url)).hostname or ""]
        response = await server.request(method, url, **kwargs)
        self.calls.append(server.calls[-1])
        return response


async def test_a_run_surface_read_reprobes_a_public_endpoint_past_the_fresh_window(
    client: httpx.AsyncClient, users: dict[str, str], session, api_app, beside
) -> None:
    """Dave, 2026-09-16: the catalog probe is an API call when needed, not a
    30-minute cliff the user must click through."""
    endpoint_id = await _public_endpoint(client, users, api_app)
    await _backdate_probe(session, endpoint_id, timedelta(minutes=31))
    before = _probes(api_app)
    started = datetime.now(UTC)

    roster = await client.get("/agents", headers=as_user(users["contributor"]))
    await beside()

    assert roster.status_code == 200, roster.text
    assert _probes(api_app) == before + 1
    session.expire_all()
    held = await read_endpoint(
        session, endpoint_id=UUID(endpoint_id), user_id=users["contributor"]
    )
    assert held.last_probe_at is not None
    # Stamped by this read's probe, not within a wall-clock window a loaded
    # runner can miss (CI flake, PR 431).
    assert started <= held.last_probe_at <= datetime.now(UTC)

    # Fresh again: the next read costs no probe.
    again = await client.get("/agents", headers=as_user(users["contributor"]))
    await beside()
    assert again.status_code == 200
    assert _probes(api_app) == before + 1


async def test_a_stored_reprobe_claim_holds_off_reads_until_the_backoff(
    client: httpx.AsyncClient, users: dict[str, str], session, api_app, beside
) -> None:
    """Ticket 39: a claim another process left, or one from before a restart, stops
    every read's probe until REPROBE_BACKOFF; a probe that died is retried after it."""
    from ge_api.services import endpoints as endpoints_service

    endpoint_id = await _public_endpoint(client, users, api_app)
    await _backdate_probe(session, endpoint_id, timedelta(minutes=31))
    backoff = endpoints_service.REPROBE_BACKOFF
    await _claim_reprobe(session, endpoint_id, backoff - timedelta(seconds=30))
    before = _probes(api_app)

    held = await client.get("/agents", headers=as_user(users["contributor"]))
    await beside()
    assert held.status_code == 200, held.text
    assert _probes(api_app) == before

    await _claim_reprobe(session, endpoint_id, backoff + timedelta(seconds=1))
    retried = await client.get("/agents", headers=as_user(users["contributor"]))
    await beside()
    assert retried.status_code == 200, retried.text
    assert _probes(api_app) == before + 1


# Review (PR 1906), shown invalid: the source prefix is the suite's idiom (443 test
# docstrings on main) and names the rule or finding each test holds (Code rule 1).
@pytest.mark.parametrize("route", ["/agents", "/judges/models"])
async def test_a_read_never_waits_on_a_reprobe(
    client: httpx.AsyncClient, users: dict[str, str], session, api_app, beside, route
) -> None:
    """Dave, 2026-11-14: an endpoint that is off or not found is never a bottleneck;
    each run-surface read answers from stored status while the probe runs beside it."""
    endpoint_id = await _public_endpoint(client, users, api_app)
    # A process's first read lists the platform gateway; the hang bound leaves it out.
    await client.get(route, headers=as_user(users["contributor"]))
    await _backdate_probe(session, endpoint_id, timedelta(minutes=31))
    server = GatedServer(LLAMA_CPP_ROUTES)
    api_app.state.endpoint_transport = server

    try:
        # The gate stays closed, so a read that waited on its re-probe never answers;
        # the 10 s bound only keeps that failure from hanging the suite.
        read = await asyncio.wait_for(
            client.get(route, headers=as_user(users["contributor"])), timeout=10
        )
        # The answered read's re-probe has reached the server and is still held.
        await asyncio.wait_for(server.asked.wait(), timeout=10)
    finally:
        server.gate.set()
    await beside()

    assert read.status_code == 200, read.text
    session.expire_all()
    held = await read_endpoint(
        session, endpoint_id=UUID(endpoint_id), user_id=users["contributor"]
    )
    assert held.last_probe_at is not None
    assert datetime.now(UTC) - held.last_probe_at < timedelta(minutes=1)


async def test_a_reprobe_is_dated_from_its_probe_not_its_merge(
    client: httpx.AsyncClient, users: dict[str, str], session, api_app, beside
) -> None:
    """CodeRabbit, PR 1906: a re-probe that waits on the gate dates its catalog from
    when the server answered, so the wait cannot stretch the catalog's freshness."""
    from ge_api.services import endpoints as endpoints_service

    endpoint_id = await _public_endpoint(client, users, api_app)
    await _backdate_probe(session, endpoint_id, timedelta(minutes=31))
    server = GatedServer(LLAMA_CPP_ROUTES)
    server.gate.set()
    api_app.state.endpoint_transport = server

    async with endpoints_service._reprobe_gate():
        read = await client.get("/agents", headers=as_user(users["contributor"]))
        await asyncio.wait_for(server.asked.wait(), timeout=10)
        released_at = datetime.now(UTC)
    await beside()

    assert read.status_code == 200, read.text
    session.expire_all()
    held = await read_endpoint(
        session, endpoint_id=UUID(endpoint_id), user_id=users["contributor"]
    )
    assert held.last_probe_at is not None
    assert held.last_probe_at < released_at


async def test_a_dead_public_endpoint_waits_for_its_owner(
    client: httpx.AsyncClient, users: dict[str, str], session, api_app, beside
) -> None:
    """A failed re-probe leaves the endpoint disconnected, no later read probes it
    again, and its owner's refresh is what reconnects it."""
    endpoint_id = await _public_endpoint(client, users, api_app)
    await _backdate_probe(session, endpoint_id, timedelta(minutes=31))
    api_app.state.endpoint_transport = FakeServer({})
    before = _probes(api_app)
    headers = as_user(users["contributor"])

    first = await client.get("/agents", headers=headers)
    await beside()
    # With the claim cleared, only the stored status stops a second probe.
    await _claim_reprobe(session, endpoint_id, None)
    second = await client.get("/judges/models", headers=headers)
    await beside()

    assert first.status_code == 200 and second.status_code == 200
    assert _probes(api_app) == before + 1
    session.expire_all()
    held = await read_endpoint(
        session, endpoint_id=UUID(endpoint_id), user_id=users["contributor"]
    )
    assert held.status is EndpointStatus.DISCONNECTED
    assert held.probe_reason is not None

    api_app.state.endpoint_transport = FakeServer(LLAMA_CPP_ROUTES)
    refreshed = await client.post(
        f"/settings/endpoints/{endpoint_id}/refresh", headers=headers
    )
    assert refreshed.status_code == 200, refreshed.text
    assert refreshed.json()["status"] == "connected"


async def test_a_relay_endpoint_is_never_reprobed_on_read(
    client: httpx.AsyncClient, users: dict[str, str], session, api_app, beside
) -> None:
    """Relay endpoints heartbeat; a read never probes one."""
    headers = as_user(users["contributor"])
    created = await client.post(
        "/settings/endpoints",
        json={"access": "relay", "local_port": 1234},
        headers=headers,
    )
    endpoint_id = created.json()["endpoint"]["endpoint_id"]
    refreshed = await client.post(
        f"/settings/endpoints/{endpoint_id}/refresh", headers=headers
    )
    assert refreshed.status_code == 200, refreshed.text
    await _backdate_probe(session, endpoint_id, timedelta(hours=2))
    before = len(api_app.state.endpoint_transport.calls)

    roster = await client.get("/agents", headers=headers)
    await beside()

    assert roster.status_code == 200
    assert len(api_app.state.endpoint_transport.calls) == before


class BrokenServer(FakeServer):
    async def request(self, method, url, **kwargs):  # type: ignore[override]
        self.calls.append((method, "broken", "/v1/models"))
        raise OSError("secret store offline")


def _counting_proxy(
    refuse: bool | str = False,
    delay: float = 0.0,
    delay_for: str | None = None,
    hold: asyncio.Event | None = None,
):
    """A gateway client and its registrations; `refuse` fails all (True) or one alias's
    (str); `delay` sleeps first (all, or `delay_for`'s), after `hold` when given."""
    from ge_core.adapters.litellm_proxy import LiteLlmProxyClient

    registrations: list[str] = []

    async def respond(request: httpx.Request) -> httpx.Response:
        """Answer 200, or 400 when `refuse` matches a registration; a delayed request
        first waits on `hold` (when given), then sleeps `delay`."""
        if delay and (delay_for is None or delay_for in request.content.decode()):
            if hold is not None:
                await hold.wait()
            await asyncio.sleep(delay)
        if request.url.path in ("/model/update", "/model/new"):
            registrations.append(request.url.path)
            body = request.content.decode()
            if refuse is True or (isinstance(refuse, str) and refuse in body):
                return httpx.Response(
                    400,
                    json={
                        "error": {
                            "message": "refused",
                            "type": "auth_error",
                            "code": "400",
                        }
                    },
                )
        return httpx.Response(200, json={})

    proxy = LiteLlmProxyClient(
        base_url="http://localhost:4000",
        master_key="sk-master",
        http=httpx.AsyncClient(transport=httpx.MockTransport(respond)),
    )
    return proxy, registrations


async def test_a_gateway_that_does_not_confirm_a_reprobe_leaves_it_for_its_owner(
    client: httpx.AsyncClient, users: dict[str, str], session, api_app, beside
) -> None:
    """The probe date is restored and a reason stored, so no later read probes it
    again; the owner's refresh clears the reason."""
    import dataclasses

    from ge_api.services import endpoints as endpoints_service

    endpoint_id = await _public_endpoint(client, users, api_app)
    await _backdate_probe(session, endpoint_id, timedelta(minutes=31))
    session.expire_all()
    before = (
        await read_endpoint(
            session, endpoint_id=UUID(endpoint_id), user_id=users["contributor"]
        )
    ).last_probe_at
    # A new model must be registered, and the gateway refuses it.
    api_app.state.endpoint_transport = _advertising("second-model")
    refusing, _ = _counting_proxy(refuse=True)
    services = api_app.state.services
    api_app.state.services = dataclasses.replace(services, litellm_proxy=refusing)
    headers = as_user(users["contributor"])
    try:
        roster = await client.get("/agents", headers=headers)
        await beside()
        probes = _probes(api_app)
        # With the claim cleared, only the stored reason stops a second probe.
        await _claim_reprobe(session, endpoint_id, None)
        again = await client.get("/agents", headers=headers)
        await beside()
    finally:
        api_app.state.services = services

    assert roster.status_code == 200 and again.status_code == 200
    assert _probes(api_app) == probes
    session.expire_all()
    held = await read_endpoint(
        session, endpoint_id=UUID(endpoint_id), user_id=users["contributor"]
    )
    assert held.last_probe_at == before
    assert held.probe_reason == endpoints_service.GATEWAY_UNCONFIRMED_REASON

    accepting, _ = _counting_proxy()
    api_app.state.services = dataclasses.replace(services, litellm_proxy=accepting)
    try:
        refreshed = await client.post(
            f"/settings/endpoints/{endpoint_id}/refresh", headers=headers
        )
    finally:
        api_app.state.services = services
    assert refreshed.status_code == 200, refreshed.text
    assert refreshed.json().get("probe_reason") is None


async def test_a_broken_endpoint_never_fails_the_run_surface(
    client: httpx.AsyncClient, users: dict[str, str], session, api_app, beside
) -> None:
    """Codex P1, PR 419: an endpoint-local exception is logged, not surfaced."""
    endpoint_id = await _public_endpoint(client, users, api_app)
    await _backdate_probe(session, endpoint_id, timedelta(minutes=31))
    api_app.state.endpoint_transport = BrokenServer({})

    roster = await client.get("/agents", headers=as_user(users["contributor"]))
    await beside()

    assert roster.status_code == 200, roster.text
    assert len(api_app.state.endpoint_transport.calls) == 1


async def test_an_in_flight_reprobe_is_neither_awaited_nor_repeated(
    client: httpx.AsyncClient, users: dict[str, str], session, api_app, beside
) -> None:
    """A second read while the endpoint's probe is held answers at once and starts no
    second probe; the claim on its row stops it (Codex P2, PR 419; ticket 39)."""
    endpoint_id = await _public_endpoint(client, users, api_app)
    await _backdate_probe(session, endpoint_id, timedelta(minutes=31))
    server = GatedServer(LLAMA_CPP_ROUTES)
    api_app.state.endpoint_transport = server
    before = _probes(api_app)

    try:
        first = await asyncio.wait_for(
            client.get("/agents", headers=as_user(users["contributor"])), timeout=10
        )
        await asyncio.wait_for(server.asked.wait(), timeout=10)
        # A read that waited on the held probe never answers; 10 s keeps that from
        # hanging the suite.
        second = await asyncio.wait_for(
            client.get("/agents", headers=as_user(users["contributor"])), timeout=10
        )
    finally:
        server.gate.set()
    await beside()

    assert first.status_code == 200, first.text
    assert second.status_code == 200, second.text
    assert _probes(api_app) == before + 1


async def test_an_on_read_reprobe_registers_only_what_changed(
    client: httpx.AsyncClient, users: dict[str, str], session, api_app, beside
) -> None:
    """Codex P1, PR 419: an unchanged catalog costs the gateway nothing; a new
    model costs one registration."""
    import dataclasses

    counting, registrations = _counting_proxy()
    services = api_app.state.services
    api_app.state.services = dataclasses.replace(services, litellm_proxy=counting)
    try:
        endpoint_id = await _public_endpoint(client, users, api_app)
        assert registrations, "the manual refresh registers the catalog"
        registrations.clear()
        await _backdate_probe(session, endpoint_id, timedelta(minutes=31))

        roster = await client.get("/agents", headers=as_user(users["contributor"]))
        await beside()
        assert roster.status_code == 200, roster.text
        assert registrations == []

        api_app.state.endpoint_transport = _advertising("second-model")
        await _backdate_probe(session, endpoint_id, timedelta(minutes=31))

        roster = await client.get("/agents", headers=as_user(users["contributor"]))
        await beside()
        assert roster.status_code == 200, roster.text
        assert len(registrations) == 1
    finally:
        api_app.state.services = services


def _advertising(*extra_ids: str) -> FakeServer:
    """The llama.cpp box advertising its model plus `extra_ids`."""
    listing = dict(LLAMA_CPP_MODELS)
    listing["data"] = [
        *LLAMA_CPP_MODELS["data"],
        *({**LLAMA_CPP_MODELS["data"][0], "id": model_id} for model_id in extra_ids),
    ]
    return FakeServer({**LLAMA_CPP_ROUTES, ("GET", "/v1/models"): (200, listing)})


async def test_a_slow_gateway_registers_the_whole_catalog_beside_the_read(
    client: httpx.AsyncClient, users: dict[str, str], session, api_app, beside
) -> None:
    """2026-11-14: a 4 s on-read budget cut a Studio catalog's registration short on
    every read, hiding its rows; the probe beside the read finishes them."""
    import dataclasses

    endpoint_id = await _public_endpoint(client, users, api_app)
    await _backdate_probe(session, endpoint_id, timedelta(minutes=31))
    api_app.state.endpoint_transport = _advertising("second-model")
    release = asyncio.Event()
    slow, registrations = _counting_proxy(
        delay=4.5, delay_for="second-model", hold=release
    )
    services = api_app.state.services
    api_app.state.services = dataclasses.replace(services, litellm_proxy=slow)
    try:
        # The registration waits on `release`, so a read that waited on it never
        # answers; the 10 s bound only keeps that failure from hanging the suite.
        roster = await asyncio.wait_for(
            client.get("/agents", headers=as_user(users["contributor"])), timeout=10
        )
    finally:
        release.set()
        api_app.state.services = services
    await beside()

    assert roster.status_code == 200, roster.text
    assert registrations
    session.expire_all()
    held = await read_endpoint(
        session, endpoint_id=UUID(endpoint_id), user_id=users["contributor"]
    )
    live = {row.model_id for row in held.models if row.disappeared_at is None}
    assert "second-model" in live
    assert held.probe_reason is None
    assert held.last_probe_at is not None
    assert datetime.now(UTC) - held.last_probe_at < timedelta(minutes=1)


async def test_a_partly_refused_registration_keeps_its_rows_for_cleanup(
    client: httpx.AsyncClient, users: dict[str, str], session, api_app, beside
) -> None:
    """Codex P2, PR 419: an accepted deployment keeps its row (revoke can find
    it) while the probe still does not read as fresh."""
    import dataclasses

    endpoint_id = await _public_endpoint(client, users, api_app)
    await _backdate_probe(session, endpoint_id, timedelta(minutes=31))
    session.expire_all()
    before = (
        await read_endpoint(
            session, endpoint_id=UUID(endpoint_id), user_id=users["contributor"]
        )
    ).last_probe_at
    api_app.state.endpoint_transport = _advertising("second-model", "third-model")
    picky, _ = _counting_proxy(refuse="third-model")
    services = api_app.state.services
    api_app.state.services = dataclasses.replace(services, litellm_proxy=picky)
    try:
        roster = await client.get("/agents", headers=as_user(users["contributor"]))
        await beside()
    finally:
        api_app.state.services = services

    assert roster.status_code == 200, roster.text
    session.expire_all()
    held = await read_endpoint(
        session, endpoint_id=UUID(endpoint_id), user_id=users["contributor"]
    )
    assert held.last_probe_at == before
    live = {row.model_id for row in held.models if row.disappeared_at is None}
    assert "second-model" in live
    assert "third-model" not in live


async def test_a_successful_reprobe_clears_its_claim(
    client: httpx.AsyncClient, users: dict[str, str], session, api_app, beside
) -> None:
    """Codex P2, PR 419, now on the row (ticket 39): a success clears its claim; an
    expired one needs no pruning, because `_unclaimed` ignores it."""
    endpoint_id = await _public_endpoint(client, users, api_app)
    await _backdate_probe(session, endpoint_id, timedelta(minutes=31))

    roster = await client.get("/agents", headers=as_user(users["contributor"]))
    await beside()

    assert roster.status_code == 200, roster.text
    session.expire_all()
    held = await read_endpoint(
        session, endpoint_id=UUID(endpoint_id), user_id=users["contributor"]
    )
    assert held.last_probe_at is not None
    assert datetime.now(UTC) - held.last_probe_at < timedelta(minutes=1)
    assert held.probe_requested_at is None


async def test_a_write_another_request_holds_frees_the_claim(
    client: httpx.AsyncClient,
    users: dict[str, str],
    session,
    api_app,
    beside,
    monkeypatch,
) -> None:
    """Ticket 39, as the in-process backoff did: a re-probe whose write another request
    held frees its claim, so the next stale read may try again at once."""
    from ge_api.services import endpoints as endpoints_service

    endpoint_id = await _public_endpoint(client, users, api_app)
    await _backdate_probe(session, endpoint_id, timedelta(minutes=31))

    async def held_elsewhere(*args, **kwargs):
        """Refuse the merge as an owner's refresh holding the endpoint's lock does."""
        raise endpoints_service.ProbeSuperseded("another refresh holds the endpoint")

    monkeypatch.setattr(endpoints_service, "refresh_endpoint", held_elsewhere)
    before = _probes(api_app)

    first = await client.get("/agents", headers=as_user(users["contributor"]))
    await beside()
    second = await client.get("/agents", headers=as_user(users["contributor"]))
    await beside()

    assert first.status_code == 200 and second.status_code == 200
    assert _probes(api_app) == before + 2


async def test_freeing_a_claim_never_waits_on_the_refresh_holding_the_endpoint(
    isolated_engine,
) -> None:
    """greptile P2, PR 2354: freeing a claim returns at once while an owner's refresh
    holds the endpoint and its row; the claim expires after REPROBE_BACKOFF."""
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from ge_api.db.tables import ModelEndpoint, User
    from ge_api.services import endpoints as endpoints_service
    from ge_core.models.self_hosted import EndpointAccess, EndpointStatus
    from ge_core.ports.identity import Role

    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    claimed_at = datetime.now(UTC)
    async with factory() as setup, setup.begin():
        setup.add(User(user_id="owner", role=Role.CONTRIBUTOR, display_name="Owner"))
        await setup.flush()
        endpoint = ModelEndpoint(
            user_id="owner",
            label="held",
            access=EndpointAccess.PUBLIC_URL,
            public_url="https://models.example.com",
            status=EndpointStatus.CONNECTED,
            last_probe_at=claimed_at - timedelta(minutes=31),
            probe_requested_at=claimed_at,
        )
        setup.add(endpoint)

    async with factory() as refresh:
        try:
            # As an owner's refresh does, lock the endpoint, then write and flush its
            # row.
            row = await endpoints_service.read_endpoint(
                refresh, endpoint_id=endpoint.endpoint_id, user_id="owner"
            )
            await endpoints_service._lock(refresh, row)
            row.probe_reason = "refreshing"
            await refresh.flush()
            # A release that waited on the row would not return until that refresh
            # ended; the bound turns that wait into a failure instead of a hang.
            await asyncio.wait_for(
                endpoints_service._release_claim(
                    factory, endpoint.endpoint_id, claimed_at, user_id="owner"
                ),
                timeout=5,
            )
        finally:
            await refresh.rollback()

    async with factory() as check:
        left = await check.get(ModelEndpoint, endpoint.endpoint_id)
        assert left is not None
        assert left.probe_requested_at == claimed_at


async def _date_probe(
    session, endpoint_id: str, value: datetime | None, reason: str | None = None
) -> None:
    """Set `last_probe_at` and `probe_reason` outright, as an edit leaves them."""
    import sqlalchemy as _sa

    from ge_api.db.tables import ModelEndpoint

    await session.execute(
        _sa.update(ModelEndpoint)
        .where(ModelEndpoint.endpoint_id == UUID(endpoint_id))
        .values(last_probe_at=value, probe_reason=reason)
    )
    await session.commit()
    session.expire_all()


async def test_an_endpoint_an_edit_left_undated_waits_for_its_owner(
    client: httpx.AsyncClient, users: dict[str, str], session, api_app, beside
) -> None:
    """A route edit whose follow-up refresh failed leaves no date and a reason; reads
    leave it alone, and the owner's refresh registers its whole catalog again."""
    import dataclasses

    endpoint_id = await _public_endpoint(client, users, api_app)
    await _date_probe(session, endpoint_id, None, "edited; refresh models")
    proxy, registrations = _counting_proxy()
    services = api_app.state.services
    api_app.state.services = dataclasses.replace(services, litellm_proxy=proxy)
    headers = as_user(users["contributor"])
    try:
        roster = await client.get("/agents", headers=headers)
        await beside()
        assert roster.status_code == 200, roster.text
        assert registrations == []
        refreshed = await client.post(
            f"/settings/endpoints/{endpoint_id}/refresh", headers=headers
        )
    finally:
        api_app.state.services = services

    assert refreshed.status_code == 200, refreshed.text
    assert len(registrations) == len(LLAMA_CPP_MODELS["data"])


async def test_a_probe_made_fresh_under_the_lock_is_not_repeated(
    client: httpx.AsyncClient,
    users: dict[str, str],
    session,
    api_app,
    beside,
    monkeypatch,
) -> None:
    """Codex P2, PR 419 r2: another process's fresh probe, seen once the lock is held,
    stands; this failing probe is not run, so the endpoint is not marked failed."""
    from ge_api.services import endpoints as endpoints_service
    from ge_core.models.self_hosted import EndpointStatus

    endpoint_id = await _public_endpoint(client, users, api_app)
    await _backdate_probe(session, endpoint_id, timedelta(minutes=31))
    api_app.state.endpoint_transport = BrokenServer(LLAMA_CPP_ROUTES)
    original_lock = endpoints_service._lock

    async def lock_that_finds_a_fresh_probe(session_, endpoint, **kwargs):
        """Take the real lock, then date the endpoint as a concurrent probe would."""
        await original_lock(session_, endpoint, **kwargs)
        endpoint.last_probe_at = datetime.now(UTC)

    monkeypatch.setattr(endpoints_service, "_lock", lock_that_finds_a_fresh_probe)
    probes_before = _probes(api_app)

    roster = await client.get("/agents", headers=as_user(users["contributor"]))
    await beside()

    assert roster.status_code == 200, roster.text
    assert _probes(api_app) == probes_before
    session.expire_all()
    held = await read_endpoint(
        session, endpoint_id=UUID(endpoint_id), user_id=users["contributor"]
    )
    assert held.status == EndpointStatus.CONNECTED
    assert held.probe_reason is None
    # The re-probe stood down before claiming, so the next stale read may try at once.
    assert held.probe_requested_at is None


async def _second_public_endpoint(client, users, api_app) -> str:
    """A second public endpoint on its own host, refreshed once."""
    api_app.state.endpoint_resolver = FakeResolver(
        {"models.example.com": ("1.1.1.1",), "second.example.com": ("1.1.1.2",)}
    )
    headers = as_user(users["contributor"])
    created = await client.post(
        "/settings/endpoints",
        json={
            "label": "Second",
            "access": "public_url",
            "public_url": "https://second.example.com",
        },
        headers=headers,
    )
    second_id = created.json()["endpoint"]["endpoint_id"]
    refreshed = await client.post(
        f"/settings/endpoints/{second_id}/refresh", headers=headers
    )
    assert refreshed.status_code == 200, refreshed.text
    return second_id


async def test_a_hanging_endpoint_does_not_hold_up_a_stale_peer(
    client: httpx.AsyncClient,
    users: dict[str, str],
    session,
    api_app,
    beside,
    monkeypatch,
) -> None:
    """Each stale endpoint is probed on its own, so a box that never answers cannot
    keep a peer off the run surface (Codex P2, PR 419 r2)."""
    first_id = await _public_endpoint(client, users, api_app)
    second_id = await _second_public_endpoint(client, users, api_app)
    await _backdate_probe(session, first_id, timedelta(minutes=31))
    await _backdate_probe(session, second_id, timedelta(minutes=31))
    hanging = GatedServer(LLAMA_CPP_ROUTES, host="models.example.com")
    peer = _AskedHost(LLAMA_CPP_ROUTES, host="second.example.com")
    api_app.state.endpoint_transport = _TwoHosts(
        {"models.example.com": hanging, "second.example.com": peer}
    )

    from sqlalchemy.ext.asyncio import async_sessionmaker

    from ge_api.db.session import SESSION_AUTOFLUSH
    from ge_api.services import endpoints as endpoints_service

    # Two sessions open at once on the test's one connection cannot nest savepoints.
    api_app.state.sessionmaker = async_sessionmaker(
        bind=await session.connection(),
        expire_on_commit=False,
        autoflush=SESSION_AUTOFLUSH,
        join_transaction_mode="rollback_only",
    )

    original = endpoints_service._reprobe
    peer_finished = asyncio.Event()

    async def recording(*args, **kwargs) -> None:
        """Run the real re-probe, then signal if it was the peer endpoint's."""
        try:
            await original(*args, **kwargs)
        finally:
            if args[4] == UUID(second_id):
                peer_finished.set()

    monkeypatch.setattr(endpoints_service, "_reprobe", recording)

    try:
        roster = await client.get("/agents", headers=as_user(users["contributor"]))
        await asyncio.wait_for(peer.asked.wait(), 5)
        await asyncio.wait_for(peer_finished.wait(), 5)
    finally:
        # A failed wait still frees the held probe, so teardown's drain can end.
        hanging.gate.set()
    await beside()

    assert roster.status_code == 200, roster.text
    session.expire_all()
    second = await read_endpoint(
        session, endpoint_id=UUID(second_id), user_id=users["contributor"]
    )
    assert second.last_probe_at is not None
    assert datetime.now(UTC) - second.last_probe_at < timedelta(minutes=1)


async def test_a_fresh_pass_does_not_load_the_model_rows(
    client: httpx.AsyncClient, users: dict[str, str], session, api_app, beside
) -> None:
    """Codex P2, PR 419 r3: finding stale candidates reads endpoint columns
    only; the catalog read that follows loads the models itself."""
    import sqlalchemy as _sa
    from fastapi import BackgroundTasks

    from ge_api.services import endpoints as endpoints_service

    await _public_endpoint(client, users, api_app)
    statements: list[str] = []
    connection = await session.connection()

    def record(conn, cursor, statement, parameters, context, executemany):
        """Keep every statement the pass sends."""
        statements.append(statement)

    _sa.event.listen(connection.sync_connection, "before_cursor_execute", record)
    background = BackgroundTasks()
    try:
        started = await endpoints_service.reprobe_stale_endpoints(
            session,
            api_app.state.services.secrets,
            api_app.state.services.settings,
            api_app.state.services.litellm_proxy,
            user_id=users["contributor"],
            defer=background.add_task,
            sessions=api_app.state.sessionmaker,
            transport=api_app.state.endpoint_transport,
            resolver=api_app.state.endpoint_resolver,
        )
    finally:
        _sa.event.remove(connection.sync_connection, "before_cursor_execute", record)

    assert started == 0
    assert background.tasks == []
    assert not [s for s in statements if "endpoint_models" in s], statements


async def test_an_edit_seen_under_the_lock_waits_for_its_owner(
    client: httpx.AsyncClient,
    users: dict[str, str],
    session,
    api_app,
    beside,
    monkeypatch,
) -> None:
    """Review, 2026-11-14: a route edit that commits between the candidate read and
    the lock leaves the endpoint undated with a reason; the re-probe stands down."""
    import dataclasses

    from ge_api.services import endpoints as endpoints_service

    endpoint_id = await _public_endpoint(client, users, api_app)
    await _backdate_probe(session, endpoint_id, timedelta(minutes=31))
    original_lock = endpoints_service._lock

    async def lock_that_finds_an_edit(session_, endpoint, **kwargs):
        """Take the real lock, then show the endpoint as a committed edit left it."""
        await original_lock(session_, endpoint, **kwargs)
        endpoint.last_probe_at = None
        endpoint.probe_reason = "edited; refresh models"

    monkeypatch.setattr(endpoints_service, "_lock", lock_that_finds_an_edit)
    proxy, registrations = _counting_proxy()
    services = api_app.state.services
    api_app.state.services = dataclasses.replace(services, litellm_proxy=proxy)
    probes_before = _probes(api_app)
    try:
        roster = await client.get("/agents", headers=as_user(users["contributor"]))
        await beside()
    finally:
        api_app.state.services = services

    assert roster.status_code == 200, roster.text
    assert _probes(api_app) == probes_before
    assert registrations == []


class _HeldProbes:
    """Every probe waits for `release`, then times out; `waiting` counts them."""

    def __init__(self) -> None:
        """Start with every probe held and none waiting."""
        self.release = asyncio.Event()
        self.waiting = 0

    async def request(self, method, url, **kwargs):
        """Hold the probe until released, then answer as a box that never replied."""
        self.waiting += 1
        await self.release.wait()
        raise TimeoutError


async def test_reprobes_hold_no_connection_while_their_probes_wait(
    api_app, isolated_engine
) -> None:
    """Greptile and Codex, PR 1906: sixteen stale endpoints whose servers never answer
    leave the API's pool free, so a foreground read still gets a connection at once."""
    import sqlalchemy as _sa
    from fastapi import BackgroundTasks
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from ge_api.db.background import drain_beside
    from ge_api.db.tables import ModelEndpoint, User
    from ge_api.services import endpoints as endpoints_service
    from ge_api.settings import ApiSettings
    from ge_core.models.self_hosted import EndpointAccess, EndpointStatus
    from ge_core.ports.identity import Role

    services = api_app.state.services
    count = endpoints_service.MAX_LIVE_ENDPOINTS
    pooled = create_async_engine(
        isolated_engine.url,
        pool_size=ApiSettings.model_fields["database_pool_size"].default,
        max_overflow=ApiSettings.model_fields["database_max_overflow"].default,
    )
    factory = async_sessionmaker(pooled, expire_on_commit=False)
    owner = "pool-owner"
    async with factory() as setup, setup.begin():
        setup.add(User(user_id=owner, role=Role.CONTRIBUTOR, display_name="Owner"))
    for index in range(count):
        async with factory() as setup, setup.begin():
            await endpoints_service.create_endpoint(
                setup,
                services.secrets,
                services.settings,
                user_id=owner,
                label=f"box{index}",
                access=EndpointAccess.PUBLIC_URL,
                local_port=None,
                public_url=f"https://box{index}.example.net",
                upstream_api_key=None,
            )
    async with factory() as setup, setup.begin():
        await setup.execute(
            _sa.update(ModelEndpoint)
            .where(ModelEndpoint.user_id == owner)
            .values(
                status=EndpointStatus.CONNECTED,
                probe_reason=None,
                last_probe_at=datetime.now(UTC) - timedelta(minutes=31),
            )
        )
    held = _HeldProbes()
    resolver = FakeResolver(
        {f"box{index}.example.net": (f"1.1.1.{index + 1}",) for index in range(count)}
    )
    background = BackgroundTasks()

    async def all_probing() -> None:
        """Every re-probe has reached its server."""
        while held.waiting < count:
            await asyncio.sleep(0.01)

    try:
        async with factory() as read:
            started = await endpoints_service.reprobe_stale_endpoints(
                read,
                services.secrets,
                services.settings,
                None,
                user_id=owner,
                defer=background.add_task,
                sessions=factory,
                transport=held,
                resolver=resolver,
            )
        await background()
        await asyncio.wait_for(all_probing(), 10)
        checked_out = pooled.pool.checkedout()  # type: ignore[attr-defined]
        async with factory() as foreground:
            answered = await asyncio.wait_for(foreground.scalar(_sa.select(1)), 2)
    finally:
        held.release.set()
        await drain_beside()
        await pooled.dispose()

    assert started == count
    assert checked_out == 0
    assert answered == 1


def _overlap_proxy(delay: float):
    """A gateway client recording each call's path and the most calls in flight."""
    from ge_core.adapters.litellm_proxy import LiteLlmProxyClient

    paths: list[str] = []
    peak = [0, 0]  # [now, most]

    async def respond(request: httpx.Request) -> httpx.Response:
        """Answer each call after `delay`, counting the calls in flight."""
        paths.append(request.url.path)
        peak[0] += 1
        peak[1] = max(peak)
        await asyncio.sleep(delay)
        peak[0] -= 1
        return httpx.Response(200, json={})

    proxy = LiteLlmProxyClient(
        base_url="http://localhost:4000",
        master_key="sk-master",
        http=httpx.AsyncClient(transport=httpx.MockTransport(respond)),
    )
    return proxy, paths, peak


async def test_a_reprobes_gateway_deletes_share_the_reads_gate(
    client: httpx.AsyncClient, users: dict[str, str], session, api_app, beside
) -> None:
    """Greptile, PR 1906: a re-probe deletes a disappeared model's deployment under
    the read's gate too, so it never overlaps a peer's registration (2026-10-05)."""
    import dataclasses

    from sqlalchemy.ext.asyncio import async_sessionmaker

    from ge_api.db.session import SESSION_AUTOFLUSH

    first = await _public_endpoint(client, users, api_app)
    second = await _second_public_endpoint(client, users, api_app)
    for endpoint_id in (first, second):
        await _backdate_probe(session, endpoint_id, timedelta(minutes=31))
    swapped = json.loads(json.dumps(LLAMA_CPP_MODELS))
    swapped["data"][0]["id"] = "unsloth/Other-Model-GGUF"
    routes = {**LLAMA_CPP_ROUTES, ("GET", "/v1/models"): (200, swapped)}
    api_app.state.endpoint_transport = _TwoHosts(
        {
            "models.example.com": FakeServer(routes),
            "second.example.com": FakeServer(routes),
        }
    )
    # Two sessions open at once on the test's one connection cannot nest savepoints.
    api_app.state.sessionmaker = async_sessionmaker(
        bind=await session.connection(),
        expire_on_commit=False,
        autoflush=SESSION_AUTOFLUSH,
        join_transaction_mode="rollback_only",
    )
    proxy, paths, peak = _overlap_proxy(delay=0.05)
    services = api_app.state.services
    api_app.state.services = dataclasses.replace(services, litellm_proxy=proxy)
    try:
        roster = await client.get("/agents", headers=as_user(users["contributor"]))
        await beside()
    finally:
        api_app.state.services = services

    assert roster.status_code == 200, roster.text
    assert paths.count("/model/delete") == 2, paths
    assert paths.count("/model/update") == 2, paths
    assert peak[1] == 1


async def test_two_reads_reprobes_share_one_gate_through_a_plain_defer(
    client: httpx.AsyncClient, users: dict[str, str], session, api_app, beside
) -> None:
    """Gitar, PR 1906: re-probes queued by two separate reads share one gate;
    any callable taking `(fn, *args)` defers them, not only FastAPI's tasks."""
    import dataclasses

    from sqlalchemy.ext.asyncio import async_sessionmaker

    from ge_api.db.background import drain_beside
    from ge_api.db.session import SESSION_AUTOFLUSH
    from ge_api.services import endpoints as endpoints_service

    first = await _public_endpoint(client, users, api_app)
    second = await _second_public_endpoint(client, users, api_app)
    swapped = json.loads(json.dumps(LLAMA_CPP_MODELS))
    swapped["data"][0]["id"] = "unsloth/Other-Model-GGUF"
    routes = {**LLAMA_CPP_ROUTES, ("GET", "/v1/models"): (200, swapped)}
    api_app.state.endpoint_transport = _TwoHosts(
        {
            "models.example.com": FakeServer(routes),
            "second.example.com": FakeServer(routes),
        }
    )
    # Two sessions open at once on the test's one connection cannot nest savepoints.
    api_app.state.sessionmaker = async_sessionmaker(
        bind=await session.connection(),
        expire_on_commit=False,
        autoflush=SESSION_AUTOFLUSH,
        join_transaction_mode="rollback_only",
    )
    proxy, paths, peak = _overlap_proxy(delay=0.05)
    services = api_app.state.services
    queued: list[tuple] = []
    started = []
    for endpoint_id in (first, second):
        await _backdate_probe(session, endpoint_id, timedelta(minutes=31))
        started.append(
            await endpoints_service.reprobe_stale_endpoints(
                session,
                services.secrets,
                services.settings,
                proxy,
                user_id=users["contributor"],
                defer=lambda fn, *args: queued.append((fn, args)),
                sessions=api_app.state.sessionmaker,
                transport=api_app.state.endpoint_transport,
                resolver=api_app.state.endpoint_resolver,
            )
        )
    api_app.state.services = dataclasses.replace(services, litellm_proxy=proxy)
    try:
        for fn, args in queued:
            await fn(*args)
        await drain_beside()
    finally:
        api_app.state.services = services

    # The read writes no claim, so the second read queues both endpoints; the first
    # endpoint's claim stops its second task before it probes (ticket 39).
    assert started == [1, 2]
    hosts = api_app.state.endpoint_transport.servers.values()
    assert [sum(call[2] == "/v1/models" for call in s.calls) for s in hosts] == [1, 1]
    assert paths.count("/model/delete") == 2, paths
    assert peak[1] == 1


async def test_an_unexpected_reprobe_error_leaves_a_reason_for_its_owner(
    client: httpx.AsyncClient,
    users: dict[str, str],
    session,
    api_app,
    beside,
    monkeypatch,
) -> None:
    """Gitar, PR 1906: a re-probe that ends in an unexpected error leaves a reason,
    so later reads stop queuing it until its owner refreshes the endpoint."""
    from fastapi import BackgroundTasks

    from ge_api.services import endpoints as endpoints_service

    endpoint_id = await _public_endpoint(client, users, api_app)
    await _backdate_probe(session, endpoint_id, timedelta(minutes=31))

    async def unexpected(*args, **kwargs):
        """Fail the way no probe path expects."""
        raise RuntimeError("unexpected")

    monkeypatch.setattr(endpoints_service, "probe_endpoint", unexpected)
    roster = await client.get("/agents", headers=as_user(users["contributor"]))
    await beside()

    assert roster.status_code == 200, roster.text
    session.expire_all()
    held = await read_endpoint(
        session, endpoint_id=UUID(endpoint_id), user_id=users["contributor"]
    )
    assert held.probe_reason == "the background re-check failed; refresh models"
    # With the claim cleared, only the stored reason stops a second probe.
    await _claim_reprobe(session, endpoint_id, None)
    again = BackgroundTasks()
    started = await endpoints_service.reprobe_stale_endpoints(
        session,
        api_app.state.services.secrets,
        api_app.state.services.settings,
        api_app.state.services.litellm_proxy,
        user_id=users["contributor"],
        defer=again.add_task,
        sessions=api_app.state.sessionmaker,
    )
    assert started == 0


# -- alias carries the quant (self-hosted alias quant plan) -------------------

STUDIO_FIXTURES = (
    Path(__file__).parents[3] / "packages" / "ge-core" / "tests" / "fixtures"
)
# Recorded from Studio 2026.9.4 on 2026-09-15 (test_self_hosted_probe
# UNSLOTH_STUDIO_MODELS); only the bearer token was removed.
RECORDED_STUDIO_MODELS: dict[str, Any] = {
    "data": [
        {
            "id": "unsloth/Qwen3.8-Flash-Next-GGUF",
            "object": "model",
            "created": 1789496797,
            "owned_by": "unsloth-studio",
            "loaded": False,
            "quant": "UD-IQ1_M",
            "display_name": "Qwen3.8-Flash-Next-GGUF",
        },
        {
            "id": "lmstudio-community/Qwen3.8-27B-MLX-4bit",
            "object": "model",
            "created": 1789496797,
            "owned_by": "unsloth-studio",
            "loaded": False,
            "display_name": "Qwen3.8-27B-MLX-4bit",
        },
    ]
}
QWEN = "unsloth/Qwen3.8-Flash-Next-GGUF"


def _recorded_status(name: str) -> dict[str, Any]:
    return json.loads((STUDIO_FIXTURES / "studio_control" / name).read_text())


def _studio_server(models: dict[str, Any], status: str = "v1_status_idle.json"):
    return FakeServer(
        {
            ("GET", "/v1/status"): (200, _recorded_status(status)),
            ("GET", "/v1/models"): (200, models),
            ("POST", "/v1/messages"): (400, {}),
        }
    )


def _with_quant(quant: str, *, models: dict[str, Any] | None = None) -> dict:
    changed = json.loads(json.dumps(models or RECORDED_STUDIO_MODELS))
    changed["data"][0]["quant"] = quant
    return changed


async def _studio_endpoint(client, api_app, headers, models=None) -> str:
    api_app.state.endpoint_resolver = FakeResolver({"models.example.com": ("1.1.1.1",)})
    api_app.state.endpoint_transport = _studio_server(models or RECORDED_STUDIO_MODELS)
    created = await client.post(
        "/settings/endpoints",
        json={
            "label": "Unsloth Studio",
            "access": "public_url",
            "public_url": "https://models.example.com",
            "upstream_api_key": "sk-unsloth-" + "0" * 32,
        },
        headers=headers,
    )
    assert created.status_code == 201, created.text
    return created.json()["endpoint"]["endpoint_id"]


async def _refresh_models(client, endpoint_id, headers) -> dict[str, dict]:
    refreshed = await client.post(
        f"/settings/endpoints/{endpoint_id}/refresh", headers=headers
    )
    assert refreshed.status_code == 200, refreshed.text
    return {model["model_id"]: model for model in refreshed.json()["models"]}


def _serve(api_app, models: dict[str, Any]) -> None:
    api_app.state.endpoint_transport.routes[("GET", "/v1/models")] = (200, models)


def _expected(endpoint_id: str, model_id: str, quant: str | None, **kw) -> str:
    from ge_core.models.self_hosted import gateway_alias

    return gateway_alias(UUID(endpoint_id), model_id, quant, **kw)


def _registered(seen, alias: str) -> list[int]:
    return [
        index
        for index, (path, body) in enumerate(seen)
        if path in {"/model/new", "/model/update"} and body.get("model_name") == alias
    ]


def _deleted(seen, alias: str) -> list[int]:
    return [
        index
        for index, (path, body) in enumerate(seen)
        if path == "/model/delete" and body.get("id") == alias
    ]


async def _running_job_on(session, alias: str, users) -> UUID:
    """An admitted job's route as `PlatformGatewayIntent.route_row` writes it."""
    from uuid import uuid4

    from ge_api.db.tables import JobGatewayRoute, JobSubmission
    from ge_core.ports.runner import RunStatus

    job_id = uuid4()
    session.add(
        JobSubmission(
            job_id=job_id,
            kind="harbor_run",
            status=RunStatus.RUNNING,
            environment="gcpbatch",
            submitted_by=users["contributor"],
            harbor_job_config={
                "n_attempts": 1,
                "agents": [{"name": "goose", "model_name": f"openai/{alias}"}],
            },
            max_attempts=3,
            workflow_run_id=f"test-run-{job_id}",
            gateway_route=JobGatewayRoute(
                gateway_id="https://gateway.example",
                key_alias=f"ge-job-{job_id}",
                model=alias,
                model_quantization="UD-IQ1_M",
                protocol="openai_compatible",
                secret_ref=f"secret://gateway/{job_id}",
            ),
        )
    )
    await session.commit()
    return job_id


async def test_a_new_studio_model_gets_a_quant_alias(
    client: httpx.AsyncClient, users: dict[str, str], api_app
) -> None:
    headers = as_user(users["contributor"])
    endpoint_id = await _studio_endpoint(client, api_app, headers)
    models = await _refresh_models(client, endpoint_id, headers)
    prefix = f"sh-{endpoint_id.replace('-', '')[:8]}"
    assert models[QWEN]["gateway_alias"] == (
        f"{prefix}-unsloth-qwen3.8-flash-next-gguf-ud-iq1-m"
    )
    mlx = models["lmstudio-community/Qwen3.8-27B-MLX-4bit"]
    assert mlx["gateway_alias"] == f"{prefix}-lmstudio-community-qwen3.8-27b-mlx-4bit"


async def test_a_build_change_re_aliases_the_row_and_moves_the_gateway_deployment(
    client: httpx.AsyncClient, users: dict[str, str], api_app, relay_services
) -> None:
    headers = as_user(users["contributor"])
    endpoint_id = await _studio_endpoint(client, api_app, headers)
    old = (await _refresh_models(client, endpoint_id, headers))[QWEN]["gateway_alias"]
    relay_services.clear()
    _serve(api_app, _with_quant("UD-Q4_K_XL"))
    moved = (await _refresh_models(client, endpoint_id, headers))[QWEN]
    assert moved["gateway_alias"] == _expected(endpoint_id, QWEN, "UD-Q4_K_XL")
    assert moved["quantization"] == "UD-Q4_K_XL"
    added, deleted = (
        _registered(relay_services, moved["gateway_alias"]),
        _deleted(relay_services, old),
    )
    assert added and deleted and max(added) < min(deleted)


async def test_a_build_change_waits_while_a_running_job_holds_the_old_alias(
    client: httpx.AsyncClient, users: dict[str, str], api_app, relay_services, session
) -> None:
    from datetime import UTC, datetime

    from ge_api.db.tables import JobGatewayRoute

    headers = as_user(users["contributor"])
    endpoint_id = await _studio_endpoint(client, api_app, headers)
    old = (await _refresh_models(client, endpoint_id, headers))[QWEN]["gateway_alias"]
    job_id = await _running_job_on(session, old, users)
    relay_services.clear()
    _serve(api_app, _with_quant("UD-Q4_K_XL"))
    held = (await _refresh_models(client, endpoint_id, headers))[QWEN]
    # The running job's key is scoped to the old name; renaming would cut it off.
    assert held["gateway_alias"] == old and held["quantization"] == "UD-Q4_K_XL"
    assert not _deleted(relay_services, old)

    route = await session.get(JobGatewayRoute, job_id)
    assert route is not None
    route.released_at = datetime.now(UTC)
    await session.commit()
    released = (await _refresh_models(client, endpoint_id, headers))[QWEN]
    assert released["gateway_alias"] == _expected(endpoint_id, QWEN, "UD-Q4_K_XL")
    assert _deleted(relay_services, old)


async def test_reloading_the_previous_variant_restores_its_alias(
    client: httpx.AsyncClient, users: dict[str, str], api_app
) -> None:
    headers = as_user(users["contributor"])
    endpoint_id = await _studio_endpoint(client, api_app, headers)
    first = (await _refresh_models(client, endpoint_id, headers))[QWEN]["gateway_alias"]
    _serve(api_app, _with_quant("UD-Q4_K_XL"))
    other = (await _refresh_models(client, endpoint_id, headers))[QWEN]["gateway_alias"]
    _serve(api_app, RECORDED_STUDIO_MODELS)
    back = (await _refresh_models(client, endpoint_id, headers))[QWEN]["gateway_alias"]
    assert other != first and back == first


async def test_a_declared_quant_re_aliases_on_the_next_refresh(
    client: httpx.AsyncClient, users: dict[str, str], api_app
) -> None:
    headers = as_user(users["contributor"])
    # The recorded row with `quant` absent, as Studio sends for an unresolved build.
    bare = json.loads(json.dumps(RECORDED_STUDIO_MODELS))
    del bare["data"][0]["quant"]
    endpoint_id = await _studio_endpoint(client, api_app, headers, models=bare)
    alias = (await _refresh_models(client, endpoint_id, headers))[QWEN]["gateway_alias"]
    assert alias == _expected(endpoint_id, QWEN, None)
    declared = await client.patch(
        f"/settings/endpoints/{endpoint_id}/models/{alias}",
        json={"declared_quantization": "ud-iq1_m"},
        headers=headers,
    )
    assert declared.status_code == 200, declared.text
    renamed = (await _refresh_models(client, endpoint_id, headers))[QWEN]
    assert renamed["gateway_alias"] == _expected(endpoint_id, QWEN, "UD-IQ1_M")
    assert renamed["quantization_source"] == "declared"


async def test_a_readable_alias_held_by_another_endpoint_gets_a_digest(
    client: httpx.AsyncClient, users: dict[str, str], api_app, session
) -> None:
    from datetime import UTC, datetime

    from ge_api.db.tables import EndpointModel, ModelEndpoint
    from ge_core.models.self_hosted import EndpointAccess, EndpointStatus

    headers = as_user(users["contributor"])
    endpoint_id = await _studio_endpoint(client, api_app, headers)
    await _refresh_models(client, endpoint_id, headers)
    wanted = _expected(endpoint_id, QWEN, "UD-Q4_K_XL")
    # Another endpoint whose 8-hex prefix collides already holds that name.
    other = ModelEndpoint(
        user_id=users["contributor"],
        label="collider",
        access=EndpointAccess.PUBLIC_URL,
        public_url="https://other.example.com",
        status=EndpointStatus.CONNECTED,
    )
    session.add(other)
    await session.flush()
    session.add(
        EndpointModel(
            endpoint_id=other.endpoint_id,
            model_id=QWEN,
            display_name="collider",
            gateway_alias=wanted,
            seen_at=datetime.now(UTC),
        )
    )
    await session.commit()
    _serve(api_app, _with_quant("UD-Q4_K_XL"))
    moved = (await _refresh_models(client, endpoint_id, headers))[QWEN]
    assert moved["gateway_alias"] != wanted
    assert moved["gateway_alias"] == _expected(
        endpoint_id, QWEN, "UD-Q4_K_XL", taken={wanted}
    )


async def test_a_freed_base_does_not_rename_a_row_whose_build_did_not_change(
    client: httpx.AsyncClient, users: dict[str, str], api_app
) -> None:
    headers = as_user(users["contributor"])
    # Two ids that slug alike, shaped as the recorded catalog row.
    twins = json.loads(json.dumps(RECORDED_STUDIO_MODELS))
    upper = dict(twins["data"][0], id="Unsloth/Qwen3.8-Flash-Next-GGUF")
    twins["data"] = [upper, twins["data"][0]]
    endpoint_id = await _studio_endpoint(client, api_app, headers, models=twins)
    first = await _refresh_models(client, endpoint_id, headers)
    holder, twin = first[upper["id"]]["gateway_alias"], first[QWEN]["gateway_alias"]
    assert twin.startswith(f"{holder}-")
    moved_build = json.loads(json.dumps(twins))
    moved_build["data"][0]["quant"] = "UD-Q4_K_XL"
    _serve(api_app, moved_build)
    second = await _refresh_models(client, endpoint_id, headers)
    third = await _refresh_models(client, endpoint_id, headers)
    assert second[upper["id"]]["gateway_alias"] != holder
    # The twin's build never changed, so it keeps its name though the base freed.
    assert second[QWEN]["gateway_alias"] == twin == third[QWEN]["gateway_alias"]


async def _make_legacy(session, endpoint_id: str, *, certified: bool) -> str:
    from datetime import UTC, datetime

    from ge_api.db.tables import EndpointModel
    from ge_core.models.self_hosted import legacy_gateway_alias

    legacy = legacy_gateway_alias(UUID(endpoint_id), QWEN)
    row = await session.get(EndpointModel, (UUID(endpoint_id), QWEN))
    assert row is not None
    row.gateway_alias = legacy
    row.judge_certified_at = datetime.now(UTC) if certified else None
    await session.commit()
    return legacy


async def test_a_legacy_row_moves_to_the_quant_alias_and_keeps_its_old_name_registered(
    client: httpx.AsyncClient, users: dict[str, str], api_app, relay_services, session
) -> None:
    from ge_api.db.tables import EndpointModel

    headers = as_user(users["contributor"])
    endpoint_id = await _studio_endpoint(client, api_app, headers)
    await _refresh_models(client, endpoint_id, headers)
    legacy = await _make_legacy(session, endpoint_id, certified=True)
    assert legacy.endswith("-bf0e9c66")
    relay_services.clear()
    moved = (await _refresh_models(client, endpoint_id, headers))[QWEN]
    assert moved["gateway_alias"] == _expected(endpoint_id, QWEN, "UD-IQ1_M")
    assert moved["judge_certified"] is True
    assert _registered(relay_services, moved["gateway_alias"])
    assert not _deleted(relay_services, legacy)
    session.expire_all()
    row = await session.get(EndpointModel, (UUID(endpoint_id), QWEN))
    assert row is not None and row.legacy_gateway_alias == legacy


async def test_a_refused_new_alias_keeps_the_old_names_and_deletes_nothing(
    client: httpx.AsyncClient, users: dict[str, str], api_app, relay_services, session,
    monkeypatch,
) -> None:  # fmt: skip
    """Review: the rename rollback had no test; a refused registration leaves the
    row on the names the gateway still holds."""
    from ge_api.db.tables import EndpointModel
    from ge_core.adapters.litellm_proxy import LiteLlmProxyError

    headers = as_user(users["contributor"])
    endpoint_id = await _studio_endpoint(client, api_app, headers)
    old = (await _refresh_models(client, endpoint_id, headers))[QWEN]["gateway_alias"]
    new = _expected(endpoint_id, QWEN, "UD-Q4_K_XL")
    add = LiteLlmProxyClient.add_model

    async def refuse_new(self, registration):
        if registration.payload()["model_name"] == new:
            raise LiteLlmProxyError("db")
        return await add(self, registration)

    monkeypatch.setattr(LiteLlmProxyClient, "add_model", refuse_new)
    relay_services.clear()
    _serve(api_app, _with_quant("UD-Q4_K_XL"))
    await client.post(f"/settings/endpoints/{endpoint_id}/refresh", headers=headers)

    session.expire_all()
    row = await session.get(EndpointModel, (UUID(endpoint_id), QWEN))
    assert row is not None and row.gateway_alias == old
    assert not _deleted(relay_services, old)


async def test_a_retired_name_the_gateway_keeps_stays_on_the_row_for_revoke(
    client: httpx.AsyncClient, users: dict[str, str], api_app, relay_services, session,
    monkeypatch,
) -> None:  # fmt: skip
    """Review: a failed delete of the retired name only logged, leaving a gateway
    deployment with the user's upstream key that no row or revoke named."""
    from ge_api.db.tables import EndpointModel
    from ge_core.adapters.litellm_proxy import LiteLlmProxyError

    headers = as_user(users["contributor"])
    endpoint_id = await _studio_endpoint(client, api_app, headers)
    old = (await _refresh_models(client, endpoint_id, headers))[QWEN]["gateway_alias"]
    delete = LiteLlmProxyClient.delete_model

    async def keep_old(self, alias):
        if alias == old:
            raise LiteLlmProxyError("timeout")
        return await delete(self, alias)

    monkeypatch.setattr(LiteLlmProxyClient, "delete_model", keep_old)
    _serve(api_app, _with_quant("UD-Q4_K_XL"))
    moved = (await _refresh_models(client, endpoint_id, headers))[QWEN]

    assert moved["gateway_alias"] == _expected(endpoint_id, QWEN, "UD-Q4_K_XL")
    session.expire_all()
    row = await session.get(EndpointModel, (UUID(endpoint_id), QWEN))
    assert row is not None and row.legacy_gateway_alias == old


async def test_two_kept_names_undo_the_rename_and_retire_the_new_one(
    client: httpx.AsyncClient, users: dict[str, str], api_app, relay_services, session,
    monkeypatch,
) -> None:  # fmt: skip
    from ge_api.db.tables import EndpointModel
    from ge_core.adapters.litellm_proxy import LiteLlmProxyError

    headers = as_user(users["contributor"])
    endpoint_id = await _studio_endpoint(client, api_app, headers)
    await _refresh_models(client, endpoint_id, headers)
    legacy = await _make_legacy(session, endpoint_id, certified=True)
    quant = (await _refresh_models(client, endpoint_id, headers))[QWEN]["gateway_alias"]
    delete = LiteLlmProxyClient.delete_model

    async def keep_both(self, alias):
        if alias in {legacy, quant}:
            raise LiteLlmProxyError("timeout")
        return await delete(self, alias)

    monkeypatch.setattr(LiteLlmProxyClient, "delete_model", keep_both)
    relay_services.clear()
    _serve(api_app, _with_quant("UD-Q4_K_XL"))
    await _refresh_models(client, endpoint_id, headers)

    session.expire_all()
    row = await session.get(EndpointModel, (UUID(endpoint_id), QWEN))
    assert row is not None
    assert (row.gateway_alias, row.legacy_gateway_alias) == (quant, legacy)
    assert _deleted(relay_services, _expected(endpoint_id, QWEN, "UD-Q4_K_XL"))


async def test_revoke_deletes_both_names(
    client: httpx.AsyncClient, users: dict[str, str], api_app, relay_services, session
) -> None:
    headers = as_user(users["contributor"])
    endpoint_id = await _studio_endpoint(client, api_app, headers)
    await _refresh_models(client, endpoint_id, headers)
    legacy = await _make_legacy(session, endpoint_id, certified=False)
    current = (await _refresh_models(client, endpoint_id, headers))[QWEN]
    assert current["gateway_alias"] != legacy
    relay_services.clear()
    revoked = await client.delete(f"/settings/endpoints/{endpoint_id}", headers=headers)
    assert revoked.status_code == 200, revoked.text
    assert _deleted(relay_services, legacy)
    assert _deleted(relay_services, current["gateway_alias"])


async def test_the_self_hosted_catalog_emits_derived_efforts(
    client: httpx.AsyncClient, users: dict[str, str], api_app, session
) -> None:
    from ge_api.services.endpoints import endpoint_catalog

    headers = as_user(users["contributor"])
    endpoint_id = await _studio_endpoint(client, api_app, headers)
    api_app.state.endpoint_transport = _studio_server(
        RECORDED_STUDIO_MODELS, "v1_status_loaded.json"
    )
    models = await _refresh_models(client, endpoint_id, headers)
    assert models[QWEN]["reasoning_efforts"] == ["low", "medium", "high", "xhigh"]
    assert models[QWEN]["default_reasoning_effort"] is None

    async def qwen_entry():
        catalog = await endpoint_catalog(session, user_id=users["contributor"])
        alias = models[QWEN]["gateway_alias"]
        return next(m for m in catalog.models if m.provider_model_id == alias)

    entry = await qwen_entry()
    assert entry.efforts == ("low", "medium", "high", "xhigh")
    assert entry.default_effort is None
    # Idle again: Studio reports reasoning only for the loaded model, so the
    # last stated tiers are kept, as `supports_reasoning` is.
    api_app.state.endpoint_transport = _studio_server(RECORDED_STUDIO_MODELS)
    await _refresh_models(client, endpoint_id, headers)
    session.expire_all()
    assert (await qwen_entry()).efforts == ("low", "medium", "high", "xhigh")


async def test_held_aliases_are_read_for_more_names_than_a_driver_binds(
    session,
) -> None:
    """No undated cap (Code rule 12): an endpoint listing 20,000 models still refreshes;
    asyncpg refuses more than 32,767 bound arguments, so the names go as one array."""
    from ge_api.services.endpoints import _aliases_held

    assert await _aliases_held(session, {f"sh-held-{n}" for n in range(20000)}) == set()


async def test_seventeen_stated_effort_levels_are_saved_whole(
    client: httpx.AsyncClient, users: dict[str, str], api_app
) -> None:
    """No undated cap (Code rule 12): a server stating 17 levels, one past the old
    sixteen, saves all of them."""
    headers = as_user(users["contributor"])
    endpoint_id = await _studio_endpoint(client, api_app, headers)
    api_app.state.endpoint_transport = _studio_server(
        RECORDED_STUDIO_MODELS, "v1_status_loaded.json"
    )
    levels = [f"level-{index}" for index in range(17)]
    status = _recorded_status("v1_status_loaded.json")
    status["reasoning_effort_levels"] = levels
    api_app.state.endpoint_transport.routes[("GET", "/v1/status")] = (200, status)

    models = await _refresh_models(client, endpoint_id, headers)

    assert models[QWEN]["reasoning_efforts"] == levels


async def test_a_probe_past_the_old_length_bounds_is_saved_whole(
    client: httpx.AsyncClient, users: dict[str, str], api_app, session
) -> None:
    """No undated cap (Code rule 12): a 2,600-character id and a 101-character load
    setting, each past an old bound, go from the probe through the insert whole; the
    status's arguments stay within the copied byte budget."""
    from ge_api.db.tables import EndpointModel
    from ge_core.models.self_hosted import MODEL_ID_MAX_BYTES

    headers = as_user(users["contributor"])
    endpoint_id = await _studio_endpoint(client, api_app, headers)
    long_id = "m" * MODEL_ID_MAX_BYTES
    models = json.loads(json.dumps(RECORDED_STUDIO_MODELS))
    models["data"].append({"id": long_id, "object": "model"})
    api_app.state.endpoint_transport = _studio_server(models, "v1_status_loaded.json")
    status = _recorded_status("v1_status_loaded.json")
    status.update(
        cache_type_kv="k" * 101,
        requested_llama_extra_args=["--x", "a" * 30_000],
    )
    api_app.state.endpoint_transport.routes[("GET", "/v1/status")] = (200, status)

    saved = await _refresh_models(client, endpoint_id, headers)

    assert long_id in saved
    row = await session.get(EndpointModel, (UUID(endpoint_id), QWEN))
    assert row is not None
    assert row.load_settings["cache_type_kv"] == "k" * 101
    assert row.load_settings["llama_extra_args"] == ("--x", "a" * 30_000)


async def test_changed_effort_levels_void_judge_certification(
    client: httpx.AsyncClient, users: dict[str, str], api_app, session
) -> None:
    from datetime import UTC, datetime

    from ge_api.db.tables import EndpointModel

    headers = as_user(users["contributor"])
    endpoint_id = await _studio_endpoint(client, api_app, headers)
    api_app.state.endpoint_transport = _studio_server(
        RECORDED_STUDIO_MODELS, "v1_status_loaded.json"
    )
    await _refresh_models(client, endpoint_id, headers)
    row = await session.get(EndpointModel, (UUID(endpoint_id), QWEN))
    assert row is not None
    row.judge_certified_at = datetime.now(UTC)
    await session.commit()
    fewer = _recorded_status("v1_status_loaded.json")
    fewer["reasoning_effort_levels"] = ["low", "high"]
    api_app.state.endpoint_transport.routes[("GET", "/v1/status")] = (200, fewer)
    models = await _refresh_models(client, endpoint_id, headers)
    assert models[QWEN]["reasoning_efforts"] == ["low", "high"]
    assert models[QWEN]["judge_certified"] is False


async def test_an_over_budget_model_keeps_its_new_build_and_states_no_tiers(
    client: httpx.AsyncClient, users: dict[str, str], api_app, session
) -> None:
    """A model whose copied facts pass the byte budget still reports its build, and
    states no effort tiers, so a refresh moves the row and voids the certification."""
    from datetime import UTC, datetime

    from ge_api.db.tables import EndpointModel

    headers = as_user(users["contributor"])
    endpoint_id = await _studio_endpoint(client, api_app, headers)
    api_app.state.endpoint_transport = _studio_server(
        RECORDED_STUDIO_MODELS, "v1_status_loaded.json"
    )
    await _refresh_models(client, endpoint_id, headers)
    row = await session.get(EndpointModel, (UUID(endpoint_id), QWEN))
    assert row is not None
    row.quantization = "Q4_K_M"
    row.reasoning_efforts = ["low", "high"]
    row.judge_certified_at = datetime.now(UTC)
    await session.commit()
    over = _recorded_status("v1_status_loaded.json")
    over["gguf_variant"] = "Q8_0"
    # Distinct 99-character labels: each one parses, and together they pass the budget.
    levels = [f"l{n:03d}" + "x" * 95 for n in range(400)]
    over["reasoning_effort_levels"] = levels
    parsed = self_hosted_probe._efforts(levels)
    assert parsed is not None and len(parsed) == 400
    assert over_copied_budget(parsed)
    api_app.state.endpoint_transport.routes[("GET", "/v1/status")] = (200, over)

    models = await _refresh_models(client, endpoint_id, headers)

    await session.refresh(row)
    assert row.quantization == "Q8_0"
    assert row.reasoning_efforts == []
    assert row.copied_over_budget is True
    assert row.judge_certified_at is None
    assert models[QWEN]["reasoning_efforts"] == []


async def test_a_report_grown_past_the_budget_clears_the_stored_settings_and_marks_it(
    client: httpx.AsyncClient, users: dict[str, str], api_app, session
) -> None:
    """A report grown past the budget clears the stored settings and marks the row; a
    later in-budget report stores its settings and clears the mark."""
    from ge_api.db.tables import EndpointModel

    headers = as_user(users["contributor"])
    endpoint_id = await _studio_endpoint(client, api_app, headers)
    status = _recorded_status("v1_status_loaded.json")
    status.update(cache_type_kv="q8_0", requested_llama_extra_args=["--old"])
    api_app.state.endpoint_transport = _studio_server(
        RECORDED_STUDIO_MODELS, "v1_status_loaded.json"
    )
    api_app.state.endpoint_transport.routes[("GET", "/v1/status")] = (200, status)
    await _refresh_models(client, endpoint_id, headers)
    row = await session.get(EndpointModel, (UUID(endpoint_id), QWEN))
    assert row is not None and row.copied_over_budget is False
    assert row.load_settings["llama_extra_args"] == ("--old",)

    status["requested_llama_extra_args"] = ["--x", "a" * 40_000]
    await _refresh_models(client, endpoint_id, headers)
    await session.refresh(row)
    assert row.load_settings == {}
    assert row.copied_over_budget is True

    status["requested_llama_extra_args"] = ["--new"]
    await _refresh_models(client, endpoint_id, headers)
    await session.refresh(row)
    assert row.load_settings["llama_extra_args"] == ("--new",)
    assert row.copied_over_budget is False


async def test_a_refresh_with_another_model_active_keeps_an_inactive_models_mark(
    client: httpx.AsyncClient, users: dict[str, str], api_app, session
) -> None:
    """An inactive model's probe reports no settings and no over-budget flag, which
    says nothing about its arguments, so the mark an earlier report set stands."""
    from ge_api.db.tables import EndpointModel

    other = "unsloth/Other-GGUF"
    models = json.loads(json.dumps(RECORDED_STUDIO_MODELS))
    models["data"].append(dict(models["data"][0], id=other, display_name="Other-GGUF"))
    headers = as_user(users["contributor"])
    endpoint_id = await _studio_endpoint(client, api_app, headers, models=models)
    status = _recorded_status("v1_status_loaded.json")
    status["requested_llama_extra_args"] = ["--x", "a" * 40_000]
    api_app.state.endpoint_transport = _studio_server(models, "v1_status_loaded.json")
    api_app.state.endpoint_transport.routes[("GET", "/v1/status")] = (200, status)
    await _refresh_models(client, endpoint_id, headers)
    marked = await session.get(EndpointModel, (UUID(endpoint_id), QWEN))
    assert marked is not None and marked.copied_over_budget is True

    status.update(active_model=other, model_identifier=other)
    status["requested_llama_extra_args"] = ["--new"]
    await _refresh_models(client, endpoint_id, headers)

    await session.refresh(marked)
    assert marked.copied_over_budget is True
    assert marked.load_settings == {}
    active = await session.get(EndpointModel, (UUID(endpoint_id), other))
    assert active is not None and active.copied_over_budget is False
    assert active.load_settings["llama_extra_args"] == ("--new",)


# -- Sampling set by the owner -----------------------------------------------


def _registered_params(seen, alias: str) -> dict[str, Any]:
    """The `litellm_params` of the last deployment registration for `alias`."""
    bodies = [
        body
        for path, body in seen
        if path == "/model/new" and body["model_name"] == alias
    ]
    return bodies[-1]["litellm_params"]


async def test_setting_sampling_stores_it_and_re_registers_the_deployment(
    client: httpx.AsyncClient, users: dict[str, str], api_app, relay_services
) -> None:
    """A save stores the values, registers them in `litellm_params` and keeps every
    other param."""
    headers = as_user(users["contributor"])
    endpoint_id, alias = await _registered_studio_alias(client, api_app, headers)
    before = _registered_params(relay_services, alias)
    assert not {"temperature", "top_p", "top_k"} & set(before)

    saved = await client.put(
        f"/settings/endpoints/{endpoint_id}/models/{alias}/sampling",
        json={"sampling": {"temperature": 0.6, "top_p": 0.95}},
        headers=headers,
    )

    assert saved.status_code == 200, saved.text
    assert saved.json()["sampling"] == {"temperature": 0.6, "top_p": 0.95}
    params = _registered_params(relay_services, alias)
    assert params["temperature"] == 0.6
    assert params["top_p"] == 0.95
    assert "top_k" not in params
    assert {key: params[key] for key in before} == before
    listed = await client.get("/settings/endpoints", headers=headers)
    (model,) = listed.json()[0]["models"]
    assert model["sampling"] == {"temperature": 0.6, "top_p": 0.95}


async def test_a_model_read_lists_the_sampling_fields_the_registry_holds(
    client: httpx.AsyncClient, users: dict[str, str], api_app
) -> None:
    """Every model read returns the registry rows the web renders fields from."""
    headers = as_user(users["contributor"])
    await _registered_studio_alias(client, api_app, headers)
    listed = await client.get("/settings/endpoints", headers=headers)
    (model,) = listed.json()[0]["models"]
    assert model["sampling"] is None
    fields = {field["name"]: field for field in model["sampling_fields"]}
    assert list(fields) == ["temperature", "top_p", "top_k"]
    assert fields["temperature"]["minimum"] == 0
    assert fields["temperature"]["maximum"] == 2
    assert fields["top_p"]["exclusive_minimum"] is True
    assert fields["top_k"]["kind"] == "int"
    assert fields["top_k"]["protocols"] == ["openai_compatible"]


def _nemotron_status() -> dict[str, Any]:
    """The recorded loaded status with the reasoning facts Studio stated for the
    Nemotron build on 2026-10-06 (`reasoning_style` enable_thinking, no levels)."""
    status = _recorded_status("v1_status_loaded.json")
    status["reasoning_style"] = "enable_thinking"
    status["reasoning_effort_levels"] = []
    return status


def _last_registration(seen, alias: str) -> dict[str, Any]:
    """The `litellm_params` of the newest registration of `alias`, new or updated."""
    return seen[_registered(seen, alias)[-1]][1]["litellm_params"]


async def test_a_model_with_a_reported_switch_offers_reasoning_and_registers_it(
    client: httpx.AsyncClient, users: dict[str, str], api_app, relay_services
) -> None:
    """Once the server states its switch the model reads `on`, lists the field with
    both choices, and its entry sends the switch; saving `off` flips the entry."""
    headers = as_user(users["contributor"])
    endpoint_id = await _studio_endpoint(client, api_app, headers)
    api_app.state.endpoint_transport.routes[("GET", "/v1/status")] = (
        200,
        _nemotron_status(),
    )
    model = (await _refresh_models(client, endpoint_id, headers))[QWEN]
    alias = model["gateway_alias"]

    assert model["sampling"] == {"reasoning": "on"}
    fields = {field["name"]: field for field in model["sampling_fields"]}
    assert fields["reasoning"]["kind"] == "choice"
    assert fields["reasoning"]["choices"] == ["on", "off"]
    switch = {"chat_template_kwargs": {"enable_thinking": True}}
    assert _last_registration(relay_services, alias)["extra_body"] == switch

    saved = await client.put(
        f"/settings/endpoints/{endpoint_id}/models/{alias}/sampling",
        json={"sampling": {"temperature": 0.6, "reasoning": "off"}},
        headers=headers,
    )

    assert saved.status_code == 200, saved.text
    assert saved.json()["sampling"] == {"temperature": 0.6, "reasoning": "off"}
    params = _last_registration(relay_services, alias)
    assert params["extra_body"] == {"chat_template_kwargs": {"enable_thinking": False}}
    assert params["temperature"] == 0.6 and "reasoning" not in params


async def test_an_idle_refresh_keeps_the_reasoning_switch_last_stated(
    client: httpx.AsyncClient, users: dict[str, str], api_app
) -> None:
    """Studio states the switch only for the loaded model, and an idle status names
    a style with no reasoning: a refresh then keeps what the model last stated."""
    headers = as_user(users["contributor"])
    endpoint_id = await _studio_endpoint(client, api_app, headers)
    api_app.state.endpoint_transport.routes[("GET", "/v1/status")] = (
        200,
        _nemotron_status(),
    )
    await _refresh_models(client, endpoint_id, headers)
    saved = await client.put(
        f"/settings/endpoints/{endpoint_id}/models/"
        f"{_expected(endpoint_id, QWEN, 'UD-IQ1_M')}/sampling",
        json={"sampling": {"reasoning": "off"}},
        headers=headers,
    )
    assert saved.status_code == 200, saved.text

    api_app.state.endpoint_transport.routes[("GET", "/v1/status")] = (
        200,
        _recorded_status("v1_status_idle.json"),
    )
    idle = (await _refresh_models(client, endpoint_id, headers))[QWEN]

    assert idle["loaded"] is False
    assert idle["sampling"] == {"reasoning": "off"}
    fields = {field["name"]: field for field in idle["sampling_fields"]}
    assert fields["reasoning"]["choices"] == ["on", "off"]


async def test_a_newly_stated_switch_re_registers_without_undoing_certification(
    client: httpx.AsyncClient, users: dict[str, str], api_app, session, relay_services
) -> None:
    """A judge certified before the style column existed keeps its certification
    when the next refresh records the switch and re-registers the entry."""
    from datetime import UTC, datetime

    from ge_api.db.tables import EndpointModel

    headers = as_user(users["contributor"])
    endpoint_id = await _studio_endpoint(client, api_app, headers)
    api_app.state.endpoint_transport.routes[("GET", "/v1/status")] = (
        200,
        _nemotron_status(),
    )
    model = (await _refresh_models(client, endpoint_id, headers))[QWEN]
    row = await session.get(EndpointModel, (UUID(endpoint_id), QWEN))
    assert row is not None
    # The row as it stood before the migration: served the same, no style stored.
    row.reasoning_style = None
    row.reasoning_always_on = None
    row.judge_certified_at = datetime.now(UTC)
    await session.commit()
    registered = len(_registered(relay_services, model["gateway_alias"]))

    after = (await _refresh_models(client, endpoint_id, headers))[QWEN]

    assert after["judge_certified"] is True
    assert after["sampling"] == {"reasoning": "on"}
    assert len(_registered(relay_services, after["gateway_alias"])) > registered


async def test_clearing_a_sampling_value_removes_it_from_the_next_registration(
    client: httpx.AsyncClient, users: dict[str, str], api_app, relay_services
) -> None:
    """A null or omitted field is cleared in the row and in the next registration."""
    headers = as_user(users["contributor"])
    endpoint_id, alias = await _registered_studio_alias(client, api_app, headers)
    url = f"/settings/endpoints/{endpoint_id}/models/{alias}/sampling"
    await client.put(
        url, json={"sampling": {"temperature": 0.6, "top_k": 20}}, headers=headers
    )

    kept = await client.put(
        url, json={"sampling": {"temperature": None, "top_k": 20}}, headers=headers
    )
    assert kept.json()["sampling"] == {"top_k": 20}
    params = _registered_params(relay_services, alias)
    assert params["top_k"] == 20
    assert "temperature" not in params

    cleared = await client.put(url, json={"sampling": {}}, headers=headers)
    assert cleared.json()["sampling"] is None
    assert "top_k" not in _registered_params(relay_services, alias)


@pytest.mark.parametrize(
    ("sampling", "named"),
    [
        ({"temperature": 2.5}, "temperature"),
        ({"top_p": 0}, "top_p"),
        ({"top_k": -1}, "top_k"),
        ({"min_p": 0.05}, "min_p"),
    ],
)
async def test_a_sampling_value_outside_the_registry_is_refused_by_name(
    client: httpx.AsyncClient,
    users: dict[str, str],
    api_app,
    relay_services,
    sampling: dict[str, float],
    named: str,
) -> None:
    """A bad value is a 422 naming the field: no gateway call, nothing stored."""
    headers = as_user(users["contributor"])
    endpoint_id, alias = await _registered_studio_alias(client, api_app, headers)
    registrations = len(relay_services)

    refused = await client.put(
        f"/settings/endpoints/{endpoint_id}/models/{alias}/sampling",
        json={"sampling": sampling},
        headers=headers,
    )

    assert refused.status_code == 422
    assert named in refused.text
    assert len(relay_services) == registrations
    listed = await client.get("/settings/endpoints", headers=headers)
    assert listed.json()[0]["models"][0]["sampling"] is None


async def test_sampling_is_refused_on_another_users_model_and_an_unknown_alias(
    client: httpx.AsyncClient, users: dict[str, str], api_app
) -> None:
    """Another user's endpoint is 403 and an unknown alias is 404."""
    endpoint_id, alias = await _registered_studio_alias(
        client, api_app, as_user(users["contributor"])
    )
    other = await client.put(
        f"/settings/endpoints/{endpoint_id}/models/{alias}/sampling",
        json={"sampling": {"temperature": 0.6}},
        headers=as_user(users["admin"]),
    )
    assert other.status_code == 403
    unknown = await client.put(
        f"/settings/endpoints/{endpoint_id}/models/sh-00000000-missing/sampling",
        json={"sampling": {"temperature": 0.6}},
        headers=as_user(users["contributor"]),
    )
    assert unknown.status_code == 404


async def test_a_refresh_keeps_the_stored_sampling_and_registers_it_again(
    client: httpx.AsyncClient, users: dict[str, str], api_app, relay_services
) -> None:
    """A refresh neither drops the stored values nor registers without them."""
    headers = as_user(users["contributor"])
    endpoint_id, alias = await _registered_studio_alias(client, api_app, headers)
    await client.put(
        f"/settings/endpoints/{endpoint_id}/models/{alias}/sampling",
        json={"sampling": {"temperature": 0.6}},
        headers=headers,
    )
    relay_services.clear()

    refreshed = await client.post(
        f"/settings/endpoints/{endpoint_id}/refresh", headers=headers
    )

    (model,) = refreshed.json()["models"]
    assert model["sampling"] == {"temperature": 0.6}
    assert _registered_params(relay_services, alias)["temperature"] == 0.6


async def test_an_unconfirmed_sampling_save_hides_the_model_until_a_refresh(
    client: httpx.AsyncClient, users: dict[str, str], api_app, relay_services, session
) -> None:
    """The gateway may have applied a save it did not confirm, so the model is
    not runnable until a refresh registers the stored values again."""
    from ge_api.services.endpoints import owned_alias_facts

    headers = as_user(users["contributor"])
    endpoint_id, alias = await _registered_studio_alias(client, api_app, headers)
    services = _proxy_answering(api_app, lambda request: httpx.Response(500, json={}))
    try:
        refused = await client.put(
            f"/settings/endpoints/{endpoint_id}/models/{alias}/sampling",
            json={"sampling": {"temperature": 0.6}},
            headers=headers,
        )
    finally:
        api_app.state.services = services
    assert refused.status_code == 409
    assert "refresh" in refused.json()["detail"]
    runnable = await owned_alias_facts(
        session, user_id=users["contributor"], aliases=[alias]
    )
    assert runnable == {}
    relay_services.clear()

    refreshed = await client.post(
        f"/settings/endpoints/{endpoint_id}/refresh", headers=headers
    )

    (model,) = refreshed.json()["models"]
    assert model["sampling"] is None
    assert "temperature" not in _registered_params(relay_services, alias)


async def test_repeating_the_stored_sampling_makes_no_gateway_call(
    client: httpx.AsyncClient, users: dict[str, str], api_app, relay_services
) -> None:
    """A repeated save (a client retrying a lost reply) changes nothing, so a
    gateway that is refusing at that moment cannot hide the model."""
    headers = as_user(users["contributor"])
    endpoint_id, alias = await _registered_studio_alias(client, api_app, headers)
    url = f"/settings/endpoints/{endpoint_id}/models/{alias}/sampling"
    body = {"sampling": {"temperature": 0.6}}
    assert (await client.put(url, json=body, headers=headers)).status_code == 200
    services = _proxy_answering(api_app, lambda request: httpx.Response(500, json={}))
    try:
        repeated = await client.put(url, json=body, headers=headers)
    finally:
        api_app.state.services = services

    assert repeated.status_code == 200, repeated.text
    assert repeated.json()["sampling"] == {"temperature": 0.6}
    listed = await client.get("/settings/endpoints", headers=headers)
    assert [m["gateway_alias"] for m in listed.json()[0]["models"]] == [alias]


async def test_a_sampling_change_and_a_run_snapshot_wait_for_each_other(
    isolated_engine,
) -> None:
    """Whichever of a submission's snapshot and a sampling change starts first
    finishes first, so a run never freezes values a concurrent save replaces."""
    import asyncio
    from datetime import UTC, datetime

    from sqlalchemy.ext.asyncio import async_sessionmaker

    from ge_api.db.tables import EndpointModel, ModelEndpoint, User
    from ge_api.services.endpoints import owned_alias_facts, set_model_sampling
    from ge_core.models.self_hosted import EndpointAccess, EndpointStatus
    from ge_core.ports.identity import Role

    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    now = datetime.now(UTC)
    async with factory() as setup, setup.begin():
        setup.add(User(user_id="owner", role=Role.CONTRIBUTOR, display_name="Owner"))
        await setup.flush()
        # The rows a refresh writes for a connected public endpoint and one model.
        endpoint = ModelEndpoint(
            user_id="owner",
            label="studio",
            access=EndpointAccess.PUBLIC_URL,
            public_url="https://models.example.com",
            status=EndpointStatus.CONNECTED,
            last_seen_at=now,
            last_probe_at=now,
        )
        setup.add(endpoint)
        await setup.flush()
        alias = f"sh-{endpoint.endpoint_id.hex[:8]}-model"
        setup.add(
            EndpointModel(
                endpoint_id=endpoint.endpoint_id,
                model_id="model",
                display_name="Model",
                gateway_alias=alias,
                seen_at=now,
            )
        )

    async def save(session, temperature: float) -> None:
        """Change the model's sampling the way the route does, without a gateway."""
        owned = await session.get(ModelEndpoint, endpoint.endpoint_id)
        await set_model_sampling(
            session,
            None,  # type: ignore[arg-type]
            None,  # type: ignore[arg-type]
            None,
            owned,
            gateway_alias=alias,
            sampling={"temperature": temperature},
        )

    def snapshot(session):
        """Read the model's facts the way a submission does."""
        return owned_alias_facts(
            session, user_id="owner", aliases=[alias], hold_sampling=True
        )

    # A submission read its snapshot first: the change waits for it to commit.
    async with factory() as saver:
        async with factory() as submitter, submitter.begin():
            assert (await snapshot(submitter))[alias].sampling is None
            await saver.begin()
            change = asyncio.create_task(save(saver, 0.6))
            await asyncio.sleep(0.3)
            assert not change.done()
        await change
        await saver.commit()

    # A change started first: the submission waits and freezes the new values.
    async with factory() as submitter:
        async with factory() as saver, saver.begin():
            await save(saver, 0.2)
            await submitter.begin()
            read = asyncio.create_task(snapshot(submitter))
            await asyncio.sleep(0.3)
            assert not read.done()
        assert (await read)[alias].sampling == {"temperature": 0.2}
        await submitter.rollback()

    # Another user naming this alias holds nothing: the owner's change proceeds.
    async with factory() as setup, setup.begin():
        setup.add(User(user_id="other", role=Role.CONTRIBUTOR, display_name="Other"))
    async with factory() as outsider, outsider.begin():
        named = await owned_alias_facts(
            outsider, user_id="other", aliases=[alias], hold_sampling=True
        )
        assert named == {}
        async with factory() as saver, saver.begin():
            await asyncio.wait_for(save(saver, 0.4), timeout=5)


async def test_changed_sampling_voids_judge_certification(
    client: httpx.AsyncClient, users: dict[str, str], api_app, session
) -> None:
    """Changing the values clears the certification like any served-model change."""
    from datetime import UTC, datetime

    from ge_api.db.tables import EndpointModel

    headers = as_user(users["contributor"])
    endpoint_id, alias = await _registered_studio_alias(client, api_app, headers)
    row = await session.scalar(
        sa.select(EndpointModel).where(EndpointModel.gateway_alias == alias)
    )
    assert row is not None
    row.judge_certified_at = datetime.now(UTC)
    await session.commit()
    url = f"/settings/endpoints/{endpoint_id}/models/{alias}/sampling"

    changed = await client.put(
        url, json={"sampling": {"temperature": 0.6}}, headers=headers
    )

    assert changed.json()["judge_certified"] is False
    assert "certify again" in changed.json()["judge_certification_reason"]


async def test_a_refused_legacy_deployment_is_logged_under_its_own_name(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """PR 729 review: the log names the deployment that failed, not the row's alias."""
    import uuid

    from ge_api.db.tables.endpoints import EndpointModel, ModelEndpoint
    from ge_api.services.endpoints import _register_models
    from ge_core.adapters.self_hosted_probe import ProbeTarget

    def gateway(request: httpx.Request) -> httpx.Response:
        """Accept the current alias and refuse the legacy one."""
        name = json.loads(request.content)["model_name"]
        if name == "sh-0000-old":
            return httpx.Response(500, json={"error": {"message": "legacy broke"}})
        return httpx.Response(200, json={})

    endpoint_id = uuid.uuid4()
    endpoint = ModelEndpoint(endpoint_id=endpoint_id, user_id="owner")
    row = EndpointModel(
        endpoint_id=endpoint_id,
        model_id="m",
        gateway_alias="sh-0000-new",
        legacy_gateway_alias="sh-0000-old",
    )
    proxy = LiteLlmProxyClient(
        base_url="http://localhost:4000",
        master_key="sk-master",
        http=httpx.AsyncClient(transport=httpx.MockTransport(gateway)),
    )
    with caplog.at_level(logging.WARNING, logger="ge_api.services.endpoints"):
        refused, unconfirmed = await _register_models(
            proxy,
            endpoint,
            ProbeTarget("https://box.example", "203.0.113.9"),
            None,
            [row],
        )

    assert refused == [row] and unconfirmed == []
    lines = [r.getMessage() for r in caplog.records]
    assert any("sh-0000-old" in line and "legacy broke" in line for line in lines), (
        lines
    )
    assert not any("refused sh-0000-new" in line for line in lines), lines


async def test_a_refresh_registers_one_model_at_a_time(
    client: httpx.AsyncClient, users: dict[str, str], api_app
) -> None:
    """Each gateway write reloads the pod's whole router; overlapping writes race."""
    import asyncio

    headers = as_user(users["contributor"])
    three = json.loads(json.dumps(LMSTUDIO_V1))
    three["models"] += [
        {"type": "llm", "key": "alpha", "display_name": "Alpha"},
        {"type": "llm", "key": "beta", "display_name": "Beta"},
    ]
    api_app.state.endpoint_transport.routes[("GET", "/api/v1/models")] = (200, three)
    in_flight = peak = 0

    async def gateway(request: httpx.Request) -> httpx.Response:
        """Record how many registrations overlap."""
        nonlocal in_flight, peak
        in_flight += 1
        peak = max(peak, in_flight)
        await asyncio.sleep(0.05)
        in_flight -= 1
        return httpx.Response(200, json={})

    services = api_app.state.services
    api_app.state.services = dataclasses.replace(
        services,
        litellm_proxy=LiteLlmProxyClient(
            base_url="http://localhost:4000",
            master_key="sk-master",
            http=httpx.AsyncClient(transport=httpx.MockTransport(gateway)),
        ),
    )
    try:
        created = await client.post(
            "/settings/endpoints",
            json={"access": "relay", "local_port": 1234},
            headers=headers,
        )
        endpoint_id = created.json()["endpoint"]["endpoint_id"]
        done = await client.post(
            f"/settings/endpoints/{endpoint_id}/refresh", headers=headers
        )
        assert done.status_code == 200, done.text
        assert peak == 1
    finally:
        api_app.state.services = services


async def test_a_background_reprobe_ends_before_its_claim_expires(
    client: httpx.AsyncClient,
    users: dict[str, str],
    session,
    api_app,
    beside,
    monkeypatch,
) -> None:
    """Codex, PR 1906: a server that keeps each read inside the transport's per-read
    timeout must not hold a re-probe past its claim; it ends as a provider timeout."""
    from ge_api.services import endpoints as endpoints_service

    endpoint_id = await _public_endpoint(client, users, api_app)
    await _backdate_probe(session, endpoint_id, timedelta(minutes=31))
    claim = timedelta(seconds=8)
    monkeypatch.setattr(endpoints_service, "REPROBE_BACKOFF", claim)
    probe_at, ends = endpoints_service._probe_at, []

    async def timed(*args):
        """Record when the probe ends, apart from the merge after it."""
        try:
            return await probe_at(*args)
        finally:
            ends.append(time.monotonic())

    monkeypatch.setattr(endpoints_service, "_probe_at", timed)
    server = GatedServer(LLAMA_CPP_ROUTES)
    api_app.state.endpoint_transport = server
    try:
        read = await client.get("/agents", headers=as_user(users["contributor"]))
        # The gate never opens: only a whole-probe deadline ends the re-probe.
        claimed = time.monotonic()  # the deferred re-probe claims its row first
        await asyncio.wait_for(beside(), timeout=10)
    finally:
        server.gate.set()

    # From before the claim to the probe's end, well inside the claim, so a deadline
    # as long as the claim fails here.
    assert len(ends) == 1 and ends[0] - claimed < claim.total_seconds() * 0.75, ends

    assert read.status_code == 200, read.text
    session.expire_all()
    held = await read_endpoint(
        session, endpoint_id=UUID(endpoint_id), user_id=users["contributor"]
    )
    assert held.probe_reason == "provider_timeout"


async def test_a_reprobe_with_no_time_left_skips_rather_than_disconnecting(
    client: httpx.AsyncClient,
    users: dict[str, str],
    session,
    api_app,
    beside,
    monkeypatch,
) -> None:
    """A re-probe whose claim spent its whole budget never asks the server, so it
    leaves the endpoint connected for the next read to retry (PR 2499 review)."""
    from ge_api.services import endpoints as endpoints_service

    endpoint_id = await _public_endpoint(client, users, api_app)
    await _backdate_probe(session, endpoint_id, timedelta(minutes=31))
    asked: list[datetime] = []
    monkeypatch.setattr(
        endpoints_service,
        "_claim_left",
        lambda claimed_at: asked.append(claimed_at) or 0.0,
    )
    server = GatedServer(LLAMA_CPP_ROUTES)
    server.gate.set()
    api_app.state.endpoint_transport = server

    read = await client.get("/agents", headers=as_user(users["contributor"]))
    await asyncio.wait_for(beside(), timeout=10)

    assert read.status_code == 200, read.text
    assert not server.asked.is_set()
    session.expire_all()
    held = await read_endpoint(
        session, endpoint_id=UUID(endpoint_id), user_id=users["contributor"]
    )
    assert held.status == "connected" and held.probe_reason is None
    # The re-probe claimed the row (it asked how long it had), then released the claim.
    assert len(asked) == 1 and held.probe_requested_at is None


def test_a_reprobe_deadline_counts_from_its_claim(monkeypatch) -> None:
    """Time spent between dating the claim and starting the probe comes out of the
    probe's deadline, so a late start cannot run past the claim (PR 2499 review)."""
    from ge_api.services import endpoints as endpoints_service

    monkeypatch.setattr(endpoints_service, "REPROBE_BACKOFF", timedelta(seconds=4))
    now = datetime(2026, 11, 21, 12, 0, tzinfo=UTC)

    class Frozen(datetime):
        """The service's clock, held at *now* so the arithmetic is exact."""

        @classmethod
        def now(cls, tz=None):  # type: ignore[override]
            """Always *now*."""
            return now

    monkeypatch.setattr(endpoints_service, "datetime", Frozen)

    assert endpoints_service._claim_left(now) == 2.0
    assert endpoints_service._claim_left(now - timedelta(seconds=1.5)) == 0.5
    assert endpoints_service._claim_left(now - timedelta(seconds=3)) == 0.0


async def test_an_owners_refresh_is_not_held_to_the_background_deadline(
    client: httpx.AsyncClient,
    users: dict[str, str],
    api_app,
    monkeypatch,
) -> None:
    """Pre-push review, PR 1906: the deadline bounds only the unattended re-probe, so
    an owner's refresh of a server slower than it still lists the server's models."""
    from ge_api.services import endpoints as endpoints_service

    endpoint_id = await _public_endpoint(client, users, api_app)
    monkeypatch.setattr(endpoints_service, "REPROBE_BACKOFF", timedelta(seconds=1))
    server = GatedServer(LLAMA_CPP_ROUTES)
    api_app.state.endpoint_transport = server

    async def open_late() -> None:
        """Answer after the re-probe deadline (half a second here) has passed."""
        await asyncio.sleep(1.0)
        server.gate.set()

    late = asyncio.create_task(open_late())
    refreshed = await client.post(
        f"/settings/endpoints/{endpoint_id}/refresh",
        headers=as_user(users["contributor"]),
    )
    await late

    assert refreshed.status_code == 200, refreshed.text
    assert refreshed.json()["probe_reason"] is None, refreshed.text
    assert refreshed.json()["models"], refreshed.text


class _PassingJudge:
    """A judge transport that always answers the RewardKit-shaped pass."""

    async def post(self, url, *, headers, json_body):
        """Answer a pass verdict."""
        content = '{"verdict": "pass", "reason": "READY"}'
        return 200, json.dumps(
            {"choices": [{"message": {"content": content}}]}
        ).encode()


async def _declare_and_certify(client, api_app, headers, endpoint_id, alias) -> None:
    """Declare Q4_K_M on the model, then pass its judge certification."""
    declared = await client.patch(
        f"/settings/endpoints/{endpoint_id}/models/{alias}",
        json={"declared_quantization": "Q4_K_M"},
        headers=headers,
    )
    assert declared.status_code == 200, declared.text
    api_app.state.judge_transport = _PassingJudge()
    certified = await client.post(
        f"/settings/endpoints/{endpoint_id}/models/{alias}/certify-judge",
        headers=headers,
    )
    assert certified.json()["judge_certified"] is True, certified.text


async def test_a_stated_build_the_vocabulary_rejects_is_unknown_not_the_declaration(
    client: httpx.AsyncClient, users: dict[str, str], api_app
) -> None:
    """A llama.cpp server that now states a build outside the vocabulary leaves the
    model's build unknown, whatever the owner declared; a silent refresh keeps it so."""
    api_app.state.endpoint_resolver = FakeResolver({"models.example.com": ("1.1.1.1",)})
    api_app.state.endpoint_transport = FakeServer(
        {
            ("GET", "/v1/models"): (200, LLAMA_CPP_MODELS),
            ("GET", "/props"): (200, LLAMA_CPP_PROPS),
            ("GET", "/slots"): (200, LLAMA_CPP_SLOTS),
        }
    )
    headers = as_user(users["contributor"])
    created = await client.post(
        "/settings/endpoints",
        json={
            "label": "Unsloth",
            "access": "public_url",
            "public_url": "https://models.example.com",
        },
        headers=headers,
    )
    endpoint_id = created.json()["endpoint"]["endpoint_id"]
    refreshed = await client.post(
        f"/settings/endpoints/{endpoint_id}/refresh", headers=headers
    )
    (model,) = refreshed.json()["models"]
    await _declare_and_certify(
        client, api_app, headers, endpoint_id, model["gateway_alias"]
    )

    rejected = json.loads(json.dumps(LLAMA_CPP_MODELS))
    rejected["data"][0]["meta"]["ftype"] = "Q9_K_M - 9 bpw"
    api_app.state.endpoint_transport.routes[("GET", "/v1/models")] = (200, rejected)
    api_app.state.endpoint_transport.routes[("GET", "/props")] = (503, {})
    refreshed = await client.post(
        f"/settings/endpoints/{endpoint_id}/refresh", headers=headers
    )
    (model,) = refreshed.json()["models"]
    assert model["quantization"] is None
    assert model["quantization_source"] is None
    assert model["declared_quantization"] == "Q4_K_M"
    assert model["judge_certified"] is False

    silent = json.loads(json.dumps(LLAMA_CPP_MODELS))
    del silent["data"][0]["meta"]["ftype"]
    api_app.state.endpoint_transport.routes[("GET", "/v1/models")] = (200, silent)
    refreshed = await client.post(
        f"/settings/endpoints/{endpoint_id}/refresh", headers=headers
    )
    (model,) = refreshed.json()["models"]
    assert model["quantization"] is None


async def test_a_studio_build_the_vocabulary_rejects_is_unknown_not_the_declaration(
    client: httpx.AsyncClient, users: dict[str, str], api_app
) -> None:
    """Studio's active build is read from its status; one outside the vocabulary
    leaves the build unknown, whatever the owner declared, and voids the certificate."""
    headers = as_user(users["contributor"])
    endpoint_id = await _studio_endpoint(client, api_app, headers)
    api_app.state.endpoint_transport = _studio_server(
        RECORDED_STUDIO_MODELS, "v1_status_loaded.json"
    )
    models = await _refresh_models(client, endpoint_id, headers)
    alias = models[QWEN]["gateway_alias"]
    assert models[QWEN]["quantization"] == "UD-IQ1_M"
    await _declare_and_certify(client, api_app, headers, endpoint_id, alias)

    status = _recorded_status("v1_status_loaded.json")
    status["gguf_variant"] = "Q9_K_M"
    api_app.state.endpoint_transport.routes[("GET", "/v1/status")] = (200, status)
    models = await _refresh_models(client, endpoint_id, headers)

    assert models[QWEN]["quantization"] is None
    assert models[QWEN]["quantization_source"] is None
    assert models[QWEN]["declared_quantization"] == "Q4_K_M"
    assert models[QWEN]["judge_certified"] is False


async def _marked_llama_cpp_model(
    client, users, api_app, **overrides
) -> tuple[str, dict]:
    """A llama.cpp endpoint whose model's server states the build Q9_K_M, rejected."""
    endpoint_id = await _public_endpoint(client, users, api_app)
    rejected = json.loads(json.dumps(LLAMA_CPP_MODELS))
    rejected["data"][0]["meta"]["ftype"] = "Q9_K_M - 9 bpw"
    api_app.state.endpoint_transport.routes[("GET", "/v1/models")] = (200, rejected)
    api_app.state.endpoint_transport.routes[("GET", "/props")] = (503, {})
    models = await _refresh_models(client, endpoint_id, as_user(users["contributor"]))
    model = models[QWEN]
    assert model["quantization"] is None
    return endpoint_id, model


async def test_a_declaration_after_the_server_stated_a_rejected_build_applies(
    client: httpx.AsyncClient, users: dict[str, str], api_app
) -> None:
    """The mark guards a stale declaration; one the owner makes afterwards is a
    conscious override, so it names the build and the Declare form goes away."""
    headers = as_user(users["contributor"])
    endpoint_id, model = await _marked_llama_cpp_model(client, users, api_app)

    declared = await client.patch(
        f"/settings/endpoints/{endpoint_id}/models/{model['gateway_alias']}",
        json={"declared_quantization": "Q4_K_M"},
        headers=headers,
    )

    assert declared.status_code == 200, declared.text
    assert declared.json()["quantization"] == "Q4_K_M"
    assert declared.json()["quantization_source"] == "declared"


async def test_clearing_an_override_puts_the_rejected_build_back_in_force(
    client: httpx.AsyncClient, users: dict[str, str], api_app
) -> None:
    """Clearing the declaration made over a rejected build marks the row again, so
    nothing admits it with no build before the next probe re-states the report."""
    headers = as_user(users["contributor"])
    endpoint_id, model = await _marked_llama_cpp_model(client, users, api_app)
    path = f"/settings/endpoints/{endpoint_id}/models/{model['gateway_alias']}"
    await client.patch(path, json={"declared_quantization": "Q4_K_M"}, headers=headers)

    cleared = await client.patch(
        path, json={"declared_quantization": None}, headers=headers
    )

    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["quantization"] is None
    assert cleared.json()["quantization_unrecognized"] is True


async def test_a_declaration_made_while_marked_keeps_a_certificate_honest(
    client: httpx.AsyncClient, users: dict[str, str], api_app, session
) -> None:
    """The declaration changes the effective build from unknown to a named one, so a
    certificate proven on another build is voided, as for any effective-build change."""
    headers = as_user(users["contributor"])
    endpoint_id, model = await _marked_llama_cpp_model(client, users, api_app)
    await session.execute(
        sa.update(EndpointModel)
        .where(EndpointModel.gateway_alias == model["gateway_alias"])
        .values(judge_certified_at=datetime.now(UTC))
    )
    await session.commit()

    declared = await client.patch(
        f"/settings/endpoints/{endpoint_id}/models/{model['gateway_alias']}",
        json={"declared_quantization": "Q4_K_M"},
        headers=headers,
    )

    assert declared.json()["judge_certified"] is False


async def test_a_route_edit_clears_the_rejected_build_mark(
    client: httpx.AsyncClient, users: dict[str, str], api_app, session
) -> None:
    """A new URL is a different server, so a mark its predecessor earned is dropped
    and the owner's declaration applies again, as a judge certification is dropped."""
    headers = as_user(users["contributor"])
    silent = json.loads(json.dumps(LLAMA_CPP_MODELS))
    del silent["data"][0]["meta"]["ftype"]
    endpoint_id, model = await _marked_llama_cpp_model(client, users, api_app)
    api_app.state.endpoint_transport.routes[("GET", "/v1/models")] = (200, silent)
    api_app.state.endpoint_resolver = FakeResolver(
        {"models.example.com": ("1.1.1.1",), "other.example.com": ("1.1.1.2",)}
    )
    await session.execute(
        sa.update(EndpointModel)
        .where(EndpointModel.gateway_alias == model["gateway_alias"])
        .values(declared_quantization="Q4_K_M")
    )
    await session.commit()

    edited = await client.patch(
        f"/settings/endpoints/{endpoint_id}",
        json={"public_url": "https://other.example.com"},
        headers=headers,
    )

    assert edited.status_code == 200, edited.text
    row = await session.scalar(
        sa.select(EndpointModel)
        .where(EndpointModel.model_id == QWEN)
        .execution_options(populate_existing=True)
    )
    assert row.quantization_unrecognized is False
    assert row.effective_quantization == "Q4_K_M"


async def test_a_refresh_that_finds_another_server_kind_clears_the_mark(
    client: httpx.AsyncClient, users: dict[str, str], api_app, session
) -> None:
    """The same model id on a different kind of server is a different report: a mark
    the old kind earned does not carry, and a stated declaration stands again."""
    headers = as_user(users["contributor"])
    endpoint_id, model = await _marked_llama_cpp_model(client, users, api_app)
    await session.execute(
        sa.update(EndpointModel)
        .where(EndpointModel.gateway_alias == model["gateway_alias"])
        .values(declared_quantization="Q4_K_M")
    )
    await session.commit()
    silent = json.loads(json.dumps(RECORDED_STUDIO_MODELS))
    for row in silent["data"]:
        row.pop("quant", None)
    api_app.state.endpoint_transport = _studio_server(silent)

    models = await _refresh_models(client, endpoint_id, headers)

    assert QWEN in models, models.keys()
    row = await session.scalar(
        sa.select(EndpointModel)
        .where(EndpointModel.model_id == QWEN)
        .execution_options(populate_existing=True)
    )
    assert row.quantization_unrecognized is False
    assert models[QWEN]["quantization"] == "Q4_K_M"


async def test_a_rejected_build_on_an_unchanged_effective_build_keeps_the_certificate(
    client: httpx.AsyncClient, users: dict[str, str], api_app
) -> None:
    """A certified model with no known build whose server states a rejected one keeps
    its certificate: the effective build stays unknown, as on the worker's read."""
    headers = as_user(users["contributor"])
    plain = json.loads(json.dumps(LLAMA_CPP_MODELS))
    plain["data"][0]["id"] = "qwen3-plain"
    del plain["data"][0]["meta"]["ftype"]
    api_app.state.endpoint_resolver = FakeResolver({"models.example.com": ("1.1.1.1",)})
    api_app.state.endpoint_transport = FakeServer(
        {**LLAMA_CPP_ROUTES, ("GET", "/v1/models"): (200, plain)}
    )
    created = await client.post(
        "/settings/endpoints",
        json={
            "label": "Plain",
            "access": "public_url",
            "public_url": "https://models.example.com",
        },
        headers=headers,
    )
    endpoint_id = created.json()["endpoint"]["endpoint_id"]
    models = await _refresh_models(client, endpoint_id, headers)
    alias = models["qwen3-plain"]["gateway_alias"]
    api_app.state.judge_transport = _PassingJudge()
    certified = await client.post(
        f"/settings/endpoints/{endpoint_id}/models/{alias}/certify-judge",
        headers=headers,
    )
    assert certified.json()["judge_certified"] is True, certified.text

    plain["data"][0]["quant"] = "fp16-mixed"
    models = await _refresh_models(client, endpoint_id, headers)

    assert models["qwen3-plain"]["judge_certified"] is True


async def test_a_judge_whose_build_is_unknown_cannot_be_certified(
    client: httpx.AsyncClient, users: dict[str, str], api_app
) -> None:
    """A certificate proves one build, so a GGUF model whose build is unknown is
    refused certification, as the judge catalog already leaves it out."""
    headers = as_user(users["contributor"])
    endpoint_id, model = await _marked_llama_cpp_model(client, users, api_app)
    api_app.state.judge_transport = _PassingJudge()

    refused = await client.post(
        f"/settings/endpoints/{endpoint_id}/models/{model['gateway_alias']}"
        "/certify-judge",
        headers=headers,
    )

    assert refused.status_code == 409, refused.text
    assert "declare the build" in refused.text


async def test_a_declaration_survives_a_refresh_that_states_the_same_rejected_build(
    client: httpx.AsyncClient, users: dict[str, str], api_app, session
) -> None:
    """The owner declared after seeing this build, so the server stating it again is
    no change: the declaration keeps standing in and a certificate holds."""
    headers = as_user(users["contributor"])
    endpoint_id, model = await _marked_llama_cpp_model(client, users, api_app)
    alias = model["gateway_alias"]
    declared = await client.patch(
        f"/settings/endpoints/{endpoint_id}/models/{alias}",
        json={"declared_quantization": "Q4_K_M"},
        headers=headers,
    )
    assert declared.status_code == 200, declared.text
    await session.execute(
        sa.update(EndpointModel)
        .where(EndpointModel.gateway_alias == alias)
        .values(judge_certified_at=datetime.now(UTC))
    )
    await session.commit()

    models = await _refresh_models(client, endpoint_id, headers)

    assert models[QWEN]["quantization"] == "Q4_K_M"
    assert models[QWEN]["quantization_source"] == "declared"
    assert models[QWEN]["quantization_unrecognized"] is False
    assert models[QWEN]["judge_certified"] is True


async def test_a_refresh_that_states_another_rejected_build_voids_the_declaration(
    client: httpx.AsyncClient, users: dict[str, str], api_app, session
) -> None:
    """A different rejected build is a changed server: the override goes, the model is
    unknown again and the certificate is voided."""
    headers = as_user(users["contributor"])
    endpoint_id, model = await _marked_llama_cpp_model(client, users, api_app)
    alias = model["gateway_alias"]
    await client.patch(
        f"/settings/endpoints/{endpoint_id}/models/{alias}",
        json={"declared_quantization": "Q4_K_M"},
        headers=headers,
    )
    await session.execute(
        sa.update(EndpointModel)
        .where(EndpointModel.gateway_alias == alias)
        .values(judge_certified_at=datetime.now(UTC))
    )
    await session.commit()
    other = json.loads(json.dumps(LLAMA_CPP_MODELS))
    other["data"][0]["meta"]["ftype"] = "Q9_K_L - 9 bpw"
    api_app.state.endpoint_transport.routes[("GET", "/v1/models")] = (200, other)

    models = await _refresh_models(client, endpoint_id, headers)

    assert models[QWEN]["quantization"] is None
    assert models[QWEN]["quantization_unrecognized"] is True
    assert models[QWEN]["judge_certified"] is False
