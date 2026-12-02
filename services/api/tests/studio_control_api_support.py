"""Load/unload API for Unsloth Studio endpoints (studio-load, layer 1 of 3)."""

from __future__ import annotations

import asyncio
import dataclasses
import json
from collections.abc import AsyncIterator, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import httpx
import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.session import SESSION_AUTOFLUSH
from ge_api.db.tables import (
    EndpointModel,
    JobGatewayRoute,
    JobSubmission,
    ModelEndpoint,
    StudioLoadJob,
)
from ge_api.deps import get_session
from ge_api.routers.studio_control import stop_loads
from ge_api.services.endpoints import EndpointRefused
from ge_api.services.task_share_invalidation import TaskShareAuthorizationListener
from ge_api.services.worker_wakes import LIVE_CHANNEL, worker_wakes
from ge_api.testing import as_user
from ge_core.adapters.litellm_proxy import LiteLlmProxyClient
from ge_core.adapters.local_secrets import LocalFileSecretStore
from ge_core.adapters.self_hosted_probe import HttpResponse
from ge_core.config import RelaySettings
from ge_core.ports.runner import RunStatus

FIXTURES = (
    Path(__file__).parent.parent.parent.parent
    / "packages"
    / "ge-core"
    / "tests"
    / "fixtures"
    / "studio_control"
)

UNSLOTH_STUDIO_STATUS_IDLE: dict[str, Any] = {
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
        }
    ]
}
UNSLOTH_STUDIO_TWO_MODELS = {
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
            "id": "unsloth/Qwen3.5-4B-GGUF",
            "object": "model",
            "owned_by": "unsloth-studio",
            "loaded": False,
            "quant": "UD-Q4_K_XL",
            "display_name": "Qwen3.5-4B-GGUF",
        },
    ]
}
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


def _load_response(name: str) -> dict[str, Any]:
    return json.loads((FIXTURES / name).read_text())


class FakeServer:
    """Same shape as ``test_endpoints_api.FakeServer``; local so this file
    stands alone."""

    def __init__(self, routes: Mapping[tuple[str, str], tuple[int, Any]]) -> None:
        self.routes = dict(routes)
        self.calls: list[tuple[str, str, str, Any]] = []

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
        self.calls.append((method, origin, f"/{path}", json_body))
        status, body = self.routes.get((method, f"/{path}"), (404, {}))
        return HttpResponse(status, json.dumps(body).encode())


class BlockingLoadServer(FakeServer):
    """Holds ``/v1/load`` open until the test releases it, so a concurrent
    second load is deterministically refused rather than racing a fast fake."""

    def __init__(self, routes: Mapping[tuple[str, str], tuple[int, Any]]) -> None:
        super().__init__(routes)
        self.release = asyncio.Event()
        self.reached = asyncio.Event()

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
        if method == "POST" and url.endswith("/v1/load"):
            self.reached.set()
            await self.release.wait()
        return await super().request(
            method,
            url,
            headers=headers,
            resolved_ip=resolved_ip,
            server_hostname=server_hostname,
            json_body=json_body,
        )


class BlockingRefreshServer(FakeServer):
    """Holds the post-load refresh's first probe call open (item f): proves
    the job never reports "loaded" while the endpoint row is still stale."""

    def __init__(self, routes: Mapping[tuple[str, str], tuple[int, Any]]) -> None:
        super().__init__(routes)
        self.reached = asyncio.Event()
        self.release = asyncio.Event()
        self._loaded = False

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
        if method == "POST" and url.endswith("/v1/load"):
            self._loaded = True
        elif self._loaded and method == "GET" and url.endswith("/v1/status"):
            self.reached.set()
            await self.release.wait()
        return await super().request(
            method,
            url,
            headers=headers,
            resolved_ip=resolved_ip,
            server_hostname=server_hostname,
            json_body=json_body,
        )


class FakeResolver:
    def __init__(self, mapping: Mapping[str, tuple[str, ...]]) -> None:
        self.mapping = dict(mapping)

    async def resolve(self, host: str) -> tuple[str, ...]:
        return self.mapping.get(host, (host,))


def _fake_ca(tmp_path: Path) -> Path:
    ca = tmp_path / "ca.pem"
    ca.write_text("-----BEGIN CERTIFICATE-----\nfake\n-----END CERTIFICATE-----\n")
    return ca


@pytest.fixture
async def session(isolated_engine) -> AsyncIterator[AsyncSession]:
    """Use real commits in a unique physical database owned by this test."""
    async with async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=SESSION_AUTOFLUSH
    )() as inspection:
        yield inspection


@pytest.fixture(autouse=True)
async def relay_services(api_app, tmp_path, session: AsyncSession, users):
    """Run request and task transactions independently on this test's database."""

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/model/update":
            return httpx.Response(200, json={})
        if request.url.path == "/model/delete":
            return httpx.Response(200, json={})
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
                plugin_token="plugin-secret-studio",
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
    api_app.state.endpoint_resolver = FakeResolver({"models.example.com": ("1.1.1.1",)})
    api_app.state.endpoint_transport = None
    api_app.state.studio_loads = {}
    await session.commit()
    api_app.state.sessionmaker = async_sessionmaker(
        bind=session.bind,
        expire_on_commit=False,
        autoflush=SESSION_AUTOFLUSH,
    )

    async def committed_request() -> AsyncIterator[AsyncSession]:
        """Publish test setup, then match production request commit and rollback."""
        await session.commit()
        session.expire_all()
        async with api_app.state.sessionmaker() as request_session:
            try:
                yield request_session
                await request_session.commit()
            except BaseException:
                await request_session.rollback()
                raise

    api_app.dependency_overrides[get_session] = committed_request
    listener = TaskShareAuthorizationListener(
        session.bind.url.render_as_string(hide_password=False),
        channels={LIVE_CHANNEL: worker_wakes.receive},
        on_reconnect=(worker_wakes.resync,),
        on_disconnect=(worker_wakes.disconnect,),
    )
    await listener.start()
    assert listener.connected
    worker_wakes.resync()
    try:
        yield
    finally:
        await stop_loads(api_app)
        await listener.close()
        worker_wakes.disconnect()
        await http.aclose()
        api_app.state.endpoint_transport = None
        api_app.state.endpoint_resolver = None


