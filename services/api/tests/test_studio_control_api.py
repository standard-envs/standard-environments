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


async def test_load_on_a_studio_endpoint_sends_the_exact_body_and_refreshes(
    client: httpx.AsyncClient, users: dict[str, str], api_app
) -> None:
    headers = as_user(users["contributor"])
    api_app.state.endpoint_transport = FakeServer(
        {
            ("GET", "/v1/status"): (200, UNSLOTH_STUDIO_STATUS_IDLE),
            ("GET", "/version"): (200, {"version": "0.1"}),
            ("GET", "/v1/models"): (200, UNSLOTH_STUDIO_MODELS),
            ("POST", "/v1/messages"): (400, {}),
        }
    )
    endpoint_id = await _create_studio_endpoint(client, headers)
    body = await _refresh(client, headers, endpoint_id)
    (model,) = body["models"]
    alias = model["gateway_alias"]
    assert model["load_options"] == {
        "requested": None,
        "native_context_length": None,
        "context_length": None,
        "parallel_slots": None,
        "gguf_variant": "UD-IQ1_M",
        "speculative_decoding": None,
        "server_build": None,
        "settings": {},
    }

    status_after_load = {
        **UNSLOTH_STUDIO_STATUS_IDLE,
        "active_model": "unsloth/Qwen3.8-Flash-Next-GGUF",
        "model_identifier": "unsloth/Qwen3.8-Flash-Next-GGUF",
        "is_gguf": True,
        "context_length": 65536,
        "parallel_slots": 4,
        "gguf_variant": "UD-IQ1_M",
    }
    fake = FakeServer(
        {
            ("GET", "/v1/status"): (200, status_after_load),
            ("GET", "/version"): (200, {"version": "0.1"}),
            ("GET", "/v1/models"): (200, UNSLOTH_STUDIO_MODELS),
            ("POST", "/v1/messages"): (400, {}),
            ("POST", "/v1/load"): (
                200,
                _load_response("v1_load_response_flashnext_64k.json"),
            ),
            ("GET", "/v1/load-progress"): (
                200,
                {
                    "phase": "ready",
                    "bytes_loaded": 100,
                    "bytes_total": 100,
                    "fraction": 1.0,
                },
            ),
        }
    )
    api_app.state.endpoint_transport = fake
    load = await client.post(
        f"/settings/endpoints/{endpoint_id}/models/{alias}/load",
        json={"context_length": 65536, "lanes": 4},
        headers=headers,
    )
    assert load.status_code == 202, load.text
    assert load.json()["state"] in {"loading", "loaded"}
    task = api_app.state.studio_loads[__import__("uuid").UUID(endpoint_id)]
    assert task is not None
    await task
    job = await _stored_job(api_app, endpoint_id)
    assert job.state == "loaded"

    method, _origin, path, sent_body = next(
        call for call in fake.calls if call[2] == "/v1/load"
    )
    assert method == "POST"
    assert sent_body["max_seq_length"] == 65536
    assert sent_body["n_parallel"] == 4
    assert sent_body["model_path"] == "unsloth/Qwen3.8-Flash-Next-GGUF"

    progress = await client.get(
        f"/settings/endpoints/{endpoint_id}/models/{alias}/load-progress",
        headers=headers,
    )
    assert progress.status_code == 200, progress.text
    assert progress.json()["state"] == "loaded"

    listed = await client.get(f"/settings/endpoints/{endpoint_id}", headers=headers)
    (refreshed_model,) = listed.json()["models"]
    assert refreshed_model["loaded"] is True


async def test_progress_reports_loading_until_the_post_load_refresh_commits(
    client: httpx.AsyncClient, users: dict[str, str], api_app
) -> None:
    """(f): job.state must not flip to "loaded" before refresh_endpoint's
    commit, or a poller sees "loaded" against a still-stale endpoint row."""
    headers = as_user(users["contributor"])
    api_app.state.endpoint_transport = FakeServer(
        {
            ("GET", "/v1/status"): (200, UNSLOTH_STUDIO_STATUS_IDLE),
            ("GET", "/version"): (200, {"version": "0.1"}),
            ("GET", "/v1/models"): (200, UNSLOTH_STUDIO_MODELS),
            ("POST", "/v1/messages"): (400, {}),
        }
    )
    endpoint_id = await _create_studio_endpoint(client, headers)
    body = await _refresh(client, headers, endpoint_id)
    (model,) = body["models"]
    alias = model["gateway_alias"]

    status_after_load = {
        **UNSLOTH_STUDIO_STATUS_IDLE,
        "active_model": "unsloth/Qwen3.8-Flash-Next-GGUF",
        "model_identifier": "unsloth/Qwen3.8-Flash-Next-GGUF",
        "is_gguf": True,
        "context_length": 65536,
        "parallel_slots": 4,
        "gguf_variant": "UD-IQ1_M",
    }
    blocking = BlockingRefreshServer(
        {
            ("GET", "/v1/status"): (200, status_after_load),
            ("GET", "/version"): (200, {"version": "0.1"}),
            ("GET", "/v1/models"): (200, UNSLOTH_STUDIO_MODELS),
            ("POST", "/v1/messages"): (400, {}),
            ("POST", "/v1/load"): (
                200,
                _load_response("v1_load_response_flashnext_64k.json"),
            ),
            ("GET", "/v1/load-progress"): (
                200,
                {
                    "phase": "ready",
                    "bytes_loaded": 100,
                    "bytes_total": 100,
                    "fraction": 1.0,
                },
            ),
        }
    )
    api_app.state.endpoint_transport = blocking
    load = await client.post(
        f"/settings/endpoints/{endpoint_id}/models/{alias}/load",
        json={"context_length": 65536, "lanes": 4},
        headers=headers,
    )
    assert load.status_code == 202, load.text

    await asyncio.wait_for(blocking.reached.wait(), timeout=2)
    # Read the shared outcome while refresh still holds its own transaction.
    task = api_app.state.studio_loads[__import__("uuid").UUID(endpoint_id)]
    job = await _stored_job(api_app, endpoint_id)
    assert job.state == "loading"

    blocking.release.set()
    await task
    job = await _stored_job(api_app, endpoint_id)
    assert job.state == "loaded"

    after = await client.get(
        f"/settings/endpoints/{endpoint_id}/models/{alias}/load-progress",
        headers=headers,
    )
    assert after.status_code == 200, after.text
    assert after.json()["state"] == "loaded"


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


async def test_a_loading_jobs_progress_is_read_from_studio_when_asked(
    client: httpx.AsyncClient,
    users: dict[str, str],
    api_app,
    session: AsyncSession,
) -> None:
    """Studio has no progress push and samples only when asked, so the page's read
    asks it: the numbers are Studio's reply each time, not a copy kept on a clock."""
    headers = as_user(users["contributor"])
    progress = dict(IN_FLIGHT_PROGRESS)
    endpoint_id, alias, blocking, task = await _start_blocked_load(
        client, headers, api_app, progress
    )
    url = f"/settings/endpoints/{endpoint_id}/models/{alias}/load-progress"
    first = await client.get(url, headers=headers)
    assert first.status_code == 200, first.text
    assert first.json()["state"] == "loading"
    assert first.json()["phase"] == "mmap"
    assert first.json()["bytes_loaded"] == 50
    assert first.json()["fraction"] == 0.5
    progress.update(bytes_loaded=75, fraction=0.75)
    second = await client.get(url, headers=headers)
    assert second.json()["bytes_loaded"] == 75
    assert second.json()["fraction"] == 0.75
    asked = [call for call in blocking.calls if call[2] == "/v1/load-progress"]
    assert len(asked) == 2

    blocking.release.set()
    await task
    row = ModelEndpoint.endpoint_id == UUID(endpoint_id)
    lease = await session.scalar(
        sa.select(ModelEndpoint.studio_load_expires_at).where(row)
    )
    assert lease is None


