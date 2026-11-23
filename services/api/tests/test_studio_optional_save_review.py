"""A rejected optional-only save must not be confirmed by the old resident model."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Mapping
from dataclasses import replace
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID

import httpx
import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_studio_control_api import (
    UNSLOTH_STUDIO_MODELS,
    UNSLOTH_STUDIO_STATUS_IDLE,
    FakeResolver,
    _create_studio_endpoint,
    _fake_ca,
    _refresh,
)

from ge_api.db.session import SESSION_AUTOFLUSH
from ge_api.deps import get_session
from ge_api.services.worker_wakes import worker_wakes
from ge_api.testing import as_user
from ge_core.adapters.litellm_proxy import LiteLlmProxyClient
from ge_core.adapters.local_secrets import LocalFileSecretStore
from ge_core.adapters.self_hosted_probe import HttpResponse
from ge_core.config import RelaySettings


class _HeldStudioServer:
    """Serve fixed Studio routes and expose the dispatched load's reply barrier."""

    def __init__(self, routes: Mapping[tuple[str, str], tuple[int, Any]]) -> None:
        """Keep the handshake independent of other test modules' server versions."""
        self.routes = dict(routes)
        self.calls: list[tuple[str, str, str, Any]] = []
        self.reached = asyncio.Event()
        self.release = asyncio.Event()

    async def request(self, method: str, url: str, **kwargs) -> HttpResponse:
        """Record actual upstream requests and hold only the load's rejection."""
        target = urlsplit(url)
        self.calls.append((method, target.netloc, target.path, kwargs.get("json_body")))
        if method == "POST" and target.path == "/v1/load":
            self.reached.set()
            await self.release.wait()
        status, body = self.routes.get((method, target.path), (404, {}))
        return HttpResponse(status, json.dumps(body).encode())


@pytest.fixture
async def session(isolated_engine) -> AsyncIterator[AsyncSession]:
    """Commit real requests in the physical database owned by this scenario."""
    async with async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=SESSION_AUTOFLUSH
    )() as inspection:
        yield inspection


@pytest.fixture(autouse=True)
async def committed_studio_services(api_app, session, users, tmp_path):
    """Use independent committed request/task sessions on both main and durable B."""

    def gateway_reply(request: httpx.Request) -> httpx.Response:
        """Accept the endpoint's real gateway registration requests."""
        del request
        return httpx.Response(200, json={})

    async with httpx.AsyncClient(transport=httpx.MockTransport(gateway_reply)) as http:
        services = api_app.state.services
        api_app.state.services = replace(
            services,
            settings=services.settings.model_copy(
                update={
                    "relay": RelaySettings(
                        public_host="relay.example.com",
                        port_range="23000-23001",
                        plugin_token="plugin-secret-optional-save",
                        tls_ca_file=_fake_ca(tmp_path),
                    )
                }
            ),
            secrets=LocalFileSecretStore(tmp_path / "secrets"),
            litellm_proxy=LiteLlmProxyClient(
                base_url="http://localhost:4000", master_key="sk-master", http=http
            ),
        )
        await session.commit()
        factory = async_sessionmaker(
            session.bind, expire_on_commit=False, autoflush=SESSION_AUTOFLUSH
        )

        async def committed_request() -> AsyncIterator[AsyncSession]:
            """Keep the production commit/rollback boundary for every HTTP request."""
            async with factory() as request:
                try:
                    yield request
                    await request.commit()
                except BaseException:
                    await request.rollback()
                    raise

        api_app.dependency_overrides[get_session] = committed_request
        api_app.state.sessionmaker = factory
        api_app.state.endpoint_resolver = FakeResolver(
            {"models.example.com": ("1.1.1.1",)}
        )
        api_app.state.studio_loads = {}
        worker_wakes.resync()
        try:
            yield
        finally:
            handles = list(api_app.state.studio_loads.values())
            tasks = [
                handle if isinstance(handle, asyncio.Task) else handle.task
                for handle in handles
            ]
            for task in tasks:
                if task is not None and not task.done():
                    task.cancel()
            await asyncio.gather(
                *(task for task in tasks if task is not None), return_exceptions=True
            )
            worker_wakes.disconnect()


async def _persisted_rows(api_app, endpoint_id):
    """Snapshot the durable outcome and observed model facts in a fresh session."""
    async with api_app.state.sessionmaker() as reader:
        outcome = (
            await reader.execute(
                sa.text(
                    "SELECT * FROM studio_load_jobs WHERE endpoint_id = :endpoint_id"
                ),
                {"endpoint_id": UUID(endpoint_id)},
            )
        ).one()
        models = (
            await reader.execute(
                sa.text(
                    "SELECT * FROM endpoint_models WHERE endpoint_id = :endpoint_id "
                    "ORDER BY model_id"
                ),
                {"endpoint_id": UUID(endpoint_id)},
            )
        ).all()
        return outcome, models