async def _stored_job(api_app, endpoint_id) -> StudioLoadJob | None:
    """Read a committed outcome independently of this process's task handles."""
    async with api_app.state.sessionmaker() as reader:
        return await reader.get(StudioLoadJob, UUID(str(endpoint_id)))


async def _seed_job(
    api_app,
    endpoint_id,
    request_id,
    alias,
    started_at,
    *,
    state="loading",
    error=None,
    phase=None,
) -> StudioLoadJob:
    """Seed durable identity/outcome and derive a use wait from a real running route."""
    async with api_app.state.sessionmaker() as writer:
        endpoint = await writer.get(ModelEndpoint, UUID(str(endpoint_id)))
        model_id = await writer.scalar(
            sa.select(EndpointModel.model_id).where(
                EndpointModel.gateway_alias == alias
            )
        )
        row = StudioLoadJob(
            endpoint_id=endpoint.endpoint_id,
            load_request_id=request_id,
            gateway_alias=alias,
            model_id=model_id or "fixture/model",
            started_at=started_at,
            state=state,
            error=error,
        )
        await writer.merge(row)
        endpoint.studio_load_expires_at = (
            datetime.now(UTC) + timedelta(minutes=20) if state == "loading" else None
        )
        if phase is not None:
            writer.add(
                JobSubmission(
                    submitted_by=endpoint.user_id,
                    status=RunStatus.RUNNING,
                    harbor_job_config={},
                    gateway_route=JobGatewayRoute(
                        gateway_id="https://gateway.example",
                        key_alias=request_id,
                        model=alias,
                        secret_ref=f"secret://gateway/{request_id}",
                    ),
                )
            )
        await writer.commit()
        return row


async def _create_studio_endpoint(client, headers) -> str:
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


async def _refresh(client, headers, endpoint_id: str) -> dict[str, Any]:
    refreshed = await client.post(
        f"/settings/endpoints/{endpoint_id}/refresh", headers=headers
    )
    assert refreshed.status_code == 200, refreshed.text
    return refreshed.json()






IN_FLIGHT_PROGRESS: dict[str, Any] = {
    # The shape Studio's `LoadProgressResponse` writes while llama-server pages the
    # weights in: phase "mmap", bytes_loaded is its resident memory (recorded OpenAPI,
    # 2026-10-04); the adapter parses it in `ge_core.adapters.studio_control`.
    "phase": "mmap",
    "bytes_loaded": 50,
    "bytes_total": 100,
    "fraction": 0.5,
}


async def _start_blocked_load(
    client: httpx.AsyncClient,
    headers: dict[str, str],
    api_app,
    progress: dict[str, Any],
) -> tuple[str, str, BlockingLoadServer, Any]:
    """Register a Studio endpoint, start a load Studio holds open, and wait until the
    load task has resolved its target; returns the ids, the server and the job."""
    api_app.state.endpoint_transport = FakeServer(
        {
            ("GET", "/v1/status"): (200, UNSLOTH_STUDIO_STATUS_IDLE),
            ("GET", "/version"): (200, {"version": "0.1"}),
            ("GET", "/v1/models"): (200, UNSLOTH_STUDIO_MODELS),
            ("POST", "/v1/messages"): (400, {}),
        }
    )
    endpoint_id = await _create_studio_endpoint(client, headers)
    (model,) = (await _refresh(client, headers, endpoint_id))["models"]
    alias = model["gateway_alias"]
    blocking = BlockingLoadServer(
        {
            ("GET", "/v1/status"): (200, UNSLOTH_STUDIO_STATUS_IDLE),
            ("GET", "/version"): (200, {"version": "0.1"}),
            ("GET", "/v1/models"): (200, UNSLOTH_STUDIO_MODELS),
            ("POST", "/v1/messages"): (400, {}),
            ("POST", "/v1/load"): (
                200,
                _load_response("v1_load_response_flashnext_64k.json"),
            ),
            ("GET", "/v1/load-progress"): (200, progress),
        }
    )
    api_app.state.endpoint_transport = blocking
    load = await client.post(
        f"/settings/endpoints/{endpoint_id}/models/{alias}/load",
        json={"context_length": 65536, "lanes": 4},
        headers=headers,
    )
    assert load.status_code == 202, load.text
    task = api_app.state.studio_loads[UUID(endpoint_id)]

    await asyncio.wait_for(blocking.reached.wait(), timeout=2)
    return endpoint_id, alias, blocking, task
































def _recorded_status(active: str, quant: str, **reported: Any) -> dict[str, Any]:
    """The 2026-10-07 recorded loaded `/v1/status` body, with `active` as its model."""
    return {
        **_load_response("v1_status_loaded_no_settings.json"),
        "active_model": active,
        "model_identifier": active,
        "gguf_variant": quant,
        **reported,
    }






















































