"""Load/unload API for Unsloth Studio endpoints (studio-load, layer 1 of 3)."""

from __future__ import annotations

import asyncio
import dataclasses
import json
from collections.abc import AsyncIterator, Mapping
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import httpx
import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.session import SESSION_AUTOFLUSH
from ge_api.db.tables import EndpointModel, ModelEndpoint
from ge_api.deps import get_session
from ge_api.services.endpoints import EndpointRefused
from ge_api.testing import SuiteSession, as_user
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


class _FlushOnlyRequestSession(SuiteSession):
    """The suite session with its commit replaced by a flush, so a route's commit
    cannot release a savepoint that a background load holds on the shared connection."""

    async def commit(self) -> None:
        """Write the pending rows without ending the test transaction."""
        await self._session.flush()


def _no_commit_session(override):
    """Wrap the suite's request override so each request's session flushes on commit."""

    async def _override() -> AsyncIterator[Any]:
        """Yield the wrapped session with its commit replaced by a flush."""
        async for suite in override():
            yield _FlushOnlyRequestSession(suite)

    return _override


@pytest.fixture(autouse=True)
async def relay_services(api_app, tmp_path, session: AsyncSession):
    """A temp secret store, a mocked LiteLLM control plane, and a
    sessionmaker bound to the test transaction for background loads."""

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
    # Background loads open a "fresh" session; bind it to the same
    # connection as the test transaction so its writes are visible here
    # and roll back with everything else.
    api_app.state.sessionmaker = async_sessionmaker(
        bind=await session.connection(),
        expire_on_commit=False,
        autoflush=SESSION_AUTOFLUSH,
        join_transaction_mode="create_savepoint",
    )
    # Review (#1448): the unload 409 test passes with its route's commit deleted,
    # wrapper or not: the suite override never rolls back a failed request and
    # flushes before the next, so a flush-only commit hides nothing it could catch.
    api_app.dependency_overrides[get_session] = _no_commit_session(
        api_app.dependency_overrides[get_session]
    )
    yield
    api_app.state.endpoint_transport = None
    api_app.state.endpoint_resolver = None
    api_app.state.studio_loads = {}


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
    job = api_app.state.studio_loads[__import__("uuid").UUID(endpoint_id)]
    assert job.task is not None
    await job.task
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
    # `progress()` reports exactly `job.state` for a tracked job; read it
    # directly rather than a concurrent request sharing the held session's
    # single connection (`join_transaction_mode="create_savepoint"`).
    job = api_app.state.studio_loads[__import__("uuid").UUID(endpoint_id)]
    assert job.state == "loading"

    blocking.release.set()
    await job.task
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
    job = api_app.state.studio_loads[UUID(endpoint_id)]

    async def resolved() -> None:
        """Wait until the load task has found where Studio is."""
        while job.follow is None:
            await asyncio.sleep(0.01)

    await asyncio.wait_for(resolved(), timeout=2)
    return endpoint_id, alias, blocking, job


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
    endpoint_id, alias, blocking, job = await _start_blocked_load(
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
    await job.task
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
    _, _, blocking, job = await _start_blocked_load(
        client, headers, api_app, dict(IN_FLIGHT_PROGRESS)
    )
    await real_sleep(0.1)
    blocking.release.set()
    await job.task
    assert slept == []


async def test_a_failed_studio_read_leaves_a_loading_job_loading_without_numbers(
    client: httpx.AsyncClient,
    users: dict[str, str],
    api_app,
) -> None:
    """A read Studio does not answer is not an empty snapshot and not a 502: the job
    is still loading, and the page shows no numbers until a read succeeds."""
    headers = as_user(users["contributor"])
    endpoint_id, alias, blocking, job = await _start_blocked_load(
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
    await job.task


async def test_progress_reports_the_jobs_wait_text_with_no_studio_numbers(
    client: httpx.AsyncClient,
    users: dict[str, str],
    api_app,
) -> None:
    """A load waiting for running trials has not reached Studio, so there are no
    numbers, but the page still reads why nothing is moving."""
    from ge_api.services.studio_control import StudioLoadJob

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
    api_app.state.studio_loads[UUID(endpoint_id)] = StudioLoadJob(
        "req-wait", alias, datetime.now(UTC), phase=waiting
    )
    read = await client.get(
        f"/settings/endpoints/{endpoint_id}/models/{alias}/load-progress",
        headers=headers,
    )
    assert read.status_code == 200, read.text
    assert read.json()["state"] == "loading"
    assert read.json()["phase"] == waiting
    assert read.json()["fraction"] is None


async def test_a_progress_read_of_a_load_no_job_tracks_registers_nothing(
    client: httpx.AsyncClient,
    users: dict[str, str],
    api_app,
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
    read = await client.get(
        f"/settings/endpoints/{endpoint_id}/models/{alias}/load-progress",
        headers=headers,
    )
    assert read.status_code == 200, read.text
    assert read.json()["state"] == "loading"
    assert read.json()["fraction"] == 0.5
    assert UUID(endpoint_id) not in api_app.state.studio_loads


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

    job = api_app.state.studio_loads[__import__("uuid").UUID(endpoint_id)]
    await job.task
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
    await api_app.state.studio_loads[_uuid.UUID(endpoint_id)].task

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
    job = api_app.state.studio_loads[__import__("uuid").UUID(endpoint_id)]
    await job.task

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

    job = api_app.state.studio_loads[__import__("uuid").UUID(endpoint_id)]
    await job.task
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

    job = api_app.state.studio_loads[__import__("uuid").UUID(endpoint_id)]
    await job.task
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
    job = api_app.state.studio_loads[__import__("uuid").UUID(endpoint_id)]
    await job.task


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
    job = api_app.state.studio_loads[__import__("uuid").UUID(endpoint_id)]
    await job.task
    assert job.state == "failed"
    assert job.error

    second = await client.post(
        f"/settings/endpoints/{endpoint_id}/models/{alias}/load",
        json={"context_length": 65536, "lanes": 4},
        headers=headers,
    )
    assert second.status_code == 202, second.text
    # The failed load now clears flags through the shared test connection (440);
    # settle it before teardown reuses that connection.
    await api_app.state.studio_loads[__import__("uuid").UUID(endpoint_id)].task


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
    job = api_app.state.studio_loads[endpoint_uuid]
    await job.task
    assert job.state == "loaded"
    # A load still waiting for running trials (PR 766, Codex): unload must cancel
    # it, or it sends /v1/load once they drain and the model is resident again.
    waiting = asyncio.create_task(asyncio.sleep(3600))
    job.task = waiting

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
    job = api_app.state.studio_loads[endpoint_uuid]
    await job.task
    assert job.state == "loaded"
    # A load still waiting for running trials (PR 766, Codex): unload must cancel
    # it, or it sends /v1/load once they drain and the model is resident again.
    waiting = asyncio.create_task(asyncio.sleep(3600))
    job.task = waiting
    # Gitar (PR 766): the tracked load is another alias's, queued behind trials.
    job.gateway_alias = "sh-another-alias"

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
    assert api_app.state.studio_loads[endpoint_uuid] is job
    await asyncio.sleep(0)
    assert not waiting.cancelled()
    waiting.cancel()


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
    job = api_app.state.studio_loads[__import__("uuid").UUID(endpoint_id)]
    await job.task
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
    job = api_app.state.studio_loads[__import__("uuid").UUID(endpoint_id)]
    await job.task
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

    from ge_api.services.studio_control import StudioLoadJob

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
    api_app.state.studio_loads[endpoint_uuid] = StudioLoadJob(
        "req-x", "some-alias", datetime.now(UTC), state="loaded"
    )

    revoked = await client.delete(f"/settings/endpoints/{endpoint_id}", headers=headers)
    assert revoked.status_code == 200, revoked.text
    assert endpoint_uuid not in api_app.state.studio_loads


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
    job = api_app.state.studio_loads[endpoint_uuid]
    assert not job.task.done()

    revoked = await client.delete(f"/settings/endpoints/{endpoint_id}", headers=headers)
    assert revoked.status_code == 200, revoked.text

    _done, pending = await asyncio.wait([job.task], timeout=2)
    assert not pending, "job.task did not finish (was it cancelled?)"
    assert job.task.cancelled()
    assert endpoint_uuid not in api_app.state.studio_loads


async def test_unload_evicts_the_job_and_persists_partial_state_on_refusal(
    client: httpx.AsyncClient, users: dict[str, str], api_app
) -> None:
    from datetime import UTC, datetime

    from ge_api.services.studio_control import StudioLoadJob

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
    api_app.state.studio_loads[endpoint_uuid] = StudioLoadJob(
        "req-x", alias_a, datetime.now(UTC), state="loaded"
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

    listed = await client.get(f"/settings/endpoints/{endpoint_id}", headers=headers)
    aliases = {m["gateway_alias"] for m in listed.json()["models"]}
    assert alias_a in aliases
    assert alias_b not in aliases


async def test_progress_reports_a_terminal_job_when_studio_is_unreachable(
    client: httpx.AsyncClient, users: dict[str, str], api_app
) -> None:
    from datetime import UTC, datetime

    from ge_api.services.studio_control import StudioLoadJob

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

    endpoint_uuid = __import__("uuid").UUID(endpoint_id)
    api_app.state.studio_loads[endpoint_uuid] = StudioLoadJob(
        "req-x", alias, datetime.now(UTC), state="failed", error="boom from studio"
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
    job = api_app.state.studio_loads[endpoint_uuid]
    await job.task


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

    api_app.state.endpoint_resolver.mapping["models2.example.com"] = ("2.2.2.2",)
    patch = await client.patch(
        f"/settings/endpoints/{endpoint_id}",
        json={"public_url": "https://models2.example.com"},
        headers=headers,
    )
    assert patch.status_code == 200, patch.text

    blocking.release.set()
    endpoint_uuid = __import__("uuid").UUID(endpoint_id)
    job = api_app.state.studio_loads[endpoint_uuid]
    await job.task
    assert job.state == "failed"
    assert job.error == "endpoint routing changed during load"


async def test_a_stale_loaded_job_is_reconciled_with_live_status(
    client: httpx.AsyncClient, users: dict[str, str], api_app
) -> None:
    from datetime import UTC, datetime
    from uuid import UUID

    from ge_api.services.studio_control import StudioLoadJob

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
    api_app.state.studio_loads[UUID(endpoint_id)] = StudioLoadJob(
        "req-x", alias, datetime.now(UTC), state="loaded"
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

    job = api_app.state.studio_loads[_uuid.UUID(endpoint_id)]
    await started.wait()
    job.task.cancel()
    with pytest.raises(_asyncio.CancelledError):
        await job.task
    assert job.state == "loading"

    listed = await client.get(f"/settings/endpoints/{endpoint_id}", headers=headers)
    assert listed.status_code == 200, listed.text
    assert all(row["loaded"] is not True for row in listed.json()["models"])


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
    job = api_app.state.studio_loads[_uuid.UUID(endpoint_id)]
    await job.task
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
    original_clear = studio_control._clear_loaded_flags

    async def held_clear(sessionmaker: Any, endpoint: Any) -> None:
        await release.wait()
        await original_clear(sessionmaker, endpoint)

    monkeypatch.setattr(studio_control, "_clear_loaded_flags", held_clear)
    url = f"/settings/endpoints/{endpoint_id}/models/{second['gateway_alias']}/load"
    payload = {"context_length": 65536, "lanes": 4}
    first = await client.post(url, json=payload, headers=headers)
    assert first.status_code == 202, first.text
    job = api_app.state.studio_loads[_uuid.UUID(endpoint_id)]
    for _ in range(200):
        if job.state == "failed":
            break
        await asyncio.sleep(0.01)
    assert job.state == "failed"

    retry = await client.post(url, json=payload, headers=headers)

    assert retry.status_code == 409, retry.text
    release.set()
    await job.task
    accepted = await client.post(url, json=payload, headers=headers)
    assert accepted.status_code == 202, accepted.text
    await api_app.state.studio_loads[_uuid.UUID(endpoint_id)].task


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
    job = api_app.state.studio_loads[UUID(endpoint_id)]
    await job.task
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
    assert progress.json()["state"] == "loaded"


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
    job = api_app.state.studio_loads[UUID(endpoint_id)]
    await job.task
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
    from datetime import UTC, datetime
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
    await asyncio.wait_for(draining.wait(), timeout=2)
    if changed != "unchanged":
        value = {
            "public_url": "https://replacement.example.com",
            "upstream_key_secret_ref": "replaced-credential",
            "revoked_at": datetime.now(UTC),
        }[changed]
        updates = {changed: value}
        if changed == "revoked_at":
            updates["status"] = "revoked"
        await session.execute(
            sa.update(ModelEndpoint)
            .where(ModelEndpoint.endpoint_id == UUID(endpoint_id))
            .values(updates)
        )
        await session.commit()
    release.set()
    job = api_app.state.studio_loads[UUID(endpoint_id)]
    await job.task
    sent = any(call[0] == "POST" and call[2] == "/v1/load" for call in fake.calls)
    assert sent is (changed == "unchanged")
    if changed == "unchanged":
        assert job.state == "loaded", job.error
    else:
        assert job.state == "failed"
        assert "endpoint routing changed before load" in job.error


class _DrippingServer(FakeServer):
    """A Studio that starts answering `path` and never finishes, as one sending a byte
    inside each per-read timeout does; `asked` is set when the request arrives."""

    def __init__(self, routes, path: str) -> None:
        """Serve `routes`, holding requests for `path` open for good."""
        super().__init__(routes)
        self.path = path
        self.asked = asyncio.Event()

    async def request(self, method, url, **kwargs):
        """Hold `path` open; answer every other request as the base server does."""
        if url.endswith(self.path):
            self.asked.set()
            await asyncio.Event().wait()
        return await super().request(method, url, **kwargs)


_STUDIO_ROUTES = {
    ("GET", "/v1/status"): (200, UNSLOTH_STUDIO_STATUS_IDLE),
    ("GET", "/version"): (200, {"version": "0.1"}),
    ("GET", "/v1/models"): (200, UNSLOTH_STUDIO_MODELS),
    ("POST", "/v1/messages"): (400, {}),
}


async def test_a_dripping_studio_load_ends_within_the_studio_load_timeout(
    client: httpx.AsyncClient,
    users: dict[str, str],
    api_app,
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Security parity with PR 2499: a Studio that never finishes answering `/v1/load`
    cannot hold a load past STUDIO_LOAD_TIMEOUT_SECONDS; it fails, its lease clears."""
    from ge_api.services import studio_control

    headers = as_user(users["contributor"])
    api_app.state.endpoint_transport = FakeServer(_STUDIO_ROUTES)
    endpoint_id = await _create_studio_endpoint(client, headers)
    (model,) = (await _refresh(client, headers, endpoint_id))["models"]
    monkeypatch.setattr(studio_control, "STUDIO_LOAD_TIMEOUT_SECONDS", 0.5)
    api_app.state.endpoint_transport = _DrippingServer(_STUDIO_ROUTES, "/v1/load")
    load = await client.post(
        f"/settings/endpoints/{endpoint_id}/models/{model['gateway_alias']}/load",
        json={"context_length": 65536, "lanes": 4},
        headers=headers,
    )
    assert load.status_code == 202, load.text
    job = api_app.state.studio_loads[UUID(endpoint_id)]
    try:
        await asyncio.wait_for(asyncio.shield(job.task), timeout=5)
    finally:
        if not job.task.done():
            job.task.cancel()
            await asyncio.gather(job.task, return_exceptions=True)
    assert job.state == "failed", job
    lease = await session.scalar(
        sa.select(ModelEndpoint.studio_load_expires_at).where(
            ModelEndpoint.endpoint_id == UUID(endpoint_id)
        )
    )
    assert lease is None


async def test_a_hanging_dns_lookup_ends_a_studio_load_within_its_timeout(
    client: httpx.AsyncClient,
    users: dict[str, str],
    api_app,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The load's DNS lookup and key read share the load's total deadline."""
    from ge_api.services import studio_control

    headers = as_user(users["contributor"])
    api_app.state.endpoint_transport = FakeServer(_STUDIO_ROUTES)
    endpoint_id = await _create_studio_endpoint(client, headers)
    (model,) = (await _refresh(client, headers, endpoint_id))["models"]
    monkeypatch.setattr(studio_control, "STUDIO_LOAD_TIMEOUT_SECONDS", 0.5)

    class HangingResolver:
        """DNS that never answers."""

        async def resolve(self, host: str) -> tuple[str, ...]:
            """Wait for good."""
            await asyncio.Event().wait()
            raise AssertionError

    api_app.state.endpoint_resolver = HangingResolver()
    load = await client.post(
        f"/settings/endpoints/{endpoint_id}/models/{model['gateway_alias']}/load",
        json={"context_length": 65536, "lanes": 4},
        headers=headers,
    )
    assert load.status_code == 202, load.text
    job = api_app.state.studio_loads[UUID(endpoint_id)]
    try:
        await asyncio.wait_for(asyncio.shield(job.task), timeout=5)
    finally:
        if not job.task.done():
            job.task.cancel()
            await asyncio.gather(job.task, return_exceptions=True)
    assert job.state == "failed", job


async def test_a_dripping_studio_unload_ends_within_the_studio_load_timeout(
    client: httpx.AsyncClient,
    users: dict[str, str],
    api_app,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A Studio that never finishes answering `/v1/unload` gets 502 at its deadline."""
    from ge_api.services import studio_control

    headers = as_user(users["contributor"])
    api_app.state.endpoint_transport = FakeServer(_STUDIO_ROUTES)
    endpoint_id = await _create_studio_endpoint(client, headers)
    (model,) = (await _refresh(client, headers, endpoint_id))["models"]
    monkeypatch.setattr(studio_control, "STUDIO_LOAD_TIMEOUT_SECONDS", 0.5)
    api_app.state.endpoint_transport = _DrippingServer(_STUDIO_ROUTES, "/v1/unload")
    unload = await asyncio.wait_for(
        client.post(
            f"/settings/endpoints/{endpoint_id}/models/{model['gateway_alias']}/unload",
            headers=headers,
        ),
        timeout=5,
    )
    assert unload.status_code == 502, unload.text


class _SlowServer(FakeServer):
    """A Studio that answers `delays`' paths, but only after each one's delay."""

    def __init__(self, routes, delays: dict[str, float]) -> None:
        """Serve `routes`, holding each path in `delays` that many seconds first."""
        super().__init__(routes)
        self.delays = delays

    async def request(self, method, url, **kwargs):
        """Wait the path's delay, then answer as the base server does."""
        for path, delay in self.delays.items():
            if url.endswith(path):
                await asyncio.sleep(delay)
        return await super().request(method, url, **kwargs)


async def test_a_slow_load_still_has_the_lease_left_for_its_post_load_steps(
    client: httpx.AsyncClient,
    users: dict[str, str],
    api_app,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A load that takes most of its own deadline still refreshes and checks its
    settings: those steps get the rest of the lease, not what the load left."""
    from ge_api.services import studio_control

    headers = as_user(users["contributor"])
    api_app.state.endpoint_transport = FakeServer(_STUDIO_ROUTES)
    endpoint_id = await _create_studio_endpoint(client, headers)
    (model,) = (await _refresh(client, headers, endpoint_id))["models"]
    monkeypatch.setattr(studio_control, "STUDIO_LOAD_TIMEOUT_SECONDS", 0.5)
    monkeypatch.setattr(studio_control, "_SETTINGS_LEASE_SECONDS", 3.0)
    status_after_load = {
        **UNSLOTH_STUDIO_STATUS_IDLE,
        "active_model": "unsloth/Qwen3.8-Flash-Next-GGUF",
        "model_identifier": "unsloth/Qwen3.8-Flash-Next-GGUF",
        "is_gguf": True,
        "context_length": 65536,
        "parallel_slots": 4,
        "gguf_variant": "UD-IQ1_M",
    }
    routes = {
        **_STUDIO_ROUTES,
        ("GET", "/v1/status"): (200, status_after_load),
        ("POST", "/v1/load"): (
            200,
            _load_response("v1_load_response_flashnext_64k.json"),
        ),
    }
    # The load takes 0.4 of its 0.5 s and the refresh 0.3 more: past the load's
    # deadline, well inside the lease.
    api_app.state.endpoint_transport = _SlowServer(
        routes, {"/v1/load": 0.4, "/v1/models": 0.3}
    )
    load = await client.post(
        f"/settings/endpoints/{endpoint_id}/models/{model['gateway_alias']}/load",
        json={"context_length": 65536, "lanes": 4},
        headers=headers,
    )
    assert load.status_code == 202, load.text
    job = api_app.state.studio_loads[UUID(endpoint_id)]
    await asyncio.wait_for(asyncio.shield(job.task), timeout=10)
    assert job.state == "loaded", job.error


async def test_a_dripping_refresh_after_unload_ends_within_the_studio_load_timeout(
    client: httpx.AsyncClient,
    users: dict[str, str],
    api_app,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A Studio that accepts the unload and then never finishes `/v1/models` cannot
    hold the unload request, or its endpoint's lock, past the same deadline."""
    from ge_api.services import studio_control

    headers = as_user(users["contributor"])
    api_app.state.endpoint_transport = FakeServer(_STUDIO_ROUTES)
    endpoint_id = await _create_studio_endpoint(client, headers)
    (model,) = (await _refresh(client, headers, endpoint_id))["models"]
    monkeypatch.setattr(studio_control, "STUDIO_LOAD_TIMEOUT_SECONDS", 0.5)
    accepted = {"status": "unloaded", "model": "unsloth/Qwen3.8-Flash-Next-GGUF"}
    server = _DrippingServer(
        {**_STUDIO_ROUTES, ("POST", "/v1/unload"): (200, accepted)}, "/v1/models"
    )
    api_app.state.endpoint_transport = server
    unload = await asyncio.wait_for(
        client.post(
            f"/settings/endpoints/{endpoint_id}/models/{model['gateway_alias']}/unload",
            headers=headers,
        ),
        timeout=5,
    )
    assert any(call[2] == "/v1/unload" for call in server.calls)
    assert unload.status_code == 502, unload.text
    # Studio did unload: the answer says so rather than reporting a failed unload.
    assert "unloaded the model" in unload.text, unload.text


async def test_a_dripping_post_load_status_ends_within_the_studio_load_timeout(
    client: httpx.AsyncClient,
    users: dict[str, str],
    api_app,
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A Studio that accepts the load and then never finishes `/v1/status` cannot hold
    the load task past its lease; the load fails and its lease clears."""
    from ge_api.services import studio_control

    headers = as_user(users["contributor"])
    api_app.state.endpoint_transport = FakeServer(_STUDIO_ROUTES)
    endpoint_id = await _create_studio_endpoint(client, headers)
    (model,) = (await _refresh(client, headers, endpoint_id))["models"]
    monkeypatch.setattr(studio_control, "STUDIO_LOAD_TIMEOUT_SECONDS", 0.5)
    monkeypatch.setattr(studio_control, "_SETTINGS_LEASE_SECONDS", 1.0)
    server = _DrippingServer(
        {
            **_STUDIO_ROUTES,
            ("POST", "/v1/load"): (
                200,
                _load_response("v1_load_response_flashnext_64k.json"),
            ),
        },
        "/v1/status",
    )
    api_app.state.endpoint_transport = server
    load = await client.post(
        f"/settings/endpoints/{endpoint_id}/models/{model['gateway_alias']}/load",
        json={"context_length": 65536, "lanes": 4},
        headers=headers,
    )
    assert load.status_code == 202, load.text
    job = api_app.state.studio_loads[UUID(endpoint_id)]
    try:
        await asyncio.wait_for(asyncio.shield(job.task), timeout=5)
    finally:
        if not job.task.done():
            job.task.cancel()
            await asyncio.gather(job.task, return_exceptions=True)
    assert server.asked.is_set()
    assert any(call[2] == "/v1/load" for call in server.calls)
    assert job.state == "failed", job
    lease = await session.scalar(
        sa.select(ModelEndpoint.studio_load_expires_at).where(
            ModelEndpoint.endpoint_id == UUID(endpoint_id)
        )
    )
    assert lease is None


async def test_a_dripping_studio_progress_read_ends_within_the_studio_load_timeout(
    client: httpx.AsyncClient,
    users: dict[str, str],
    api_app,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A Studio that never finishes `/v1/load-progress` gets the page 502 at the
    deadline rather than holding its request open."""
    from ge_api.services import studio_control

    headers = as_user(users["contributor"])
    api_app.state.endpoint_transport = FakeServer(_STUDIO_ROUTES)
    endpoint_id = await _create_studio_endpoint(client, headers)
    (model,) = (await _refresh(client, headers, endpoint_id))["models"]
    monkeypatch.setattr(studio_control, "STUDIO_LOAD_TIMEOUT_SECONDS", 0.5)
    monkeypatch.setattr(studio_control, "PROBE_TIMEOUT_SECONDS", 0.25)
    api_app.state.endpoint_transport = _DrippingServer(
        _STUDIO_ROUTES, "/v1/load-progress"
    )
    progress = await asyncio.wait_for(
        client.get(
            f"/settings/endpoints/{endpoint_id}/models/"
            f"{model['gateway_alias']}/load-progress",
            headers=headers,
        ),
        timeout=5,
    )
    assert progress.status_code == 502, progress.text
    # The error names the snapshot's own 0.25 s, not the load's deadline.
    assert "within 0.25 seconds" in progress.text, progress.text


async def test_a_dripping_status_after_a_good_post_load_refresh_ends_the_load(
    client: httpx.AsyncClient,
    users: dict[str, str],
    api_app,
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The settings check after a passing post-load refresh ends inside the lease."""
    # Failing means a Studio dripping `/v1/status` holds the load past its lease.
    from ge_api.services import studio_control

    headers = as_user(users["contributor"])
    api_app.state.endpoint_transport = FakeServer(_STUDIO_ROUTES)
    endpoint_id = await _create_studio_endpoint(client, headers)
    (model,) = (await _refresh(client, headers, endpoint_id))["models"]
    monkeypatch.setattr(studio_control, "STUDIO_LOAD_TIMEOUT_SECONDS", 0.5)
    monkeypatch.setattr(studio_control, "_SETTINGS_LEASE_SECONDS", 1.0)
    server = _DrippingServer(
        {
            **_STUDIO_ROUTES,
            ("POST", "/v1/load"): (
                200,
                _load_response("v1_load_response_flashnext_64k.json"),
            ),
        },
        "/never-asked",
    )
    real_refresh = studio_control.refresh_endpoint
    probes = []

    async def refresh_then_drip(*args, **kwargs):
        """Run the real refresh, then make Studio drip `/v1/status` from here on."""
        refreshed, probe = await real_refresh(*args, **kwargs)
        probes.append(probe)
        server.path = "/v1/status"
        return refreshed, probe

    monkeypatch.setattr(studio_control, "refresh_endpoint", refresh_then_drip)
    api_app.state.endpoint_transport = server
    load = await client.post(
        f"/settings/endpoints/{endpoint_id}/models/{model['gateway_alias']}/load",
        json={"context_length": 65536, "lanes": 4},
        headers=headers,
    )
    assert load.status_code == 202, load.text
    job = api_app.state.studio_loads[UUID(endpoint_id)]
    try:
        await asyncio.wait_for(asyncio.shield(job.task), timeout=5)
    finally:
        if not job.task.done():
            job.task.cancel()
            await asyncio.gather(job.task, return_exceptions=True)
    assert [probe.ok for probe in probes] == [True]
    assert server.asked.is_set()
    assert job.state == "failed", job
    assert "did not finish answering" in (job.error or "")
    lease = await session.scalar(
        sa.select(ModelEndpoint.studio_load_expires_at).where(
            ModelEndpoint.endpoint_id == UUID(endpoint_id)
        )
    )
    assert lease is None