async def test_a_running_load_schedules_no_timer(
    client: httpx.AsyncClient,
    users: dict[str, str],
    api_app,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A load in flight sleeps on no clock: its page hears the lease write and reads
    Studio when it asks, so the service has nothing to wait on between those."""
    import sys

    from ge_api.services import studio_control

    slept: list[float] = []
    real_sleep = asyncio.sleep

    async def sleep(delay: float, result: object = None) -> object:
        """Note a sleep the Studio service makes; every other caller sleeps as usual."""
        if sys._getframe(1).f_globals["__name__"] == studio_control.__name__:
            slept.append(delay)
        return await real_sleep(delay, result)

    monkeypatch.setattr(asyncio, "sleep", sleep)
    headers = as_user(users["contributor"])
    _, _, blocking, task = await _start_blocked_load(
        client, headers, api_app, dict(IN_FLIGHT_PROGRESS)
    )
    await real_sleep(0.1)
    blocking.release.set()
    await task
    assert slept == []


async def test_a_failed_studio_read_leaves_a_loading_job_loading_without_numbers(
    client: httpx.AsyncClient,
    users: dict[str, str],
    api_app,
) -> None:
    """A read Studio does not answer is not an empty snapshot and not a 502: the job
    is still loading, and the page shows no numbers until a read succeeds."""
    headers = as_user(users["contributor"])
    endpoint_id, alias, blocking, task = await _start_blocked_load(
        client, headers, api_app, dict(IN_FLIGHT_PROGRESS)
    )
    url = f"/settings/endpoints/{endpoint_id}/models/{alias}/load-progress"
    answered = await client.get(url, headers=headers)
    assert answered.json()["fraction"] == 0.5
    blocking.routes[("GET", "/v1/load-progress")] = (
        500,
        {"error": {"message": "sampler busy"}},
    )
    failed = await client.get(url, headers=headers)
    assert failed.status_code == 200, failed.text
    assert failed.json()["state"] == "loading"
    assert failed.json()["fraction"] is None
    assert failed.json()["bytes_loaded"] is None
    blocking.release.set()
    await task


async def test_progress_reports_the_jobs_wait_text_with_no_studio_numbers(
    client: httpx.AsyncClient,
    users: dict[str, str],
    api_app,
) -> None:
    """A load waiting for running trials has not reached Studio, so there are no
    numbers, but the page still reads why nothing is moving."""

    headers = as_user(users["contributor"])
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
    waiting = "waiting for running trials before applying settings"
    await _seed_job(
        api_app, endpoint_id, "req-wait", alias, datetime.now(UTC), phase=waiting
    )
    read = await client.get(
        f"/settings/endpoints/{endpoint_id}/models/{alias}/load-progress",
        headers=headers,
    )
    assert read.status_code == 200, read.text
    assert read.json()["state"] == "loading"
    assert read.json()["phase"] == waiting
    assert read.json()["fraction"] is None


@pytest.mark.parametrize("registry_exists", [False, True])
async def test_a_progress_read_of_a_load_no_job_tracks_registers_nothing(
    client: httpx.AsyncClient,
    users: dict[str, str],
    api_app,
    monkeypatch,
    registry_exists: bool,
) -> None:
    """A load another process started (or one whose process died) is reported from
    Studio's reply; this process adopts nothing and follows nothing."""
    headers = as_user(users["contributor"])
    server = FakeServer(
        {
            ("GET", "/v1/status"): (200, UNSLOTH_STUDIO_STATUS_IDLE),
            ("GET", "/version"): (200, {"version": "0.1"}),
            ("GET", "/v1/models"): (200, UNSLOTH_STUDIO_MODELS),
            ("POST", "/v1/messages"): (400, {}),
        }
    )
    api_app.state.endpoint_transport = server
    endpoint_id = await _create_studio_endpoint(client, headers)
    (model,) = (await _refresh(client, headers, endpoint_id))["models"]
    alias = model["gateway_alias"]
    server.routes[("GET", "/v1/load-progress")] = (200, dict(IN_FLIGHT_PROGRESS))
    registry = api_app.state.studio_loads
    if not registry_exists:
        del api_app.state.studio_loads

    def reject_registry_access(request):
        """A progress GET must never consult the task-handle registry."""
        raise AssertionError("progress accessed the Studio task registry")

    monkeypatch.setattr("ge_api.routers.studio_control._jobs", reject_registry_access)
    read = await client.get(
        f"/settings/endpoints/{endpoint_id}/models/{alias}/load-progress",
        headers=headers,
    )
    assert read.status_code == 200, read.text
    assert read.json()["state"] == "loading"
    assert read.json()["fraction"] == 0.5
    if registry_exists:
        assert api_app.state.studio_loads is registry
        assert registry == {}
    else:
        assert not hasattr(api_app.state, "studio_loads")


async def test_a_refresh_crash_fails_the_job_instead_of_stranding_it_loading(
    client: httpx.AsyncClient, users: dict[str, str], api_app, monkeypatch
) -> None:
    """(f): the generic except around the post-load refresh must fail the
    job, or an unexpected crash leaves it reporting "loading" forever."""
    headers = as_user(users["contributor"])
    api_app.state.endpoint_transport = FakeServer(
        {
            ("GET", "/v1/status"): (200, UNSLOTH_STUDIO_STATUS_IDLE),
            ("GET", "/version"): (200, {"version": "0.1"}),
            ("GET", "/v1/models"): (200, UNSLOTH_STUDIO_MODELS),
            ("POST", "/v1/messages"): (400, {}),
        }
    )
    endpoint_id = await _create_studio_endpoint(client, headers)
    body = await _refresh(client, headers, endpoint_id)
    (model,) = body["models"]
    alias = model["gateway_alias"]

    api_app.state.endpoint_transport = FakeServer(
        {
            ("GET", "/v1/status"): (200, UNSLOTH_STUDIO_STATUS_IDLE),
            ("GET", "/version"): (200, {"version": "0.1"}),
            ("GET", "/v1/models"): (200, UNSLOTH_STUDIO_MODELS),
            ("POST", "/v1/messages"): (400, {}),
            ("POST", "/v1/load"): (
                200,
                _load_response("v1_load_response_flashnext_64k.json"),
            ),
        }
    )

    async def _boom(*args, **kwargs):
        raise RuntimeError("disk full")

    monkeypatch.setattr("ge_api.services.studio_control.refresh_endpoint", _boom)

    load = await client.post(
        f"/settings/endpoints/{endpoint_id}/models/{alias}/load",
        json={"context_length": 65536, "lanes": 4},
        headers=headers,
    )
    assert load.status_code == 202, load.text

    task = api_app.state.studio_loads[__import__("uuid").UUID(endpoint_id)]
    await task
    job = await _stored_job(api_app, endpoint_id)
    assert job.state == "failed"
    assert job.error == "model loaded but the endpoint refresh failed: disk full"

    progress = await client.get(
        f"/settings/endpoints/{endpoint_id}/models/{alias}/load-progress",
        headers=headers,
    )
    assert progress.status_code == 200, progress.text
    assert progress.json()["state"] == "failed"
    # Codex (PR 430): Studio switched models, so no alias may still read as
    # loaded until a real probe says so.
    listed = await client.get(f"/settings/endpoints/{endpoint_id}", headers=headers)
    assert listed.status_code == 200, listed.text
    assert all(row["loaded"] is not True for row in listed.json()["models"])


async def test_a_failed_refresh_clears_the_previously_loaded_alias(
    client: httpx.AsyncClient, users: dict[str, str], api_app, monkeypatch
) -> None:
    """Codex (PR 430): Studio accepted the load, so the alias it evicted must
    not keep reading as loaded while the refresh is lost."""
    import uuid as _uuid

    headers = as_user(users["contributor"])
    loaded_status = {
        **UNSLOTH_STUDIO_STATUS_IDLE,
        "active_model": "unsloth/Qwen3.8-Flash-Next-GGUF",
        "model_identifier": "unsloth/Qwen3.8-Flash-Next-GGUF",
        "is_gguf": True,
        "context_length": 65536,
        "parallel_slots": 4,
        "gguf_variant": "UD-IQ1_M",
    }
    routes = {
        ("GET", "/v1/status"): (200, loaded_status),
        ("GET", "/version"): (200, {"version": "0.1"}),
        ("GET", "/v1/models"): (200, UNSLOTH_STUDIO_TWO_MODELS),
        ("POST", "/v1/messages"): (400, {}),
    }
    api_app.state.endpoint_transport = FakeServer(routes)
    endpoint_id = await _create_studio_endpoint(client, headers)
    body = await _refresh(client, headers, endpoint_id)
    first = next(
        row for row in body["models"] if row["model_id"].endswith("Flash-Next-GGUF")
    )
    second = next(
        row for row in body["models"] if row["model_id"].endswith("Qwen3.5-4B-GGUF")
    )
    assert first["loaded"] is True

    api_app.state.endpoint_transport = FakeServer(
        {
            **routes,
            ("POST", "/v1/load"): (
                200,
                _load_response("v1_load_response_flashnext_64k.json"),
            ),
        }
    )

    async def _boom(*args, **kwargs):
        raise RuntimeError("disk full")

    monkeypatch.setattr("ge_api.services.studio_control.refresh_endpoint", _boom)
    load = await client.post(
        f"/settings/endpoints/{endpoint_id}/models/{second['gateway_alias']}/load",
        json={"context_length": 65536, "lanes": 4},
        headers=headers,
    )
    assert load.status_code == 202, load.text
    await api_app.state.studio_loads[_uuid.UUID(endpoint_id)]

    listed = await client.get(f"/settings/endpoints/{endpoint_id}", headers=headers)
    assert listed.status_code == 200, listed.text
    assert all(row["loaded"] is not True for row in listed.json()["models"])


@pytest.mark.parametrize("refusal", [False, True], ids=["refreshed", "partial-refusal"])
async def test_a_settings_mismatch_after_load_names_the_mismatch_not_a_refresh(
    client: httpx.AsyncClient, users: dict[str, str], api_app, monkeypatch, refusal
) -> None:
    """Studio reporting other settings than requested is the load's outcome, not a
    refresh or commit failure, on both refresh paths."""
    headers = as_user(users["contributor"])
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
    api_app.state.endpoint_transport = FakeServer(
        {
            # Studio still reports no active model after the load.
            ("GET", "/v1/status"): (200, UNSLOTH_STUDIO_STATUS_IDLE),
            ("GET", "/version"): (200, {"version": "0.1"}),
            ("GET", "/v1/models"): (200, UNSLOTH_STUDIO_MODELS),
            ("POST", "/v1/messages"): (400, {}),
            ("POST", "/v1/load"): (
                200,
                _load_response("v1_load_response_flashnext_64k.json"),
            ),
        }
    )

    async def _refreshed(session, *args, **kwargs):
        if refusal:
            raise EndpointRefused("partial gateway refusal")
        return None, SimpleNamespace(ok=True, reason=None)

    monkeypatch.setattr("ge_api.services.studio_control.refresh_endpoint", _refreshed)

    load = await client.post(
        f"/settings/endpoints/{endpoint_id}/models/{model['gateway_alias']}/load",
        json={"context_length": 65536, "lanes": 4},
        headers=headers,
    )
    assert load.status_code == 202, load.text
    task = api_app.state.studio_loads[__import__("uuid").UUID(endpoint_id)]
    await task

    job = await _stored_job(api_app, endpoint_id)
    assert job.state == "failed"
    assert job.error.startswith("Studio model: requested ")
    assert "Settings were not applied." in job.error
    assert "refresh" not in job.error


async def test_a_partial_refresh_commit_failure_fails_the_job(
    client: httpx.AsyncClient, users: dict[str, str], api_app, monkeypatch
) -> None:
    """(f) finding 7: a commit failure inside the EndpointRefused branch is
    unhandled by the generic except (raised while handling EndpointRefused),
    so without its own guard the job strands "loading" forever."""
    headers = as_user(users["contributor"])
    api_app.state.endpoint_transport = FakeServer(
        {
            ("GET", "/v1/status"): (200, UNSLOTH_STUDIO_STATUS_IDLE),
            ("GET", "/version"): (200, {"version": "0.1"}),
            ("GET", "/v1/models"): (200, UNSLOTH_STUDIO_MODELS),
            ("POST", "/v1/messages"): (400, {}),
        }
    )
    endpoint_id = await _create_studio_endpoint(client, headers)
    body = await _refresh(client, headers, endpoint_id)
    (model,) = body["models"]
    alias = model["gateway_alias"]

    api_app.state.endpoint_transport = FakeServer(
        {
            ("GET", "/v1/status"): (200, UNSLOTH_STUDIO_STATUS_IDLE),
            ("GET", "/version"): (200, {"version": "0.1"}),
            ("GET", "/v1/models"): (200, UNSLOTH_STUDIO_MODELS),
            ("POST", "/v1/messages"): (400, {}),
            ("POST", "/v1/load"): (
                200,
                _load_response("v1_load_response_flashnext_64k.json"),
            ),
        }
    )

    async def _partial_refusal_then_broken_commit(session, *args, **kwargs):
        # Patches only this instance's commit, not the class, so the
        # shared test connection is never actually put in an aborted
        # state -- only the code path under test sees a failure.
        async def _boom() -> None:
            raise RuntimeError("disk full")

        session.commit = _boom
        raise EndpointRefused("partial gateway refusal")

    monkeypatch.setattr(
        "ge_api.services.studio_control.refresh_endpoint",
        _partial_refusal_then_broken_commit,
    )

    load = await client.post(
        f"/settings/endpoints/{endpoint_id}/models/{alias}/load",
        json={"context_length": 65536, "lanes": 4},
        headers=headers,
    )
    assert load.status_code == 202, load.text

    task = api_app.state.studio_loads[__import__("uuid").UUID(endpoint_id)]
    await task
    job = await _stored_job(api_app, endpoint_id)
    assert job.state == "failed"
    assert "partial refresh commit failed" in job.error

    progress = await client.get(
        f"/settings/endpoints/{endpoint_id}/models/{alias}/load-progress",
        headers=headers,
    )
    assert progress.status_code == 200, progress.text
    assert progress.json()["state"] == "failed"


async def test_a_failed_post_load_probe_fails_the_job_instead_of_loaded(
    client: httpx.AsyncClient, users: dict[str, str], api_app, monkeypatch
) -> None:
    """Finding 8: `refresh_endpoint` returns normally with `probe.ok` False
    (disconnects the endpoint, leaves the catalog untouched) -- that is not
    "loaded"."""
    from ge_core.adapters.self_hosted_probe import ProbeResult
    from ge_core.ports.model_gateway import CatalogUnavailableReason

    headers = as_user(users["contributor"])
    api_app.state.endpoint_transport = FakeServer(
        {
            ("GET", "/v1/status"): (200, UNSLOTH_STUDIO_STATUS_IDLE),
            ("GET", "/version"): (200, {"version": "0.1"}),
            ("GET", "/v1/models"): (200, UNSLOTH_STUDIO_MODELS),
            ("POST", "/v1/messages"): (400, {}),
        }
    )
    endpoint_id = await _create_studio_endpoint(client, headers)
    body = await _refresh(client, headers, endpoint_id)
    (model,) = body["models"]
    alias = model["gateway_alias"]

    api_app.state.endpoint_transport = FakeServer(
        {
            ("POST", "/v1/load"): (
                200,
                _load_response("v1_load_response_flashnext_64k.json"),
            ),
        }
    )
    reason = CatalogUnavailableReason.PROVIDER_UNAVAILABLE

    async def _failed_probe(session, store, settings, proxy, endpoint, **kwargs):
        return endpoint, ProbeResult(
            server_kind=None, models=(), anthropic_dialect=False, reason=reason
        )

    monkeypatch.setattr(
        "ge_api.services.studio_control.refresh_endpoint", _failed_probe
    )

    load = await client.post(
        f"/settings/endpoints/{endpoint_id}/models/{alias}/load",
        json={"context_length": 65536, "lanes": 4},
        headers=headers,
    )
    assert load.status_code == 202, load.text

    task = api_app.state.studio_loads[__import__("uuid").UUID(endpoint_id)]
    await task
    job = await _stored_job(api_app, endpoint_id)
    assert job.state == "failed"
    assert reason.value in job.error

    progress = await client.get(
        f"/settings/endpoints/{endpoint_id}/models/{alias}/load-progress",
        headers=headers,
    )
    assert progress.status_code == 200, progress.text
    assert progress.json()["state"] == "failed"


async def test_load_on_a_non_studio_endpoint_is_refused(
    client: httpx.AsyncClient, users: dict[str, str], api_app
) -> None:
    headers = as_user(users["contributor"])
    api_app.state.endpoint_transport = FakeServer(
        {
            ("GET", "/api/v1/models"): (200, LMSTUDIO_V1),
            ("POST", "/v1/messages"): (400, {}),
        }
    )
    created = await client.post(
        "/settings/endpoints",
        json={
            "label": "LM Studio",
            "access": "public_url",
            "public_url": "https://models.example.com",
        },
        headers=headers,
    )
    endpoint_id = created.json()["endpoint"]["endpoint_id"]
    body = await _refresh(client, headers, endpoint_id)
    (model,) = body["models"]
    assert model["load_options"] is None
    alias = model["gateway_alias"]

    refused = await client.post(
        f"/settings/endpoints/{endpoint_id}/models/{alias}/load",
        json={"context_length": 4096, "lanes": 1},
        headers=headers,
    )
    assert refused.status_code == 409, refused.text
    assert "Unsloth Studio" in refused.json()["detail"]


async def test_a_second_load_while_one_is_in_flight_is_refused(
    client: httpx.AsyncClient, users: dict[str, str], api_app
) -> None:
    headers = as_user(users["contributor"])
    api_app.state.endpoint_transport = FakeServer(
        {
            ("GET", "/v1/status"): (200, UNSLOTH_STUDIO_STATUS_IDLE),
            ("GET", "/version"): (200, {"version": "0.1"}),
            ("GET", "/v1/models"): (200, UNSLOTH_STUDIO_MODELS),
            ("POST", "/v1/messages"): (400, {}),
        }
    )
    endpoint_id = await _create_studio_endpoint(client, headers)
    body = await _refresh(client, headers, endpoint_id)
    (model,) = body["models"]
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
        }
    )
    api_app.state.endpoint_transport = blocking
    first = await client.post(
        f"/settings/endpoints/{endpoint_id}/models/{alias}/load",
        json={"context_length": 65536, "lanes": 4},
        headers=headers,
    )
    assert first.status_code == 202, first.text

    second = await client.post(
        f"/settings/endpoints/{endpoint_id}/models/{alias}/load",
        json={"context_length": 65536, "lanes": 4},
        headers=headers,
    )
    assert second.status_code == 409, second.text
    assert "already in progress" in second.json()["detail"]

    blocking.release.set()
    task = api_app.state.studio_loads[__import__("uuid").UUID(endpoint_id)]
    await task


