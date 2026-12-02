"""Self-hosted models on the run surface: roster, judges, submission (144)."""

from __future__ import annotations

import dataclasses
import json
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import httpx
import pytest

from ge_api.deps import get_harness_registry
from ge_api.services.bundles import ingest_bundle
from ge_api.testing import as_user, write_bundle
from ge_core.adapters.litellm_proxy import LiteLlmProxyClient
from ge_core.adapters.local_secrets import LocalFileSecretStore
from ge_core.adapters.noop_meter import NoopCostMeter
from ge_core.adapters.self_hosted_probe import HttpResponse
from ge_core.config import MeterSettings, RelaySettings
from ge_core.harbor.harness_registry import HarnessRegistryRow, HarnessRegistryView
from ge_core.harbor.provider_support import (
    PINNED_HARNESS_PROVIDER_SUPPORT,
    installed_source_sha256,
)
from ge_core.ports.gateway_route import GatewayRoute, GatewayRouteRequest
from ge_core.ports.identity import Principal, Role

CONTRIBUTOR = Principal(user_id="dev-contributor", role=Role.CONTRIBUTOR)
LMSTUDIO_V1 = {
    "models": [
        {
            "type": "llm",
            "key": "qwen/qwen3.8-27b",
            "display_name": "Qwen 3.8 27B",
            "max_context_length": 40553,
            "loaded_instances": [{"id": "x"}],
            "capabilities": {"vision": False, "trained_for_tool_use": True},
        },
        {
            "type": "llm",
            "key": "gemma-4-2b",
            "display_name": "Gemma 4 2B",
            "loaded_instances": [],
        },
    ]
}


class FakeServer:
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
        path = "/" + url.split("://", 1)[1].partition("/")[2]
        if (method, path) == ("GET", "/api/v1/models"):
            return HttpResponse(200, json.dumps(LMSTUDIO_V1).encode())
        if (method, path) == ("POST", "/v1/messages"):
            return HttpResponse(400, b"{}")
        return HttpResponse(404, b"{}")


class RecordingLifecycle:
    def __init__(self) -> None:
        self.prepared: list[GatewayRouteRequest] = []

    @property
    def gateway_id(self) -> str:
        return "https://gateway.example"

    def secret_ref(self, job_id: UUID) -> str:
        return f"secret://gateway/{job_id}"

    async def prepare(self, request: GatewayRouteRequest) -> GatewayRoute:
        self.prepared.append(request)
        return GatewayRoute(
            job_id=request.job_id,
            gateway_id=self.gateway_id,
            key_alias=f"ge-job-{request.job_id}",
            token_id="tok",
            secret_ref=self.secret_ref(request.job_id),
        )

    async def runtime(self, route):  # pragma: no cover
        raise AssertionError("the API must not resolve a gateway secret")

    async def release(self, route) -> None:  # pragma: no cover
        raise AssertionError("a successful submission must retain its route")


def _registry(api_app, *, self_hosted_harness: str | tuple[str, ...] = "goose") -> None:
    """Give the app a registry with each named agent proven on a self-hosted route."""
    proven = (
        {self_hosted_harness}
        if isinstance(self_hosted_harness, str)
        else set(self_hosted_harness)
    )
    rows = tuple(
        HarnessRegistryRow(
            name=support.harness,
            classification=support.routing_class,
            routing_mechanism=support.routing_mechanism,
            accepted_providers=tuple(sorted(support.accepted_providers)),
            model_name_separator=support.model_name_separator,
            credential_channel=support.key_resolution,
            source_sha256=installed_source_sha256(support.harness),
            gateway_protocol=support.gateway_protocol,
            gateway_blocker=support.gateway_blocker,
            gateway_smoke_proven=False,
            gateway_smoke_model=None,
            self_hosted_smoke_proven=support.harness in proven,
            self_hosted_smoke_model=(
                "sh-00000000-proof" if support.harness in proven else None
            ),
        )
        for support in PINNED_HARNESS_PROVIDER_SUPPORT.values()
    )
    view = HarnessRegistryView(
        rows=rows, freshness="fresh", generated_at=datetime.now(UTC)
    )

    async def registry() -> HarnessRegistryView:
        return view

    api_app.dependency_overrides[get_harness_registry] = registry


def _fake_ca(tmp_path) -> str:
    ca = tmp_path / "ca.pem"
    ca.write_text("-----BEGIN CERTIFICATE-----\nfake\n-----END CERTIFICATE-----\n")
    return str(ca)


@pytest.fixture(autouse=True)
def wired(api_app, tmp_path):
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
                port_range="25000-25001",
                tls_ca_file=_fake_ca(tmp_path),
            ),
            "meter": MeterSettings(default_max_job_usd=10.0),
        }
    )
    lifecycle = RecordingLifecycle()
    api_app.state.services = dataclasses.replace(
        services,
        settings=settings,
        secrets=LocalFileSecretStore(tmp_path / "secrets"),
        litellm_proxy=proxy,
        gateway_route_lifecycle=lifecycle,
        meter=NoopCostMeter(settings.meter),
    )
    api_app.state.endpoint_transport = FakeServer()
    _registry(api_app)
    yield lifecycle
    api_app.state.endpoint_transport = None
    api_app.dependency_overrides.pop(get_harness_registry, None)


@pytest.fixture
async def task(session, users, bundle_storage, tmp_path):
    result = await ingest_bundle(
        session, bundle_storage, CONTRIBUTOR, write_bundle(tmp_path / "bundle")
    )
    return result.task


_NAME = "self-hosted/qwen/qwen3.8-27b"


async def _launch(client: httpx.AsyncClient, task, alias: str) -> httpx.Response:
    """Submit one goose job on the self-hosted alias through the platform gateway."""
    return await client.post(
        "/jobs",
        json={
            "task_id": str(task.task_id),
            "targets": [{"harness": "goose", "provider_model_id": alias}],
            "gateway": "litellm",
        },
        headers=as_user("dev-contributor"),
    )


# -- Sampling frozen on the run ----------------------------------------------