async def test_rejected_optional_only_save_is_not_confirmed_by_old_resident_model(
    client, users, api_app
) -> None:
    """The actual rejected save stays failed even when required loaded facts match."""
    headers = as_user(users["contributor"])
    model_id = UNSLOTH_STUDIO_MODELS["data"][0]["id"]
    resident = {
        **UNSLOTH_STUDIO_STATUS_IDLE,
        "active_model": model_id,
        "model_identifier": model_id,
        "is_gguf": True,
        "gguf_variant": "UD-IQ1_M",
        "context_length": 4096,
        "parallel_slots": 1,
        "cache_type_kv": "q4_0",
    }
    rejection = "KV cache q8_0 rejected; resident cache remains q4_0"
    server = _HeldStudioServer(
        {
            ("GET", "/v1/status"): (200, resident),
            ("GET", "/v1/models"): (200, UNSLOTH_STUDIO_MODELS),
            ("GET", "/version"): (200, {"version": "0.1"}),
            ("POST", "/v1/messages"): (400, {}),
            ("POST", "/v1/load"): (409, {"error": {"message": rejection}}),
            ("GET", "/v1/load-progress"): (200, {"phase": None}),
        }
    )
    api_app.state.endpoint_transport = server
    endpoint_id = await _create_studio_endpoint(client, headers)
    before = await _refresh(client, headers, endpoint_id)
    (old_model,) = before["models"]
    assert old_model["loaded"] is True
    assert old_model["load_options"]["settings"]["cache_type_kv"] == "q4_0"
    alias = old_model["gateway_alias"]
    base = f"/settings/endpoints/{endpoint_id}/models/{alias}"
    payload = {
        "context_length": 4096,
        "lanes": 1,
        "gguf_variant": "UD-IQ1_M",
        "cache_type_kv": "q8_0",
    }
    accepted = await client.post(f"{base}/load", json=payload, headers=headers)
    assert accepted.status_code == 202, accepted.text
    handle = api_app.state.studio_loads[UUID(endpoint_id)]
    # Main keeps a mutable job; B keeps only its task and persists the outcome.
    task = handle if isinstance(handle, asyncio.Task) else handle.task
    assert task is not None
    try:
        await asyncio.wait_for(server.reached.wait(), timeout=5)
    finally:
        server.release.set()
    await asyncio.wait_for(task, timeout=5)
    (dispatch,) = [call[3] for call in server.calls if call[2] == "/v1/load"]
    assert dispatch["model_path"] == model_id
    assert dispatch["max_seq_length"] == resident["context_length"]
    assert dispatch["n_parallel"] == resident["parallel_slots"]
    assert dispatch["gguf_variant"] == resident["gguf_variant"]
    assert dispatch["cache_type_kv"] == "q8_0"
    assert resident["cache_type_kv"] == "q4_0"
    if isinstance(handle, asyncio.Task):
        async with api_app.state.sessionmaker() as reader:
            outcome = (
                await reader.execute(
                    sa.text(
                        "SELECT load_request_id, state, error FROM studio_load_jobs "
                        "WHERE endpoint_id = :endpoint_id"
                    ),
                    {"endpoint_id": UUID(endpoint_id)},
                )
            ).one()
        assert outcome.load_request_id == dispatch["load_request_id"]
        state, error = outcome.state, outcome.error
    else:
        state, error = handle.state, handle.error
    assert state == "failed"
    assert rejection in error
    listed = await client.get(f"/settings/endpoints/{endpoint_id}", headers=headers)
    assert listed.status_code == 200, listed.text
    (model,) = listed.json()["models"]
    assert model["loaded"] is False
    assert model["load_options"]["requested"]["cache_type_kv"] == "q8_0"
    assert model["load_options"]["settings"]["cache_type_kv"] == "q4_0"
    before_rows = (
        await _persisted_rows(api_app, endpoint_id)
        if isinstance(handle, asyncio.Task)
        else None
    )
    progress = await client.get(f"{base}/load-progress", headers=headers)
    assert progress.status_code == 200, progress.text
    assert progress.json()["state"] == "failed", (
        "Studio rejected the optional-only save and retained q4_0, "
        f"but the page reported {progress.json()}"
    )
    assert rejection in progress.json()["error"]
    if before_rows is not None:
        assert await _persisted_rows(api_app, endpoint_id) == before_rows