async def test_unload_sends_model_path_and_refreshes(
    client: httpx.AsyncClient, users: dict[str, str], api_app
) -> None:
    headers = as_user(users["contributor"])
    api_app.state.endpoint_transport = FakeServer(
        {
            ("GET", "/v1/status"): (200, UNSLOTH_STUDIO_STATUS_IDLE),
            ("GET", "/version"): (200, {"version": "0.1"}),
            ("GET", "/v1/models"): (200, UNSLOTH_STUDIO_MODELS),
            ("POST", "/v1/messages"): (400, {}),
        }
    )
    endpoint_id = await _create_studio_endpoint(client, headers)
    body = await _refresh(client, headers, endpoint_id)
    (model,) = body["models"]
    alias = model["gateway_alias"]

    fake = FakeServer(
        {
            ("GET", "/v1/status"): (200, UNSLOTH_STUDIO_STATUS_IDLE),
            ("GET", "/version"): (200, {"version": "0.1"}),
            ("GET", "/v1/models"): (200, UNSLOTH_STUDIO_MODELS),
            ("POST", "/v1/messages"): (400, {}),
            ("POST", "/v1/unload"): (
                200,
                {"status": "unloaded", "model": "unsloth/Qwen3.8-Flash-Next-GGUF"},
            ),
        }
    )
    api_app.state.endpoint_transport = fake
    unloaded = await client.post(
        f"/settings/endpoints/{endpoint_id}/models/{alias}/unload", headers=headers
    )
    assert unloaded.status_code == 200, unloaded.text
    (unloaded_model,) = unloaded.json()["models"]
    assert unloaded_model["loaded"] is False

    method, _origin, path, sent_body = next(
        call for call in fake.calls if call[2] == "/v1/unload"
    )
    assert method == "POST"
    assert sent_body == {
        "model_path": "unsloth/Qwen3.8-Flash-Next-GGUF",
        "force_cancel_active": False,
    }


async def test_lanes_missing_and_zero_context_length_are_rejected(
    client: httpx.AsyncClient, users: dict[str, str], api_app
) -> None:
    headers = as_user(users["contributor"])
    api_app.state.endpoint_transport = FakeServer(
        {
            ("GET", "/v1/status"): (200, UNSLOTH_STUDIO_STATUS_IDLE),
            ("GET", "/version"): (200, {"version": "0.1"}),
            ("GET", "/v1/models"): (200, UNSLOTH_STUDIO_MODELS),
            ("POST", "/v1/messages"): (400, {}),
        }
    )
    endpoint_id = await _create_studio_endpoint(client, headers)
    body = await _refresh(client, headers, endpoint_id)
    (model,) = body["models"]
    alias = model["gateway_alias"]

    missing_lanes = await client.post(
        f"/settings/endpoints/{endpoint_id}/models/{alias}/load",
        json={"context_length": 65536},
        headers=headers,
    )
    assert missing_lanes.status_code == 422

    zero_context = await client.post(
        f"/settings/endpoints/{endpoint_id}/models/{alias}/load",
        json={"context_length": 0, "lanes": 1},
        headers=headers,
    )
    assert zero_context.status_code == 422


async def test_load_options_present_on_studio_read_and_null_on_lmstudio(
    client: httpx.AsyncClient, users: dict[str, str], api_app
) -> None:
    headers = as_user(users["contributor"])
    api_app.state.endpoint_transport = FakeServer(
        {
            ("GET", "/v1/status"): (200, UNSLOTH_STUDIO_STATUS_IDLE),
            ("GET", "/version"): (200, {"version": "0.1"}),
            ("GET", "/v1/models"): (200, UNSLOTH_STUDIO_MODELS),
            ("POST", "/v1/messages"): (400, {}),
        }
    )
    studio_id = await _create_studio_endpoint(client, headers)
    studio_body = await _refresh(client, headers, studio_id)
    (studio_model,) = studio_body["models"]
    assert studio_model["load_options"] is not None

    api_app.state.endpoint_transport = FakeServer(
        {
            ("GET", "/api/v1/models"): (200, LMSTUDIO_V1),
            ("POST", "/v1/messages"): (400, {}),
        }
    )
    lmstudio_created = await client.post(
        "/settings/endpoints",
        json={
            "label": "LM Studio",
            "access": "public_url",
            "public_url": "https://models.example.com",
        },
        headers=headers,
    )
    lmstudio_id = lmstudio_created.json()["endpoint"]["endpoint_id"]
    lmstudio_body = await _refresh(client, headers, lmstudio_id)
    (lmstudio_model,) = lmstudio_body["models"]
    assert lmstudio_model["load_options"] is None


def _recorded_status(active: str, quant: str, **reported: Any) -> dict[str, Any]:
    """The 2026-10-07 recorded loaded `/v1/status` body, with `active` as its model."""
    return {
        **_load_response("v1_status_loaded_no_settings.json"),
        "active_model": active,
        "model_identifier": active,
        "gguf_variant": quant,
        **reported,
    }


async def test_refresh_preserves_lane_stamp_when_loaded_facts_change(
    client: httpx.AsyncClient, users: dict[str, str], api_app, session: AsyncSession
) -> None:
    """A refresh preserves the last lane-attempt time whether facts change or not."""
    headers = as_user(users["contributor"])
    flash = "unsloth/Qwen3.8-Flash-Next-GGUF"

    def serve(status: dict[str, Any]) -> None:
        """Serve one Studio status to the endpoint refresh."""
        api_app.state.endpoint_transport = FakeServer(
            {
                ("GET", "/v1/status"): (200, status),
                ("GET", "/v1/models"): (200, UNSLOTH_STUDIO_MODELS),
                ("POST", "/v1/messages"): (400, {}),
            }
        )

    serve(UNSLOTH_STUDIO_STATUS_IDLE)
    endpoint_id = UUID(await _create_studio_endpoint(client, headers))
    await _refresh(client, headers, str(endpoint_id))
    stamp = datetime.now(UTC)
    statement = sa.update(ModelEndpoint).where(ModelEndpoint.endpoint_id == endpoint_id)
    await session.execute(statement.values(studio_lane_refreshed_at=stamp))
    serve(_recorded_status(flash, "UD-IQ1_M"))
    await _refresh(client, headers, str(endpoint_id))
    column = sa.select(ModelEndpoint.studio_lane_refreshed_at).where(
        ModelEndpoint.endpoint_id == endpoint_id
    )
    assert await session.scalar(column) == stamp

    await session.execute(statement.values(studio_lane_refreshed_at=stamp))
    await _refresh(client, headers, str(endpoint_id))
    assert await session.scalar(column) == stamp


async def test_a_refresh_stores_the_load_settings_studio_reports_and_later_clears_them(
    client: httpx.AsyncClient, users: dict[str, str], api_app
) -> None:
    """A refresh stores the active model's reported settings and follows later ones."""
    headers = as_user(users["contributor"])
    flash, qwen = "unsloth/Qwen3.8-Flash-Next-GGUF", "unsloth/Qwen3.5-4B-GGUF"

    async def refreshed(status: dict[str, Any]) -> dict[str, Any]:
        """Each model's settings after a refresh against a server reporting `status`."""
        api_app.state.endpoint_transport = FakeServer(
            {
                ("GET", "/v1/status"): (200, status),
                ("GET", "/v1/models"): (200, UNSLOTH_STUDIO_TWO_MODELS),
                ("POST", "/v1/messages"): (400, {}),
            }
        )
        body = await _refresh(client, headers, endpoint_id)
        return {m["model_id"]: m["load_options"]["settings"] for m in body["models"]}

    api_app.state.endpoint_transport = FakeServer(
        {
            ("GET", "/v1/status"): (200, UNSLOTH_STUDIO_STATUS_IDLE),
            ("GET", "/v1/models"): (200, UNSLOTH_STUDIO_TWO_MODELS),
            ("POST", "/v1/messages"): (400, {}),
        }
    )
    endpoint_id = await _create_studio_endpoint(client, headers)

    settings = await refreshed(
        _recorded_status(
            flash,
            "UD-IQ1_M",
            cache_type_kv="q8_0",
            requested_llama_extra_args=["--top-k", "1"],
        )
    )
    assert settings[flash] == {
        "cache_type_kv": "q8_0",
        "speculative_type": "auto",
        "gpu_memory_mode": "auto",
        "llama_extra_args": ["--top-k", "1"],
    }
    assert settings[qwen] == {}

    # Another model is active now: the first keeps what its last load reported.
    settings = await refreshed(_recorded_status(qwen, "UD-Q4_K_XL"))
    assert settings[flash]["cache_type_kv"] == "q8_0"
    assert settings[flash]["llama_extra_args"] == ["--top-k", "1"]
    assert settings[qwen] == {"speculative_type": "auto", "gpu_memory_mode": "auto"}

    # An argument Postgres cannot store makes the report unusable: the refresh
    # still succeeds and the row keeps what it had.
    kept = settings[flash]
    settings = await refreshed(
        _recorded_status(
            flash,
            "UD-IQ1_M",
            cache_type_kv="q4_0",
            requested_llama_extra_args=["--top-k", "1\x00"],
        )
    )
    assert settings[flash] == kept

    # Reloaded with both removed: the row follows the server's report.
    settings = await refreshed(_recorded_status(flash, "UD-IQ1_M"))
    assert settings[flash] == {"speculative_type": "auto", "gpu_memory_mode": "auto"}


