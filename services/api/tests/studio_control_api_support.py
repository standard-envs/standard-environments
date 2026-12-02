"""Load/unload API for Unsloth Studio endpoints (studio-load, layer 1 of 3)."""

from __future__ import annotations

import dataclasses
import json
from collections.abc import AsyncIterator, Mapping
from pathlib import Path
from typing import Any
from uuid import UUID

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.session import SESSION_AUTOFLUSH
from ge_api.db.tables import (
    StudioLoadJob,
)
from ge_api.deps import get_session
from ge_api.routers.studio_control import stop_loads
from ge_api.services.task_share_invalidation import TaskShareAuthorizationListener
from ge_api.services.worker_wakes import LIVE_CHANNEL, worker_wakes
from ge_core.adapters.litellm_proxy import LiteLlmProxyClient
from ge_core.adapters.local_secrets import LocalFileSecretStore
from ge_core.adapters.self_hosted_probe import HttpResponse
from ge_core.config import RelaySettings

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


async def _refresh(client, headers, endpoint_id: str) -> dict[str, Any]:
    refreshed = await client.post(
        f"/settings/endpoints/{endpoint_id}/refresh", headers=headers
    )
    assert refreshed.status_code == 200, refreshed.text
    return refreshed.json()