@pytest.fixture
async def rejected_optional_save(client, users, api_app):
    """Reject a real four-option save before Studio later reports matching intent."""
    headers = as_user(users["contributor"])
    model_id = UNSLOTH_STUDIO_MODELS["data"][0]["id"]
    resident = {
        **UNSLOTH_STUDIO_STATUS_IDLE,
        "active_model": model_id,
        "model_identifier": model_id,
        "is_gguf": True,
        "gguf_variant": "UD-IQ1_M",
        "context_length": 4096,
        "parallel_slots": 1,
        "cache_type_kv": "q4_0",
    }
    rejection = "Studio rejected the optional settings"
    server = _HeldStudioServer(
        {
            ("GET", "/v1/status"): (200, resident),
            ("GET", "/v1/models"): (200, UNSLOTH_STUDIO_MODELS),
            ("GET", "/version"): (200, {"version": "0.1"}),
            ("POST", "/v1/messages"): (400, {}),
            ("POST", "/v1/load"): (409, {"error": {"message": rejection}}),
            ("GET", "/v1/load-progress"): (200, {"phase": None}),
        }
    )
    api_app.state.endpoint_transport = server
    endpoint_id = await _create_studio_endpoint(client, headers)
    (model,) = (await _refresh(client, headers, endpoint_id))["models"]
    assert model["loaded"] is True
    base = f"/settings/endpoints/{endpoint_id}/models/{model['gateway_alias']}"
    accepted = await client.post(
        f"{base}/load",
        json={
            "context_length": 4096,
            "lanes": 1,
            "gguf_variant": "UD-IQ1_M",
            "cache_type_kv": "q8_0",
            "speculative_type": "auto",
            "gpu_memory_mode": "auto",
            "llama_extra_args": ["--top-k", "1"],
        },
        headers=headers,
    )
    assert accepted.status_code == 202, accepted.text
    task = api_app.state.studio_loads[UUID(endpoint_id)]
    assert isinstance(task, asyncio.Task)
    try:
        await asyncio.wait_for(server.reached.wait(), timeout=5)
    finally:
        server.release.set()
    await asyncio.wait_for(task, timeout=5)
    (dispatch,) = [call[3] for call in server.calls if call[2] == "/v1/load"]
    assert dispatch["cache_type_kv"] == "q8_0"
    assert dispatch["speculative_type"] == "auto"
    assert dispatch["gpu_memory_mode"] == "auto"
    assert dispatch["llama_extra_args"] == ["--top-k", "1"]
    before_rows = await _persisted_rows(api_app, endpoint_id)
    outcome, models = before_rows
    assert outcome.load_request_id == dispatch["load_request_id"]
    assert outcome.state == "failed"
    assert rejection in outcome.error
    assert len(models) == 1 and models[0].loaded is False
    resident.update(
        cache_type_kv="q8_0",
        speculative_type="auto",
        gpu_memory_mode="auto",
        requested_llama_extra_args=["--top-k", "1"],
    )
    return SimpleNamespace(
        endpoint_id=endpoint_id,
        url=f"{base}/load-progress",
        headers=headers,
        resident=resident,
        rejection=rejection,
        before_rows=before_rows,
    )


@pytest.mark.parametrize(
    "missing_report",
    [
        "cache_type_kv",
        "speculative_type",
        "gpu_memory_mode",
        "requested_llama_extra_args",
    ],
)
async def test_failed_save_stays_failed_when_a_requested_option_is_unreported(
    client, api_app, rejected_optional_save, missing_report
) -> None:
    """Matching required facts and other options cannot confirm an unreported one."""
    saved = rejected_optional_save
    saved.resident.pop(missing_report)
    progress = await client.get(saved.url, headers=saved.headers)
    assert progress.status_code == 200, progress.text
    assert progress.json()["state"] == "failed"
    assert saved.rejection in progress.json()["error"]
    assert await _persisted_rows(api_app, saved.endpoint_id) == saved.before_rows


async def test_live_matching_options_recover_display_without_rewriting_failed_save(
    client, api_app, rejected_optional_save
) -> None:
    """Parsed list arguments match saved tuples; recovery changes only the display."""
    saved = rejected_optional_save
    progress = await client.get(saved.url, headers=saved.headers)
    assert progress.status_code == 200, progress.text
    assert progress.json()["state"] == "loaded"
    assert progress.json()["error"] is None
    assert await _persisted_rows(api_app, saved.endpoint_id) == saved.before_rows

    saved.resident["requested_llama_extra_args"] = ["--top-k", "40"]
    drifted = await client.get(saved.url, headers=saved.headers)
    assert drifted.status_code == 200, drifted.text
    assert drifted.json()["state"] == "failed"
    assert saved.rejection in drifted.json()["error"]
    assert await _persisted_rows(api_app, saved.endpoint_id) == saved.before_rows