async def test_a_changed_load_setting_does_not_void_a_judge_certification(
    client: httpx.AsyncClient, users: dict[str, str], api_app, session: AsyncSession
) -> None:
    """Load settings sit outside the served facts, whose change voids a certification
    and re-registers the gateway entry."""
    headers = as_user(users["contributor"])
    flash = "unsloth/Qwen3.8-Flash-Next-GGUF"

    def serve(status: dict[str, Any]) -> None:
        """Serve `status` to the next probe."""
        api_app.state.endpoint_transport = FakeServer(
            {
                ("GET", "/v1/status"): (200, status),
                ("GET", "/v1/models"): (200, UNSLOTH_STUDIO_MODELS),
                ("POST", "/v1/messages"): (400, {}),
            }
        )

    serve(_recorded_status(flash, "UD-IQ1_M"))
    endpoint_id = await _create_studio_endpoint(client, headers)
    await _refresh(client, headers, endpoint_id)
    await session.execute(
        sa.update(EndpointModel)
        .where(EndpointModel.model_id == flash)
        .values(judge_certified_at=datetime.now(UTC))
    )

    serve(_recorded_status(flash, "UD-IQ1_M", cache_type_kv="q8_0"))
    body = await _refresh(client, headers, endpoint_id)

    (model,) = body["models"]
    assert model["load_options"]["settings"]["cache_type_kv"] == "q8_0"
    assert model["judge_certified"] is True


async def test_a_transport_exception_during_load_fails_the_job_and_unblocks_next(
    client: httpx.AsyncClient, users: dict[str, str], api_app
) -> None:
    headers = as_user(users["contributor"])
    api_app.state.endpoint_transport = FakeServer(
        {
            ("GET", "/v1/status"): (200, UNSLOTH_STUDIO_STATUS_IDLE),
            ("GET", "/version"): (200, {"version": "0.1"}),
            ("GET", "/v1/models"): (200, UNSLOTH_STUDIO_MODELS),
            ("POST", "/v1/messages"): (400, {}),
        }
    )
    endpoint_id = await _create_studio_endpoint(client, headers)
    body = await _refresh(client, headers, endpoint_id)
    (model,) = body["models"]
    alias = model["gateway_alias"]

    class RaisingServer(FakeServer):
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
                raise httpx.ConnectError("boom")
            return await super().request(
                method,
                url,
                headers=headers,
                resolved_ip=resolved_ip,
                server_hostname=server_hostname,
                json_body=json_body,
            )

    api_app.state.endpoint_transport = RaisingServer(
        {
            ("GET", "/v1/status"): (200, UNSLOTH_STUDIO_STATUS_IDLE),
            ("GET", "/version"): (200, {"version": "0.1"}),
            ("GET", "/v1/models"): (200, UNSLOTH_STUDIO_MODELS),
            ("POST", "/v1/messages"): (400, {}),
        }
    )
    first = await client.post(
        f"/settings/endpoints/{endpoint_id}/models/{alias}/load",
        json={"context_length": 65536, "lanes": 4},
        headers=headers,
    )
    assert first.status_code == 202, first.text
    task = api_app.state.studio_loads[__import__("uuid").UUID(endpoint_id)]
    await task
    job = await _stored_job(api_app, endpoint_id)
    assert job.state == "failed"
    assert job.error

    second = await client.post(
        f"/settings/endpoints/{endpoint_id}/models/{alias}/load",
        json={"context_length": 65536, "lanes": 4},
        headers=headers,
    )
    assert second.status_code == 202, second.text
    # The task sessionmaker binds to session.bind, so the load task has its own
    # session; settle it before teardown closes the engine under it.
    await api_app.state.studio_loads[__import__("uuid").UUID(endpoint_id)]


async def test_load_progress_with_no_job_derives_loading_from_the_live_phase(
    client: httpx.AsyncClient, users: dict[str, str], api_app
) -> None:
    headers = as_user(users["contributor"])
    api_app.state.endpoint_transport = FakeServer(
        {
            ("GET", "/v1/status"): (200, UNSLOTH_STUDIO_STATUS_IDLE),
            ("GET", "/version"): (200, {"version": "0.1"}),
            ("GET", "/v1/models"): (200, UNSLOTH_STUDIO_MODELS),
            ("POST", "/v1/messages"): (400, {}),
        }
    )
    endpoint_id = await _create_studio_endpoint(client, headers)
    body = await _refresh(client, headers, endpoint_id)
    (model,) = body["models"]
    alias = model["gateway_alias"]

    # No job registered for this endpoint at all; only a live active phase.
    api_app.state.endpoint_transport = FakeServer(
        {
            ("GET", "/v1/status"): (200, UNSLOTH_STUDIO_STATUS_IDLE),
            ("GET", "/v1/load-progress"): (
                200,
                {
                    "phase": "mmap",
                    "bytes_loaded": 10,
                    "bytes_total": 100,
                    "fraction": 0.1,
                },
            ),
        }
    )
    progress = await client.get(
        f"/settings/endpoints/{endpoint_id}/models/{alias}/load-progress",
        headers=headers,
    )
    assert progress.status_code == 200, progress.text
    assert progress.json()["state"] == "loading"


async def test_progress_never_fails_a_model_nobody_saved_settings_for(
    client: httpx.AsyncClient, users: dict[str, str], api_app
) -> None:
    """Reloaded from Studio's own UI at another context, with no saved request: the
    stored facts are an observation, not a request, so the model reads loaded."""
    headers = as_user(users["contributor"])
    loaded = {
        **UNSLOTH_STUDIO_STATUS_IDLE,
        "active_model": "unsloth/Qwen3.8-Flash-Next-GGUF",
        "model_identifier": "unsloth/Qwen3.8-Flash-Next-GGUF",
        "is_gguf": True,
        "context_length": 65536,
        "parallel_slots": 4,
        "gguf_variant": "UD-IQ1_M",
    }
    api_app.state.endpoint_transport = FakeServer(
        {
            ("GET", "/v1/status"): (200, loaded),
            ("GET", "/version"): (200, {"version": "0.1"}),
            ("GET", "/v1/models"): (200, UNSLOTH_STUDIO_MODELS),
            ("POST", "/v1/messages"): (400, {}),
        }
    )
    endpoint_id = await _create_studio_endpoint(client, headers)
    (model,) = (await _refresh(client, headers, endpoint_id))["models"]

    api_app.state.endpoint_transport = FakeServer(
        {
            ("GET", "/v1/status"): (200, {**loaded, "context_length": 131072}),
            ("GET", "/v1/load-progress"): (200, {"phase": None}),
        }
    )
    progress = await client.get(
        f"/settings/endpoints/{endpoint_id}/models/{model['gateway_alias']}/load-progress",
        headers=headers,
    )

    assert progress.status_code == 200, progress.text
    assert progress.json()["state"] == "loaded"


async def test_unload_clears_the_job_registry_entry(
    client: httpx.AsyncClient, users: dict[str, str], api_app
) -> None:
    headers = as_user(users["contributor"])
    api_app.state.endpoint_transport = FakeServer(
        {
            ("GET", "/v1/status"): (200, UNSLOTH_STUDIO_STATUS_IDLE),
            ("GET", "/version"): (200, {"version": "0.1"}),
            ("GET", "/v1/models"): (200, UNSLOTH_STUDIO_MODELS),
            ("POST", "/v1/messages"): (400, {}),
        }
    )
    endpoint_id = await _create_studio_endpoint(client, headers)
    body = await _refresh(client, headers, endpoint_id)
    (model,) = body["models"]
    alias = model["gateway_alias"]

    status_after_load = {
        **UNSLOTH_STUDIO_STATUS_IDLE,
        "active_model": "unsloth/Qwen3.8-Flash-Next-GGUF",
        "model_identifier": "unsloth/Qwen3.8-Flash-Next-GGUF",
        "is_gguf": True,
        "context_length": 65536,
        "parallel_slots": 4,
        "gguf_variant": "UD-IQ1_M",
    }
    fake = FakeServer(
        {
            ("GET", "/v1/status"): (200, status_after_load),
            ("GET", "/version"): (200, {"version": "0.1"}),
            ("GET", "/v1/models"): (200, UNSLOTH_STUDIO_MODELS),
            ("POST", "/v1/messages"): (400, {}),
            ("POST", "/v1/load"): (
                200,
                _load_response("v1_load_response_flashnext_64k.json"),
            ),
        }
    )
    api_app.state.endpoint_transport = fake
    load = await client.post(
        f"/settings/endpoints/{endpoint_id}/models/{alias}/load",
        json={"context_length": 65536, "lanes": 4},
        headers=headers,
    )
    assert load.status_code == 202, load.text
    endpoint_uuid = __import__("uuid").UUID(endpoint_id)
    task = api_app.state.studio_loads[endpoint_uuid]
    await task
    job = await _stored_job(api_app, endpoint_id)
    assert job.state == "loaded"
    # A load still waiting for running trials (PR 766, Codex): unload must cancel
    # it, or it sends /v1/load once they drain and the model is resident again.
    waiting = asyncio.create_task(asyncio.sleep(3600))
    api_app.state.studio_loads[endpoint_uuid] = waiting

    fake.routes[("POST", "/v1/unload")] = (
        200,
        {"status": "unloaded", "model": "unsloth/Qwen3.8-Flash-Next-GGUF"},
    )
    fake.routes[("GET", "/v1/status")] = (200, UNSLOTH_STUDIO_STATUS_IDLE)
    fake.routes[("GET", "/v1/load-progress")] = (
        200,
        {"phase": None, "bytes_loaded": 0, "bytes_total": 0, "fraction": 0.0},
    )
    unloaded = await client.post(
        f"/settings/endpoints/{endpoint_id}/models/{alias}/unload", headers=headers
    )
    assert unloaded.status_code == 200, unloaded.text
    assert endpoint_uuid not in api_app.state.studio_loads
    assert await _stored_job(api_app, endpoint_id) is None
    await asyncio.sleep(0)
    assert waiting.cancelled()

    progress = await client.get(
        f"/settings/endpoints/{endpoint_id}/models/{alias}/load-progress",
        headers=headers,
    )
    assert progress.status_code == 200, progress.text
    assert progress.json()["state"] != "loaded"


async def test_unload_keeps_another_aliases_queued_load(
    client: httpx.AsyncClient, users: dict[str, str], api_app
) -> None:
    headers = as_user(users["contributor"])
    api_app.state.endpoint_transport = FakeServer(
        {
            ("GET", "/v1/status"): (200, UNSLOTH_STUDIO_STATUS_IDLE),
            ("GET", "/version"): (200, {"version": "0.1"}),
            ("GET", "/v1/models"): (200, UNSLOTH_STUDIO_MODELS),
            ("POST", "/v1/messages"): (400, {}),
        }
    )
    endpoint_id = await _create_studio_endpoint(client, headers)
    body = await _refresh(client, headers, endpoint_id)
    (model,) = body["models"]
    alias = model["gateway_alias"]

    status_after_load = {
        **UNSLOTH_STUDIO_STATUS_IDLE,
        "active_model": "unsloth/Qwen3.8-Flash-Next-GGUF",
        "model_identifier": "unsloth/Qwen3.8-Flash-Next-GGUF",
        "is_gguf": True,
        "context_length": 65536,
        "parallel_slots": 4,
        "gguf_variant": "UD-IQ1_M",
    }
    fake = FakeServer(
        {
            ("GET", "/v1/status"): (200, status_after_load),
            ("GET", "/version"): (200, {"version": "0.1"}),
            ("GET", "/v1/models"): (200, UNSLOTH_STUDIO_MODELS),
            ("POST", "/v1/messages"): (400, {}),
            ("POST", "/v1/load"): (
                200,
                _load_response("v1_load_response_flashnext_64k.json"),
            ),
        }
    )
    api_app.state.endpoint_transport = fake
    load = await client.post(
        f"/settings/endpoints/{endpoint_id}/models/{alias}/load",
        json={"context_length": 65536, "lanes": 4},
        headers=headers,
    )
    assert load.status_code == 202, load.text
    endpoint_uuid = __import__("uuid").UUID(endpoint_id)
    task = api_app.state.studio_loads[endpoint_uuid]
    await task
    job = await _stored_job(api_app, endpoint_id)
    assert job.state == "loaded"
    # A load still waiting for running trials (PR 766, Codex): unload must cancel
    # it, or it sends /v1/load once they drain and the model is resident again.
    waiting = asyncio.create_task(asyncio.sleep(3600))
    api_app.state.studio_loads[endpoint_uuid] = waiting
    # Gitar (PR 766): the tracked load is another alias's, queued behind trials.
    async with api_app.state.sessionmaker() as writer:
        await writer.execute(
            sa.update(StudioLoadJob)
            .where(StudioLoadJob.endpoint_id == endpoint_uuid)
            .values(gateway_alias="sh-another-alias")
        )
        await writer.commit()

    fake.routes[("POST", "/v1/unload")] = (
        200,
        {"status": "unloaded", "model": "unsloth/Qwen3.8-Flash-Next-GGUF"},
    )
    fake.routes[("GET", "/v1/status")] = (200, UNSLOTH_STUDIO_STATUS_IDLE)
    fake.routes[("GET", "/v1/load-progress")] = (
        200,
        {"phase": None, "bytes_loaded": 0, "bytes_total": 0, "fraction": 0.0},
    )
    unloaded = await client.post(
        f"/settings/endpoints/{endpoint_id}/models/{alias}/unload", headers=headers
    )
    assert unloaded.status_code == 200, unloaded.text
    assert api_app.state.studio_loads[endpoint_uuid] is waiting
    retained = await _stored_job(api_app, endpoint_id)
    assert retained.gateway_alias == "sh-another-alias"
    await asyncio.sleep(0)
    assert not waiting.cancelled()
    waiting.cancel()
    await asyncio.gather(waiting, return_exceptions=True)


async def test_unload_translates_a_studio_error_to_502(
    client: httpx.AsyncClient, users: dict[str, str], api_app
) -> None:
    headers = as_user(users["contributor"])
    api_app.state.endpoint_transport = FakeServer(
        {
            ("GET", "/v1/status"): (200, UNSLOTH_STUDIO_STATUS_IDLE),
            ("GET", "/version"): (200, {"version": "0.1"}),
            ("GET", "/v1/models"): (200, UNSLOTH_STUDIO_MODELS),
            ("POST", "/v1/messages"): (400, {}),
        }
    )
    endpoint_id = await _create_studio_endpoint(client, headers)
    body = await _refresh(client, headers, endpoint_id)
    (model,) = body["models"]
    alias = model["gateway_alias"]

    api_app.state.endpoint_transport = FakeServer(
        {
            ("GET", "/v1/status"): (200, UNSLOTH_STUDIO_STATUS_IDLE),
            ("GET", "/version"): (200, {"version": "0.1"}),
            ("GET", "/v1/models"): (200, UNSLOTH_STUDIO_MODELS),
            ("POST", "/v1/messages"): (400, {}),
            ("POST", "/v1/unload"): (
                400,
                _load_response("v1_unload_400_missing_model_path.json"),
            ),
        }
    )
    resp = await client.post(
        f"/settings/endpoints/{endpoint_id}/models/{alias}/unload", headers=headers
    )
    assert resp.status_code == 502, resp.text
    assert "model_path" in resp.json()["detail"]


async def test_load_progress_for_a_different_alias_is_not_reported_as_the_tracked_job(
    client: httpx.AsyncClient, users: dict[str, str], api_app
) -> None:
    headers = as_user(users["contributor"])
    api_app.state.endpoint_transport = FakeServer(
        {
            ("GET", "/v1/status"): (200, UNSLOTH_STUDIO_STATUS_IDLE),
            ("GET", "/version"): (200, {"version": "0.1"}),
            ("GET", "/v1/models"): (200, UNSLOTH_STUDIO_TWO_MODELS),
            ("POST", "/v1/messages"): (400, {}),
        }
    )
    endpoint_id = await _create_studio_endpoint(client, headers)
    body = await _refresh(client, headers, endpoint_id)
    by_model_id = {m["model_id"]: m for m in body["models"]}
    alias_a = by_model_id["unsloth/Qwen3.8-Flash-Next-GGUF"]["gateway_alias"]
    alias_b = by_model_id["unsloth/Qwen3.5-4B-GGUF"]["gateway_alias"]

    status_after_load = {
        **UNSLOTH_STUDIO_STATUS_IDLE,
        "active_model": "unsloth/Qwen3.8-Flash-Next-GGUF",
        "model_identifier": "unsloth/Qwen3.8-Flash-Next-GGUF",
        "is_gguf": True,
        "context_length": 65536,
        "parallel_slots": 4,
        "gguf_variant": "UD-IQ1_M",
    }
    fake = FakeServer(
        {
            ("GET", "/v1/status"): (200, status_after_load),
            ("GET", "/version"): (200, {"version": "0.1"}),
            ("GET", "/v1/models"): (200, UNSLOTH_STUDIO_TWO_MODELS),
            ("POST", "/v1/messages"): (400, {}),
            ("POST", "/v1/load"): (
                200,
                _load_response("v1_load_response_flashnext_64k.json"),
            ),
            ("GET", "/v1/load-progress"): (
                200,
                {"phase": None, "bytes_loaded": 0, "bytes_total": 0, "fraction": 0.0},
            ),
        }
    )
    api_app.state.endpoint_transport = fake
    load_a = await client.post(
        f"/settings/endpoints/{endpoint_id}/models/{alias_a}/load",
        json={"context_length": 65536, "lanes": 4},
        headers=headers,
    )
    assert load_a.status_code == 202, load_a.text
    task = api_app.state.studio_loads[__import__("uuid").UUID(endpoint_id)]
    await task
    job = await _stored_job(api_app, endpoint_id)
    assert job.state == "loaded"
    assert job.gateway_alias == alias_a

    progress_b = await client.get(
        f"/settings/endpoints/{endpoint_id}/models/{alias_b}/load-progress",
        headers=headers,
    )
    assert progress_b.status_code == 200, progress_b.text
    assert progress_b.json()["state"] != "loaded"


async def test_a_partial_gateway_refusal_after_load_still_persists_first_row(
    client: httpx.AsyncClient, users: dict[str, str], api_app
) -> None:
    headers = as_user(users["contributor"])
    api_app.state.endpoint_transport = FakeServer(
        {
            ("GET", "/v1/status"): (200, UNSLOTH_STUDIO_STATUS_IDLE),
            ("GET", "/version"): (200, {"version": "0.1"}),
            ("GET", "/v1/models"): (200, UNSLOTH_STUDIO_TWO_MODELS),
            ("POST", "/v1/messages"): (400, {}),
        }
    )
    endpoint_id = await _create_studio_endpoint(client, headers)
    body = await _refresh(client, headers, endpoint_id)
    by_model_id = {m["model_id"]: m for m in body["models"]}
    alias_a = by_model_id["unsloth/Qwen3.8-Flash-Next-GGUF"]["gateway_alias"]
    alias_b = by_model_id["unsloth/Qwen3.5-4B-GGUF"]["gateway_alias"]

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/model/update":
            sent = json.loads(request.content or b"{}")
            if sent.get("model_name") == alias_b:
                return httpx.Response(500, json={"error": "boom"})
            return httpx.Response(200, json={})
        if request.url.path == "/key/generate":
            return httpx.Response(200, json={"key": "sk-virtual", "token_id": "tok-1"})
        return httpx.Response(200, json={})

    http = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    proxy = LiteLlmProxyClient(
        base_url="http://localhost:4000", master_key="sk-master", http=http
    )
    api_app.state.services = dataclasses.replace(
        api_app.state.services, litellm_proxy=proxy
    )

    status_after_load = {
        **UNSLOTH_STUDIO_STATUS_IDLE,
        "active_model": "unsloth/Qwen3.8-Flash-Next-GGUF",
        "model_identifier": "unsloth/Qwen3.8-Flash-Next-GGUF",
        "is_gguf": True,
        "context_length": 65536,
        "parallel_slots": 4,
        "gguf_variant": "UD-IQ1_M",
    }
    fake = FakeServer(
        {
            ("GET", "/v1/status"): (200, status_after_load),
            ("GET", "/version"): (200, {"version": "0.1"}),
            ("GET", "/v1/models"): (200, UNSLOTH_STUDIO_TWO_MODELS),
            ("POST", "/v1/messages"): (400, {}),
            ("POST", "/v1/load"): (
                200,
                _load_response("v1_load_response_flashnext_64k.json"),
            ),
        }
    )
    api_app.state.endpoint_transport = fake
    load = await client.post(
        f"/settings/endpoints/{endpoint_id}/models/{alias_a}/load",
        json={"context_length": 65536, "lanes": 4},
        headers=headers,
    )
    assert load.status_code == 202, load.text
    task = api_app.state.studio_loads[__import__("uuid").UUID(endpoint_id)]
    await task
    job = await _stored_job(api_app, endpoint_id)
    assert job.state == "loaded"

    listed = await client.get(f"/settings/endpoints/{endpoint_id}", headers=headers)
    models = listed.json()["models"]
    aliases = {m["gateway_alias"] for m in models}
    assert alias_a in aliases
    assert alias_b not in aliases
    a_model = next(m for m in models if m["gateway_alias"] == alias_a)
    assert a_model["loaded"] is True


async def test_revoking_an_endpoint_evicts_its_load_job(
    client: httpx.AsyncClient, users: dict[str, str], api_app
) -> None:
    from datetime import UTC, datetime

    headers = as_user(users["contributor"])
    api_app.state.endpoint_transport = FakeServer(
        {
            ("GET", "/v1/status"): (200, UNSLOTH_STUDIO_STATUS_IDLE),
            ("GET", "/version"): (200, {"version": "0.1"}),
            ("GET", "/v1/models"): (200, UNSLOTH_STUDIO_MODELS),
            ("POST", "/v1/messages"): (400, {}),
        }
    )
    endpoint_id = await _create_studio_endpoint(client, headers)
    endpoint_uuid = __import__("uuid").UUID(endpoint_id)
    # A terminal job left over from an earlier load, not tied to this revoke.
    await _seed_job(
        api_app, endpoint_id, "req-x", "some-alias", datetime.now(UTC), state="loaded"
    )

    revoked = await client.delete(f"/settings/endpoints/{endpoint_id}", headers=headers)
    assert revoked.status_code == 200, revoked.text
    assert endpoint_uuid not in api_app.state.studio_loads
    assert await _stored_job(api_app, endpoint_id) is None


async def test_revoking_an_endpoint_cancels_its_loading_task(
    client: httpx.AsyncClient, users: dict[str, str], api_app
) -> None:
    headers = as_user(users["contributor"])
    api_app.state.endpoint_transport = FakeServer(
        {
            ("GET", "/v1/status"): (200, UNSLOTH_STUDIO_STATUS_IDLE),
            ("GET", "/version"): (200, {"version": "0.1"}),
            ("GET", "/v1/models"): (200, UNSLOTH_STUDIO_MODELS),
            ("POST", "/v1/messages"): (400, {}),
        }
    )
    endpoint_id = await _create_studio_endpoint(client, headers)
    body = await _refresh(client, headers, endpoint_id)
    (model,) = body["models"]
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
        }
    )
    api_app.state.endpoint_transport = blocking
    load = await client.post(
        f"/settings/endpoints/{endpoint_id}/models/{alias}/load",
        json={"context_length": 65536, "lanes": 4},
        headers=headers,
    )
    assert load.status_code == 202, load.text
    endpoint_uuid = __import__("uuid").UUID(endpoint_id)
    task = api_app.state.studio_loads[endpoint_uuid]
    assert not task.done()

    revoked = await client.delete(f"/settings/endpoints/{endpoint_id}", headers=headers)
    assert revoked.status_code == 200, revoked.text

    _done, pending = await asyncio.wait([task], timeout=2)
    assert not pending, "task did not finish (was it cancelled?)"
    assert task.cancelled()
    assert endpoint_uuid not in api_app.state.studio_loads
    assert await _stored_job(api_app, endpoint_id) is None


async def test_unload_evicts_the_job_and_persists_partial_state_on_refusal(
    client: httpx.AsyncClient, users: dict[str, str], api_app
) -> None:
    from datetime import UTC, datetime

    headers = as_user(users["contributor"])
    api_app.state.endpoint_transport = FakeServer(
        {
            ("GET", "/v1/status"): (200, UNSLOTH_STUDIO_STATUS_IDLE),
            ("GET", "/version"): (200, {"version": "0.1"}),
            ("GET", "/v1/models"): (200, UNSLOTH_STUDIO_TWO_MODELS),
            ("POST", "/v1/messages"): (400, {}),
        }
    )
    endpoint_id = await _create_studio_endpoint(client, headers)
    body = await _refresh(client, headers, endpoint_id)
    by_model_id = {m["model_id"]: m for m in body["models"]}
    alias_a = by_model_id["unsloth/Qwen3.8-Flash-Next-GGUF"]["gateway_alias"]
    alias_b = by_model_id["unsloth/Qwen3.5-4B-GGUF"]["gateway_alias"]

    endpoint_uuid = __import__("uuid").UUID(endpoint_id)
    await _seed_job(
        api_app, endpoint_id, "req-x", alias_a, datetime.now(UTC), state="loaded"
    )

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/model/update":
            sent = json.loads(request.content or b"{}")
            if sent.get("model_name") == alias_b:
                return httpx.Response(500, json={"error": "boom"})
            return httpx.Response(200, json={})
        if request.url.path == "/key/generate":
            return httpx.Response(200, json={"key": "sk-virtual", "token_id": "tok-1"})
        return httpx.Response(200, json={})

    http = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    proxy = LiteLlmProxyClient(
        base_url="http://localhost:4000", master_key="sk-master", http=http
    )
    api_app.state.services = dataclasses.replace(
        api_app.state.services, litellm_proxy=proxy
    )
    api_app.state.endpoint_transport = FakeServer(
        {
            ("GET", "/v1/status"): (200, UNSLOTH_STUDIO_STATUS_IDLE),
            ("GET", "/version"): (200, {"version": "0.1"}),
            ("GET", "/v1/models"): (200, UNSLOTH_STUDIO_TWO_MODELS),
            ("POST", "/v1/messages"): (400, {}),
            ("POST", "/v1/unload"): (
                200,
                {"status": "unloaded", "model": "unsloth/Qwen3.8-Flash-Next-GGUF"},
            ),
        }
    )
    resp = await client.post(
        f"/settings/endpoints/{endpoint_id}/models/{alias_a}/unload", headers=headers
    )
    assert resp.status_code == 409, resp.text
    assert endpoint_uuid not in api_app.state.studio_loads
    assert await _stored_job(api_app, endpoint_id) is None

    listed = await client.get(f"/settings/endpoints/{endpoint_id}", headers=headers)
    aliases = {m["gateway_alias"] for m in listed.json()["models"]}
    assert alias_a in aliases
    assert alias_b not in aliases


async def test_progress_reports_a_terminal_job_when_studio_is_unreachable(
    client: httpx.AsyncClient, users: dict[str, str], api_app
) -> None:
    from datetime import UTC, datetime

    headers = as_user(users["contributor"])
    api_app.state.endpoint_transport = FakeServer(
        {
            ("GET", "/v1/status"): (200, UNSLOTH_STUDIO_STATUS_IDLE),
            ("GET", "/version"): (200, {"version": "0.1"}),
            ("GET", "/v1/models"): (200, UNSLOTH_STUDIO_MODELS),
            ("POST", "/v1/messages"): (400, {}),
        }
    )
    endpoint_id = await _create_studio_endpoint(client, headers)
    body = await _refresh(client, headers, endpoint_id)
    (model,) = body["models"]
    alias = model["gateway_alias"]

    await _seed_job(
        api_app,
        endpoint_id,
        "req-x",
        alias,
        datetime.now(UTC),
        state="failed",
        error="boom from studio",
    )

    class RaisingServer(FakeServer):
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
            if method == "GET" and url.endswith("/v1/load-progress"):
                raise httpx.ConnectError("unreachable")
            return await super().request(
                method,
                url,
                headers=headers,
                resolved_ip=resolved_ip,
                server_hostname=server_hostname,
                json_body=json_body,
            )

    api_app.state.endpoint_transport = RaisingServer({})

    resp = await client.get(
        f"/settings/endpoints/{endpoint_id}/models/{alias}/load-progress",
        headers=headers,
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["state"] == "failed"
    assert resp.json()["error"] == "boom from studio"


async def test_progress_for_an_idle_alias_while_another_loads_is_idle_with_no_payload(
    client: httpx.AsyncClient, users: dict[str, str], api_app
) -> None:
    headers = as_user(users["contributor"])
    api_app.state.endpoint_transport = FakeServer(
        {
            ("GET", "/v1/status"): (200, UNSLOTH_STUDIO_STATUS_IDLE),
            ("GET", "/version"): (200, {"version": "0.1"}),
            ("GET", "/v1/models"): (200, UNSLOTH_STUDIO_TWO_MODELS),
            ("POST", "/v1/messages"): (400, {}),
        }
    )
    endpoint_id = await _create_studio_endpoint(client, headers)
    body = await _refresh(client, headers, endpoint_id)
    by_model_id = {m["model_id"]: m for m in body["models"]}
    alias_a = by_model_id["unsloth/Qwen3.8-Flash-Next-GGUF"]["gateway_alias"]
    alias_b = by_model_id["unsloth/Qwen3.5-4B-GGUF"]["gateway_alias"]

    blocking = BlockingLoadServer(
        {
            ("GET", "/v1/status"): (200, UNSLOTH_STUDIO_STATUS_IDLE),
            ("GET", "/version"): (200, {"version": "0.1"}),
            ("GET", "/v1/models"): (200, UNSLOTH_STUDIO_TWO_MODELS),
            ("POST", "/v1/messages"): (400, {}),
            ("POST", "/v1/load"): (
                200,
                _load_response("v1_load_response_flashnext_64k.json"),
            ),
            ("GET", "/v1/load-progress"): (
                200,
                {
                    "phase": "mmap",
                    "bytes_loaded": 10,
                    "bytes_total": 100,
                    "fraction": 0.1,
                },
            ),
        }
    )
    api_app.state.endpoint_transport = blocking
    load_a = await client.post(
        f"/settings/endpoints/{endpoint_id}/models/{alias_a}/load",
        json={"context_length": 65536, "lanes": 4},
        headers=headers,
    )
    assert load_a.status_code == 202, load_a.text

    progress_b = await client.get(
        f"/settings/endpoints/{endpoint_id}/models/{alias_b}/load-progress",
        headers=headers,
    )
    assert progress_b.status_code == 200, progress_b.text
    body_b = progress_b.json()
    assert body_b["state"] == "idle"
    assert body_b["fraction"] is None
    assert body_b["bytes_loaded"] is None
    assert body_b["bytes_total"] is None
    assert body_b["phase"] is None

    blocking.release.set()
    endpoint_uuid = __import__("uuid").UUID(endpoint_id)
    task = api_app.state.studio_loads[endpoint_uuid]
    await task


async def test_a_routing_change_during_load_fails_the_job_and_skips_refresh(
    client: httpx.AsyncClient, users: dict[str, str], api_app
) -> None:
    headers = as_user(users["contributor"])
    api_app.state.endpoint_transport = FakeServer(
        {
            ("GET", "/v1/status"): (200, UNSLOTH_STUDIO_STATUS_IDLE),
            ("GET", "/version"): (200, {"version": "0.1"}),
            ("GET", "/v1/models"): (200, UNSLOTH_STUDIO_MODELS),
            ("POST", "/v1/messages"): (400, {}),
        }
    )
    endpoint_id = await _create_studio_endpoint(client, headers)
    body = await _refresh(client, headers, endpoint_id)
    (model,) = body["models"]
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
        }
    )
    api_app.state.endpoint_transport = blocking
    load = await client.post(
        f"/settings/endpoints/{endpoint_id}/models/{alias}/load",
        json={"context_length": 65536, "lanes": 4},
        headers=headers,
    )
    assert load.status_code == 202, load.text
    await asyncio.wait_for(blocking.reached.wait(), timeout=5)

    api_app.state.endpoint_resolver.mapping["models2.example.com"] = ("2.2.2.2",)
    patch = await client.patch(
        f"/settings/endpoints/{endpoint_id}",
        json={"public_url": "https://models2.example.com"},
        headers=headers,
    )
    assert patch.status_code == 200, patch.text

    blocking.release.set()
    endpoint_uuid = __import__("uuid").UUID(endpoint_id)
    task = api_app.state.studio_loads[endpoint_uuid]
    await task
    job = await _stored_job(api_app, endpoint_id)
    assert job.state == "failed"
    assert job.error == "endpoint routing changed during load"


async def test_a_stale_loaded_job_is_reconciled_with_live_status(
    client: httpx.AsyncClient, users: dict[str, str], api_app
) -> None:
    from datetime import UTC, datetime
    from uuid import UUID

    headers = as_user(users["contributor"])
    api_app.state.endpoint_transport = FakeServer(
        {
            ("GET", "/v1/status"): (200, UNSLOTH_STUDIO_STATUS_IDLE),
            ("GET", "/version"): (200, {"version": "0.1"}),
            ("GET", "/v1/models"): (200, UNSLOTH_STUDIO_MODELS),
            ("POST", "/v1/messages"): (400, {}),
        }
    )
    endpoint_id = await _create_studio_endpoint(client, headers)
    body = await _refresh(client, headers, endpoint_id)
    (model,) = body["models"]
    alias = model["gateway_alias"]

    # A load this process completed, but Studio has since dropped the model.
    await _seed_job(
        api_app, endpoint_id, "req-x", alias, datetime.now(UTC), state="loaded"
    )
    api_app.state.endpoint_transport = FakeServer(
        {
            ("GET", "/v1/status"): (200, UNSLOTH_STUDIO_STATUS_IDLE),
            ("GET", "/v1/load-progress"): (200, {"phase": None}),
        }
    )
    resp = await client.get(
        f"/settings/endpoints/{endpoint_id}/models/{alias}/load-progress",
        headers=headers,
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["state"] == "idle"
    assert UUID(endpoint_id) not in api_app.state.studio_loads
    historical = await _stored_job(api_app, endpoint_id)
    assert historical.state == "loaded"


async def test_progress_with_no_job_translates_a_transport_failure_to_502(
    client: httpx.AsyncClient, users: dict[str, str], api_app
) -> None:
    headers = as_user(users["contributor"])
    api_app.state.endpoint_transport = FakeServer(
        {
            ("GET", "/v1/status"): (200, UNSLOTH_STUDIO_STATUS_IDLE),
            ("GET", "/version"): (200, {"version": "0.1"}),
            ("GET", "/v1/models"): (200, UNSLOTH_STUDIO_MODELS),
            ("POST", "/v1/messages"): (400, {}),
        }
    )
    endpoint_id = await _create_studio_endpoint(client, headers)
    body = await _refresh(client, headers, endpoint_id)
    (model,) = body["models"]
    alias = model["gateway_alias"]

    class UnreachableServer(FakeServer):
        async def request(self, method: str, url: str, **kwargs: Any) -> HttpResponse:
            raise httpx.ConnectError("connection refused")

    api_app.state.studio_loads.clear()
    api_app.state.endpoint_transport = UnreachableServer({})
    resp = await client.get(
        f"/settings/endpoints/{endpoint_id}/models/{alias}/load-progress",
        headers=headers,
    )
    assert resp.status_code == 502, resp.text
    assert "connection refused" in resp.json()["detail"]


async def test_a_cancelled_load_clears_the_loaded_alias_too(
    client: httpx.AsyncClient, users: dict[str, str], api_app, monkeypatch
) -> None:
    """Codex P1 (PR 430): the backstop and shutdown cancel the task mid-load,
    leaving `state` at "loading" while the evicted alias still reads loaded."""
    import asyncio as _asyncio
    import uuid as _uuid

    headers = as_user(users["contributor"])
    loaded_status = {
        **UNSLOTH_STUDIO_STATUS_IDLE,
        "active_model": "unsloth/Qwen3.8-Flash-Next-GGUF",
        "model_identifier": "unsloth/Qwen3.8-Flash-Next-GGUF",
        "is_gguf": True,
        "context_length": 65536,
        "parallel_slots": 4,
        "gguf_variant": "UD-IQ1_M",
    }
    routes = {
        ("GET", "/v1/status"): (200, loaded_status),
        ("GET", "/version"): (200, {"version": "0.1"}),
        ("GET", "/v1/models"): (200, UNSLOTH_STUDIO_TWO_MODELS),
        ("POST", "/v1/messages"): (400, {}),
    }
    api_app.state.endpoint_transport = FakeServer(routes)
    endpoint_id = await _create_studio_endpoint(client, headers)
    body = await _refresh(client, headers, endpoint_id)
    first = next(
        row for row in body["models"] if row["model_id"].endswith("Flash-Next-GGUF")
    )
    second = next(
        row for row in body["models"] if row["model_id"].endswith("Qwen3.5-4B-GGUF")
    )
    assert first["loaded"] is True

    api_app.state.endpoint_transport = FakeServer(
        {
            **routes,
            ("POST", "/v1/load"): (
                200,
                _load_response("v1_load_response_flashnext_64k.json"),
            ),
        }
    )
    started = _asyncio.Event()

    async def _hang(*args, **kwargs):
        started.set()
        await _asyncio.Event().wait()

    monkeypatch.setattr("ge_api.services.studio_control.refresh_endpoint", _hang)
    load = await client.post(
        f"/settings/endpoints/{endpoint_id}/models/{second['gateway_alias']}/load",
        json={"context_length": 65536, "lanes": 4},
        headers=headers,
    )
    assert load.status_code == 202, load.text

    task = api_app.state.studio_loads[_uuid.UUID(endpoint_id)]
    await started.wait()
    task.cancel()
    with pytest.raises(_asyncio.CancelledError):
        await task
    job = await _stored_job(api_app, endpoint_id)
    assert job.state == "loading"
    async with api_app.state.sessionmaker() as reader:
        endpoint = await reader.get(ModelEndpoint, _uuid.UUID(endpoint_id))
        assert endpoint.studio_load_expires_at is None

    listed = await client.get(f"/settings/endpoints/{endpoint_id}", headers=headers)
    assert listed.status_code == 200, listed.text
    assert all(row["loaded"] is not True for row in listed.json()["models"])
    progress = await client.get(
        f"/settings/endpoints/{endpoint_id}/models/{second['gateway_alias']}/load-progress",
        headers=headers,
    )
    assert progress.status_code == 200, progress.text
    assert progress.json()["state"] == "failed"
    assert "interrupted" in progress.json()["error"].lower()


async def test_a_dropped_connection_after_the_load_was_sent_clears_the_loaded_alias(
    client: httpx.AsyncClient, users: dict[str, str], api_app
) -> None:
    """Codex P1 (ticket 440): Studio took the request and swapped models, then
    the reply was lost, so the evicted alias must not keep reading loaded."""
    import uuid as _uuid

    headers = as_user(users["contributor"])
    loaded_status = {
        **UNSLOTH_STUDIO_STATUS_IDLE,
        "active_model": "unsloth/Qwen3.8-Flash-Next-GGUF",
        "model_identifier": "unsloth/Qwen3.8-Flash-Next-GGUF",
        "is_gguf": True,
        "context_length": 65536,
        "parallel_slots": 4,
        "gguf_variant": "UD-IQ1_M",
    }
    routes = {
        ("GET", "/v1/status"): (200, loaded_status),
        ("GET", "/version"): (200, {"version": "0.1"}),
        ("GET", "/v1/models"): (200, UNSLOTH_STUDIO_TWO_MODELS),
        ("POST", "/v1/messages"): (400, {}),
    }
    api_app.state.endpoint_transport = FakeServer(routes)
    endpoint_id = await _create_studio_endpoint(client, headers)
    body = await _refresh(client, headers, endpoint_id)
    first = next(
        row for row in body["models"] if row["model_id"].endswith("Flash-Next-GGUF")
    )
    second = next(
        row for row in body["models"] if row["model_id"].endswith("Qwen3.5-4B-GGUF")
    )
    assert first["loaded"] is True

    class DropAfterSendServer(FakeServer):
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
            response = await super().request(
                method,
                url,
                headers=headers,
                resolved_ip=resolved_ip,
                server_hostname=server_hostname,
                json_body=json_body,
            )
            if method == "POST" and url.endswith("/v1/load"):
                raise httpx.ReadError("connection dropped after the swap")
            return response

    server = DropAfterSendServer(
        {
            **routes,
            ("POST", "/v1/load"): (
                200,
                _load_response("v1_load_response_flashnext_64k.json"),
            ),
        }
    )
    api_app.state.endpoint_transport = server
    load = await client.post(
        f"/settings/endpoints/{endpoint_id}/models/{second['gateway_alias']}/load",
        json={"context_length": 65536, "lanes": 4},
        headers=headers,
    )
    assert load.status_code == 202, load.text
    task = api_app.state.studio_loads[_uuid.UUID(endpoint_id)]
    await task
    job = await _stored_job(api_app, endpoint_id)
    assert job.state == "failed"
    assert any(call[0] == "POST" and call[2] == "/v1/load" for call in server.calls)

    listed = await client.get(f"/settings/endpoints/{endpoint_id}", headers=headers)
    assert listed.status_code == 200, listed.text
    assert all(row["loaded"] is not True for row in listed.json()["models"])


async def test_a_failed_load_stays_exclusive_until_its_flag_clear_lands(
    client: httpx.AsyncClient, users: dict[str, str], api_app, monkeypatch
) -> None:
    """PR 479 (Codex P2): a retry accepted between `failed` and the late flag
    clear would have its fresh `loaded=True` wiped; the endpoint stays owned."""
    import asyncio
    import uuid as _uuid

    from ge_api.services import studio_control

    headers = as_user(users["contributor"])
    loaded_status = {
        **UNSLOTH_STUDIO_STATUS_IDLE,
        "active_model": "unsloth/Qwen3.8-Flash-Next-GGUF",
        "model_identifier": "unsloth/Qwen3.8-Flash-Next-GGUF",
        "is_gguf": True,
        "context_length": 65536,
        "parallel_slots": 4,
        "gguf_variant": "UD-IQ1_M",
    }
    routes = {
        ("GET", "/v1/status"): (200, loaded_status),
        ("GET", "/version"): (200, {"version": "0.1"}),
        ("GET", "/v1/models"): (200, UNSLOTH_STUDIO_TWO_MODELS),
        ("POST", "/v1/messages"): (400, {}),
    }
    api_app.state.endpoint_transport = FakeServer(routes)
    endpoint_id = await _create_studio_endpoint(client, headers)
    body = await _refresh(client, headers, endpoint_id)
    second = next(
        row for row in body["models"] if row["model_id"].endswith("Qwen3.5-4B-GGUF")
    )

    class DropAfterSendServer(FakeServer):
        async def request(self, method: str, url: str, **kwargs: Any) -> HttpResponse:
            response = await super().request(method, url, **kwargs)
            if method == "POST" and url.endswith("/v1/load"):
                raise httpx.ReadError("connection dropped after the swap")
            return response

    api_app.state.endpoint_transport = DropAfterSendServer(
        {
            **routes,
            ("POST", "/v1/load"): (
                200,
                _load_response("v1_load_response_flashnext_64k.json"),
            ),
        }
    )
    release = asyncio.Event()
    cleanup_reached = asyncio.Event()
    original_finish = studio_control._finish_load

    async def held_finish(*args: Any, **kwargs: Any) -> None:
        """Hold cleanup before the failure and lease clear commit together."""
        cleanup_reached.set()
        await release.wait()
        await original_finish(*args, **kwargs)

    monkeypatch.setattr(studio_control, "_finish_load", held_finish)
    url = f"/settings/endpoints/{endpoint_id}/models/{second['gateway_alias']}/load"
    payload = {"context_length": 65536, "lanes": 4}
    first = await client.post(url, json=payload, headers=headers)
    assert first.status_code == 202, first.text
    task = api_app.state.studio_loads[_uuid.UUID(endpoint_id)]
    await asyncio.wait_for(cleanup_reached.wait(), timeout=2)
    job = await _stored_job(api_app, endpoint_id)
    assert job.state == "loading"

    retry = await client.post(url, json=payload, headers=headers)

    assert retry.status_code == 409, retry.text
    release.set()
    await task
    job = await _stored_job(api_app, endpoint_id)
    assert job.state == "failed"
    accepted = await client.post(url, json=payload, headers=headers)
    assert accepted.status_code == 202, accepted.text
    await api_app.state.studio_loads[_uuid.UUID(endpoint_id)]


async def test_load_refuses_silent_context_reduction_and_retains_requested_settings(
    client: httpx.AsyncClient, users: dict[str, str], api_app
) -> None:
    """The MUSE failure must surface at Save settings, before a trial starts."""
    from uuid import UUID

    headers = as_user(users["contributor"])
    routes = {
        ("GET", "/v1/status"): (200, UNSLOTH_STUDIO_STATUS_IDLE),
        ("GET", "/v1/models"): (200, UNSLOTH_STUDIO_MODELS),
        ("POST", "/v1/messages"): (400, {}),
    }
    api_app.state.endpoint_transport = FakeServer(routes)
    endpoint_id = await _create_studio_endpoint(client, headers)
    body = await _refresh(client, headers, endpoint_id)
    alias = body["models"][0]["gateway_alias"]
    routes[("POST", "/v1/load")] = (
        200,
        {"model": "unsloth/Qwen3.8-Flash-Next-GGUF", "context_length": 4096},
    )
    routes[("GET", "/v1/status")] = (
        200,
        {
            **UNSLOTH_STUDIO_STATUS_IDLE,
            "active_model": "unsloth/Qwen3.8-Flash-Next-GGUF",
            "model_identifier": "unsloth/Qwen3.8-Flash-Next-GGUF",
            "is_gguf": True,
            "gguf_variant": "UD-IQ1_M",
            "context_length": 4096,
            "parallel_slots": 1,
        },
    )
    api_app.state.endpoint_transport = FakeServer(routes)
    response = await client.post(
        f"/settings/endpoints/{endpoint_id}/models/{alias}/load",
        json={"context_length": 128000, "lanes": 1, "cache_type_kv": "q8_0"},
        headers=headers,
    )
    assert response.status_code == 202
    task = api_app.state.studio_loads[UUID(endpoint_id)]
    await task
    job = await _stored_job(api_app, endpoint_id)
    assert job.state == "failed"
    assert "requested 128000, actual 4096" in job.error
    listed = await client.get(f"/settings/endpoints/{endpoint_id}", headers=headers)
    model = listed.json()["models"][0]
    assert model["loaded"] is False
    assert model["load_options"]["requested"]["context_length"] == 128000
    assert model["load_options"]["requested"]["cache_type_kv"] == "q8_0"
    assert model["context_length"] == 4096

    api_app.state.studio_loads.clear()
    api_app.state.endpoint_transport.routes[("GET", "/v1/load-progress")] = (
        200,
        {"phase": None},
    )
    progress = await client.get(
        f"/settings/endpoints/{endpoint_id}/models/{alias}/load-progress",
        headers=headers,
    )
    assert progress.status_code == 200
    assert progress.json()["state"] == "failed"
    assert "requested 128000, actual 4096" in progress.json()["error"]
    status = routes[("GET", "/v1/status")][1]
    assert isinstance(status, dict)
    status["context_length"] = 128000
    progress = await client.get(
        f"/settings/endpoints/{endpoint_id}/models/{alias}/load-progress",
        headers=headers,
    )
    assert progress.status_code == 200
    assert progress.json()["state"] == "failed"
    assert "requested 128000, actual 4096" in progress.json()["error"]
    status["cache_type_kv"] = "q8_0"
    progress = await client.get(
        f"/settings/endpoints/{endpoint_id}/models/{alias}/load-progress",
        headers=headers,
    )
    assert progress.status_code == 200
    assert progress.json()["state"] == "loaded"


async def test_verified_live_progress_preserves_failed_load_outcome(
    client: httpx.AsyncClient, users: dict[str, str], api_app
) -> None:
    """Verified live settings win the display without rewriting stored facts."""
    headers = as_user(users["contributor"])
    server = FakeServer(
        {
            ("GET", "/v1/status"): (200, UNSLOTH_STUDIO_STATUS_IDLE),
            ("GET", "/v1/models"): (200, UNSLOTH_STUDIO_MODELS),
            ("POST", "/v1/messages"): (400, {}),
        }
    )
    api_app.state.endpoint_transport = server
    endpoint_id = await _create_studio_endpoint(client, headers)
    model = (await _refresh(client, headers, endpoint_id))["models"][0]
    alias = model["gateway_alias"]
    failure = "Studio model: requested 128000, actual 4096. Settings were not applied."
    await _seed_job(
        api_app,
        endpoint_id,
        "req-failed-settings",
        alias,
        datetime.now(UTC),
        state="failed",
        error=failure,
    )
    async with api_app.state.sessionmaker() as writer:
        await writer.execute(
            sa.update(EndpointModel)
            .where(EndpointModel.endpoint_id == UUID(endpoint_id))
            .values(
                loaded=False,
                context_length=4096,
                requested_load_options={"context_length": 128000, "lanes": 1},
            )
        )
        await writer.commit()
    async with api_app.state.sessionmaker() as reader:
        before_job = (
            await reader.execute(
                sa.select(*StudioLoadJob.__table__.c).where(
                    StudioLoadJob.endpoint_id == UUID(endpoint_id)
                )
            )
        ).one()
        before_model = (
            await reader.execute(
                sa.select(*EndpointModel.__table__.c).where(
                    EndpointModel.endpoint_id == UUID(endpoint_id)
                )
            )
        ).one()
    server.routes.update(
        {
            ("GET", "/v1/status"): (
                200,
                {
                    **UNSLOTH_STUDIO_STATUS_IDLE,
                    "active_model": model["model_id"],
                    "model_identifier": model["model_id"],
                    "is_gguf": True,
                    "gguf_variant": "UD-IQ1_M",
                    "context_length": 128000,
                    "parallel_slots": 1,
                },
            ),
            ("GET", "/v1/load-progress"): (200, {"phase": None}),
        }
    )
    progress = await client.get(
        f"/settings/endpoints/{endpoint_id}/models/{alias}/load-progress",
        headers=headers,
    )
    assert progress.status_code == 200, progress.text
    assert progress.json()["state"] == "loaded"
    assert progress.json()["error"] is None
    async with api_app.state.sessionmaker() as reader:
        after_job = (
            await reader.execute(
                sa.select(*StudioLoadJob.__table__.c).where(
                    StudioLoadJob.endpoint_id == UUID(endpoint_id)
                )
            )
        ).one()
        after_model = (
            await reader.execute(
                sa.select(*EndpointModel.__table__.c).where(
                    EndpointModel.endpoint_id == UUID(endpoint_id)
                )
            )
        ).one()
    assert after_job.state == "failed"
    assert after_job.error == failure
    assert after_job == before_job
    assert after_model.loaded is False
    assert after_model.context_length == 4096
    assert after_model == before_model


@pytest.mark.parametrize("changed_variant", [False, True])
async def test_terminal_load_progress_verifies_live_settings_after_alias_change(
    client: httpx.AsyncClient, users: dict[str, str], api_app, changed_variant: bool
) -> None:
    """Saved settings stay verifiable after a build rename and detect later drift."""
    from uuid import UUID

    headers = as_user(users["contributor"])
    fake = FakeServer(
        {
            ("GET", "/v1/status"): (200, UNSLOTH_STUDIO_STATUS_IDLE),
            ("GET", "/v1/models"): (200, UNSLOTH_STUDIO_MODELS),
            ("POST", "/v1/messages"): (400, {}),
        }
    )
    api_app.state.endpoint_transport = fake
    endpoint_id = await _create_studio_endpoint(client, headers)
    before = await _refresh(client, headers, endpoint_id)
    alias = before["models"][0]["gateway_alias"]
    variant = "Q4_K_M" if changed_variant else "UD-IQ1_M"
    live = {
        **UNSLOTH_STUDIO_STATUS_IDLE,
        "active_model": "unsloth/Qwen3.8-Flash-Next-GGUF",
        "model_identifier": "unsloth/Qwen3.8-Flash-Next-GGUF",
        "is_gguf": True,
        "gguf_variant": variant,
        "context_length": 128000,
        "parallel_slots": 1,
    }
    fake.routes.update(
        {
            ("GET", "/v1/status"): (200, live),
            ("GET", "/v1/models"): (
                200,
                {
                    "data": [
                        {
                            **UNSLOTH_STUDIO_MODELS["data"][0],
                            "quant": variant,
                            "loaded": True,
                        }
                    ]
                },
            ),
            ("GET", "/v1/load-progress"): (200, {"phase": None}),
            ("POST", "/v1/load"): (200, {"model": live["active_model"]}),
        }
    )
    loaded = await client.post(
        f"/settings/endpoints/{endpoint_id}/models/{alias}/load",
        headers=headers,
        json={"context_length": 128000, "lanes": 1, "gguf_variant": variant},
    )
    assert loaded.status_code == 202, loaded.text
    task = api_app.state.studio_loads[UUID(endpoint_id)]
    await task
    job = await _stored_job(api_app, endpoint_id)
    assert job.state == "loaded", job.error
    url = f"/settings/endpoints/{endpoint_id}/models/{alias}/load-progress"
    verified = await client.get(url, headers=headers)
    assert verified.status_code == 200, verified.text
    assert verified.json()["state"] == "loaded"
    live["context_length"] = 4096
    drifted = await client.get(url, headers=headers)
    assert drifted.status_code == 200, drifted.text
    assert drifted.json()["state"] == "failed"
    assert "requested 128000, actual 4096" in drifted.json()["error"]


@pytest.mark.parametrize(
    "changed", ["public_url", "upstream_key_secret_ref", "revoked_at", "unchanged"]
)
async def test_load_rechecks_routing_after_running_trials_drain(
    client: httpx.AsyncClient,
    users: dict[str, str],
    api_app,
    session,
    monkeypatch,
    changed: str,
) -> None:
    """An edit or remote revoke while draining prevents a stale-server load."""
    from unittest.mock import AsyncMock
    from uuid import UUID

    import sqlalchemy as sa

    from ge_api.db.tables import ModelEndpoint
    from ge_api.services import studio_control

    headers = as_user(users["contributor"])
    fake = FakeServer(
        {
            ("GET", "/v1/status"): (200, UNSLOTH_STUDIO_STATUS_IDLE),
            ("GET", "/v1/models"): (200, UNSLOTH_STUDIO_MODELS),
            ("POST", "/v1/messages"): (400, {}),
            ("POST", "/v1/load"): (200, {}),
        }
    )
    api_app.state.endpoint_transport = fake
    endpoint_id = await _create_studio_endpoint(client, headers)
    before = await _refresh(client, headers, endpoint_id)
    alias = before["models"][0]["gateway_alias"]
    fake.routes[("GET", "/v1/status")] = (
        200,
        {
            **UNSLOTH_STUDIO_STATUS_IDLE,
            "active_model": "unsloth/Qwen3.8-Flash-Next-GGUF",
            "model_identifier": "unsloth/Qwen3.8-Flash-Next-GGUF",
            "is_gguf": True,
            "gguf_variant": "UD-IQ1_M",
            "context_length": 128000,
            "parallel_slots": 1,
        },
    )
    draining, release = asyncio.Event(), asyncio.Event()

    async def held_drain(*args) -> None:
        """Let the owner change routing while trials retain the old load."""
        draining.set()
        await release.wait()

    monkeypatch.setattr(
        studio_control, "_endpoint_in_use", AsyncMock(return_value=True)
    )
    monkeypatch.setattr(studio_control, "_wait_for_endpoint", held_drain)
    accepted = await client.post(
        f"/settings/endpoints/{endpoint_id}/models/{alias}/load",
        headers=headers,
        json={"context_length": 128000, "lanes": 1},
    )
    assert accepted.status_code == 202
    task = api_app.state.studio_loads[UUID(endpoint_id)]
    await asyncio.wait_for(draining.wait(), timeout=2)
    if changed == "revoked_at":
        revoked = await client.delete(
            f"/settings/endpoints/{endpoint_id}", headers=headers
        )
        assert revoked.status_code == 200, revoked.text
        assert revoked.json()["status"] == "revoked"
    elif changed != "unchanged":
        value = {
            "public_url": "https://replacement.example.com",
            "upstream_key_secret_ref": "replaced-credential",
        }[changed]
        updates = {changed: value}
        await session.execute(
            sa.update(ModelEndpoint)
            .where(ModelEndpoint.endpoint_id == UUID(endpoint_id))
            .values(updates)
        )
        await session.commit()
    release.set()
    if changed == "revoked_at":
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        await task
    sent = any(call[0] == "POST" and call[2] == "/v1/load" for call in fake.calls)
    assert sent is (changed == "unchanged")
    if changed == "unchanged":
        job = await _stored_job(api_app, endpoint_id)
        assert job.state == "loaded", job.error
    elif changed == "revoked_at":
        assert await _stored_job(api_app, endpoint_id) is None
        async with api_app.state.sessionmaker() as reader:
            endpoint = await reader.get(ModelEndpoint, UUID(endpoint_id))
            assert endpoint.revoked_at is not None
            assert endpoint.studio_load_expires_at is None
        progress = await client.get(
            f"/settings/endpoints/{endpoint_id}/models/{alias}/load-progress",
            headers=headers,
        )
        assert progress.status_code == 409, progress.text
        assert progress.json()["detail"] == "a revoked endpoint cannot be controlled"
    else:
        job = await _stored_job(api_app, endpoint_id)
        assert job.state == "failed"
        assert "endpoint routing changed before load" in job.error


@pytest.mark.parametrize(
    "old_argument", ["--a\tb", "--a b"], ids=["control", "printable"]
)
async def test_a_failed_clear_stays_failed_while_studio_holds_old_arguments(
    client: httpx.AsyncClient, users: dict[str, str], api_app, old_argument: str
) -> None:
    """A report of old arguments is a mismatch even when its text cannot be parsed."""
    headers = as_user(users["contributor"])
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
    held = {
        **UNSLOTH_STUDIO_STATUS_IDLE,
        "active_model": "unsloth/Qwen3.8-Flash-Next-GGUF",
        "model_identifier": "unsloth/Qwen3.8-Flash-Next-GGUF",
        "is_gguf": True,
        "context_length": 65536,
        "parallel_slots": 4,
        "gguf_variant": "UD-IQ1_M",
        "requested_llama_extra_args": [old_argument],
    }
    fake = FakeServer(
        {
            ("GET", "/v1/load-progress"): (
                200,
                {"phase": None, "bytes_loaded": 0, "bytes_total": 0, "fraction": 0.0},
            ),
            ("GET", "/v1/status"): (200, held),
            ("GET", "/version"): (200, {"version": "0.1"}),
            ("GET", "/v1/models"): (200, UNSLOTH_STUDIO_MODELS),
            ("POST", "/v1/messages"): (400, {}),
            ("POST", "/v1/load"): (
                200,
                _load_response("v1_load_response_flashnext_64k.json"),
            ),
        }
    )
    api_app.state.endpoint_transport = fake

    async def load(arguments: list[str]) -> None:
        """Send one load and wait for its task to finish."""
        response = await client.post(
            f"/settings/endpoints/{endpoint_id}/models/{alias}/load",
            json={"context_length": 65536, "lanes": 4, "llama_extra_args": arguments},
            headers=headers,
        )
        assert response.status_code == 202, response.text
        await api_app.state.studio_loads[UUID(endpoint_id)]

    await load([old_argument])
    # The clearing load's post-load probe fails and Studio keeps its old arguments.
    fake.routes[("GET", "/v1/models")] = (500, {})
    await load([])
    progress = await client.get(
        f"/settings/endpoints/{endpoint_id}/models/{alias}/load-progress",
        headers=headers,
    )

    assert progress.status_code == 200, progress.text
    assert progress.json()["state"] == "failed"
