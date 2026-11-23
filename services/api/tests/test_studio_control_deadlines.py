"""Studio load, unload and progress calls end by their deadlines, however slowly."""

from __future__ import annotations

import asyncio
import dataclasses
from uuid import UUID

import httpx
import pytest
import sqlalchemy as sa
import test_studio_control_api as studio_api
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import ModelEndpoint
from ge_api.testing import as_user
from ge_core.adapters.litellm_proxy import LiteLlmProxyClient

FakeServer = studio_api.FakeServer
UNSLOTH_STUDIO_MODELS = studio_api.UNSLOTH_STUDIO_MODELS
UNSLOTH_STUDIO_STATUS_IDLE = studio_api.UNSLOTH_STUDIO_STATUS_IDLE
_create_studio_endpoint = studio_api._create_studio_endpoint
_refresh = studio_api._refresh
_load_response = studio_api._load_response
relay_services = studio_api.relay_services
session = studio_api.session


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


def _loaded_routes() -> dict:
    """Studio's routes for a load of the Flash Next model at 64k context and 4 lanes."""
    status_after_load = {
        **UNSLOTH_STUDIO_STATUS_IDLE,
        "active_model": "unsloth/Qwen3.8-Flash-Next-GGUF",
        "model_identifier": "unsloth/Qwen3.8-Flash-Next-GGUF",
        "is_gguf": True,
        "context_length": 65536,
        "parallel_slots": 4,
        "gguf_variant": "UD-IQ1_M",
    }
    return {
        **_STUDIO_ROUTES,
        ("GET", "/v1/status"): (200, status_after_load),
        ("POST", "/v1/load"): (
            200,
            _load_response("v1_load_response_flashnext_64k.json"),
        ),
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
    task = api_app.state.studio_loads[UUID(endpoint_id)]
    try:
        await asyncio.wait_for(asyncio.shield(task), timeout=5)
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    job = await studio_api._stored_job(api_app, endpoint_id)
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
    task = api_app.state.studio_loads[UUID(endpoint_id)]
    try:
        await asyncio.wait_for(asyncio.shield(task), timeout=5)
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    job = await studio_api._stored_job(api_app, endpoint_id)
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
    routes = _loaded_routes()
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
    task = api_app.state.studio_loads[UUID(endpoint_id)]
    await asyncio.wait_for(asyncio.shield(task), timeout=10)
    job = await studio_api._stored_job(api_app, endpoint_id)
    assert job.state == "loaded", job.error


async def test_a_slow_gateway_write_after_unload_is_not_cut_by_the_studio_deadline(
    client: httpx.AsyncClient,
    users: dict[str, str],
    api_app,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The deadline bounds Studio's answers, not the gateway writes after them: a cut
    write would leave a deployment the rolled-back catalog cannot remove."""
    from ge_api.services import studio_control

    finished: list[str] = []

    async def respond(request: httpx.Request) -> httpx.Response:
        """Answer every gateway write after a second, past the Studio deadline."""
        await asyncio.sleep(1.0)
        finished.append(request.url.path)
        if request.url.path == "/key/generate":
            return httpx.Response(200, json={"key": "sk-virtual", "token_id": "tok-1"})
        return httpx.Response(200, json={})

    headers = as_user(users["contributor"])
    api_app.state.endpoint_transport = FakeServer(_STUDIO_ROUTES)
    endpoint_id = await _create_studio_endpoint(client, headers)
    (model,) = (await _refresh(client, headers, endpoint_id))["models"]
    http = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    proxy = LiteLlmProxyClient(
        base_url="http://localhost:4000", master_key="sk-master", http=http
    )
    api_app.state.services = dataclasses.replace(
        api_app.state.services, litellm_proxy=proxy
    )
    monkeypatch.setattr(studio_control, "STUDIO_LOAD_TIMEOUT_SECONDS", 0.5)
    accepted = {"status": "unloaded", "model": "unsloth/Qwen3.8-Flash-Next-GGUF"}
    api_app.state.endpoint_transport = FakeServer(
        {**_STUDIO_ROUTES, ("POST", "/v1/unload"): (200, accepted)}
    )
    unload = await asyncio.wait_for(
        client.post(
            f"/settings/endpoints/{endpoint_id}/models/{model['gateway_alias']}/unload",
            headers=headers,
        ),
        timeout=10,
    )
    assert unload.status_code == 200, unload.text
    assert finished, "the gateway write ran to its end"


async def test_a_tracked_load_s_dripping_progress_read_answers_without_numbers(
    client: httpx.AsyncClient,
    users: dict[str, str],
    api_app,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """While a load this process tracks is going, a progress read Studio never finishes
    ends at the snapshot bound and the page hears "loading" with no numbers."""
    from ge_api.services import studio_control

    headers = as_user(users["contributor"])
    api_app.state.endpoint_transport = FakeServer(_STUDIO_ROUTES)
    endpoint_id = await _create_studio_endpoint(client, headers)
    (model,) = (await _refresh(client, headers, endpoint_id))["models"]
    monkeypatch.setattr(studio_control, "PROBE_TIMEOUT_SECONDS", 0.25, raising=False)

    class _HoldsLoadAndProgress(_DrippingServer):
        """A Studio holding `/v1/load` and `/v1/load-progress` open for good."""

        async def request(self, method, url, **kwargs):
            """Hold both paths; answer the rest as the base server does."""
            if url.endswith("/v1/load-progress"):
                await asyncio.Event().wait()
            return await super().request(method, url, **kwargs)

    server = _HoldsLoadAndProgress(_STUDIO_ROUTES, "/v1/load")
    api_app.state.endpoint_transport = server
    load = await client.post(
        f"/settings/endpoints/{endpoint_id}/models/{model['gateway_alias']}/load",
        json={"context_length": 65536, "lanes": 4},
        headers=headers,
    )
    assert load.status_code == 202, load.text
    task = api_app.state.studio_loads[UUID(endpoint_id)]
    try:
        await asyncio.wait_for(server.asked.wait(), timeout=5)
        progress = await asyncio.wait_for(
            client.get(
                f"/settings/endpoints/{endpoint_id}/models/{model['gateway_alias']}/load-progress",
                headers=headers,
            ),
            timeout=5,
        )
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert progress.status_code == 200, progress.text
    assert progress.json()["state"] == "loading"
    assert progress.json().get("fraction") is None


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
    task = api_app.state.studio_loads[UUID(endpoint_id)]
    try:
        await asyncio.wait_for(asyncio.shield(task), timeout=5)
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    assert server.asked.is_set()
    assert any(call[2] == "/v1/load" for call in server.calls)
    job = await studio_api._stored_job(api_app, endpoint_id)
    assert job.state == "failed", job
    lease = await session.scalar(
        sa.select(ModelEndpoint.studio_load_expires_at).where(
            ModelEndpoint.endpoint_id == UUID(endpoint_id)
        )
    )
    assert lease is None


@pytest.mark.parametrize("held", ["/v1/load-progress", "/v1/status"])
async def test_a_dripping_studio_progress_read_ends_within_the_studio_load_timeout(
    client: httpx.AsyncClient,
    users: dict[str, str],
    api_app,
    monkeypatch: pytest.MonkeyPatch,
    held: str,
) -> None:
    """A Studio that never finishes `/v1/load-progress`, or the `/v1/status` read after
    it answers, gets the page 502 at the snapshot bound rather than a held request."""
    from ge_api.services import studio_control

    headers = as_user(users["contributor"])
    api_app.state.endpoint_transport = FakeServer(_STUDIO_ROUTES)
    endpoint_id = await _create_studio_endpoint(client, headers)
    (model,) = (await _refresh(client, headers, endpoint_id))["models"]
    monkeypatch.setattr(studio_control, "STUDIO_LOAD_TIMEOUT_SECONDS", 0.5)
    monkeypatch.setattr(studio_control, "PROBE_TIMEOUT_SECONDS", 0.25)
    answered = {"phase": "ready", "bytes_loaded": 1, "bytes_total": 1, "fraction": 1.0}
    api_app.state.endpoint_transport = _DrippingServer(
        {**_STUDIO_ROUTES, ("GET", "/v1/load-progress"): (200, answered)}, held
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
    real_probe = studio_control.probe_now
    probes = []

    async def probe_then_drip(*args, **kwargs):
        """Run the real probe, then make the settings status read drip."""
        result = await real_probe(*args, **kwargs)
        probes.append(result[2])
        server.path = "/v1/status"
        return result

    monkeypatch.setattr(studio_control, "probe_now", probe_then_drip)
    api_app.state.endpoint_transport = server
    load = await client.post(
        f"/settings/endpoints/{endpoint_id}/models/{model['gateway_alias']}/load",
        json={"context_length": 65536, "lanes": 4},
        headers=headers,
    )
    assert load.status_code == 202, load.text
    task = api_app.state.studio_loads[UUID(endpoint_id)]
    try:
        await asyncio.wait_for(asyncio.shield(task), timeout=5)
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    assert [probe.ok for probe in probes] == [True]
    assert server.asked.is_set()
    job = await studio_api._stored_job(api_app, endpoint_id)
    assert job.state == "failed", job
    assert "did not finish answering" in (job.error or "")
    lease = await session.scalar(
        sa.select(ModelEndpoint.studio_load_expires_at).where(
            ModelEndpoint.endpoint_id == UUID(endpoint_id)
        )
    )
    assert lease is None


async def test_a_trial_drain_longer_than_the_studio_timeout_still_loads(
    client: httpx.AsyncClient,
    users: dict[str, str],
    api_app,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The wait for running trials comes before the load's Studio deadline starts, so
    a drain outlasting that deadline still ends in a healthy load."""
    from unittest.mock import AsyncMock

    from ge_api.services import studio_control

    headers = as_user(users["contributor"])
    api_app.state.endpoint_transport = FakeServer(_STUDIO_ROUTES)
    endpoint_id = await _create_studio_endpoint(client, headers)
    (model,) = (await _refresh(client, headers, endpoint_id))["models"]
    monkeypatch.setattr(studio_control, "STUDIO_LOAD_TIMEOUT_SECONDS", 0.5)

    async def slow_drain(*args) -> None:
        """Trials take twice the Studio timeout to finish."""
        await asyncio.sleep(1.0)

    monkeypatch.setattr(
        studio_control, "_endpoint_in_use", AsyncMock(return_value=True)
    )
    monkeypatch.setattr(studio_control, "_wait_for_endpoint", slow_drain)
    api_app.state.endpoint_transport = FakeServer(_loaded_routes())
    accepted = await client.post(
        f"/settings/endpoints/{endpoint_id}/models/{model['gateway_alias']}/load",
        json={"context_length": 65536, "lanes": 4},
        headers=headers,
    )
    assert accepted.status_code == 202, accepted.text
    task = api_app.state.studio_loads[UUID(endpoint_id)]
    await asyncio.wait_for(task, timeout=10)
    job = await studio_api._stored_job(api_app, endpoint_id)
    assert job.state == "loaded", job.error


def _owner_refresh_during(client, headers, endpoint_id, server, monkeypatch):
    """Patch `probe_now` so that after its probe, Studio lists a second model and the
    owner's Refresh models commits it, then the older probe is handed back."""
    from ge_api.services import studio_control

    real_probe_now = studio_control.probe_now

    async def probe_then_owner_refresh(*args, **kwargs):
        """Probe Studio, then let a newer refresh commit before returning."""
        probed = await real_probe_now(*args, **kwargs)
        server.routes[("GET", "/v1/models")] = (
            200,
            studio_api.UNSLOTH_STUDIO_TWO_MODELS,
        )
        assert len((await _refresh(client, headers, endpoint_id))["models"]) == 2
        return probed

    monkeypatch.setattr(studio_control, "probe_now", probe_then_owner_refresh)


async def _listed(session: AsyncSession, endpoint_id: str) -> set[str]:
    """The model ids the endpoint's catalog still lists."""
    from ge_api.db.tables import EndpointModel

    rows = await session.scalars(
        sa.select(EndpointModel.model_id).where(
            EndpointModel.endpoint_id == UUID(endpoint_id),
            EndpointModel.disappeared_at.is_(None),
        )
    )
    return set(rows)


async def test_a_load_keeps_a_newer_catalog_the_owner_refreshed_meanwhile(
    client: httpx.AsyncClient,
    users: dict[str, str],
    api_app,
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A load's post-load probe, older than an owner's refresh that committed while
    it waited for the endpoint lock, does not drop the models that refresh found."""
    headers = as_user(users["contributor"])
    api_app.state.endpoint_transport = FakeServer(_STUDIO_ROUTES)
    endpoint_id = await _create_studio_endpoint(client, headers)
    (model,) = (await _refresh(client, headers, endpoint_id))["models"]
    server = FakeServer(_loaded_routes())
    api_app.state.endpoint_transport = server
    _owner_refresh_during(client, headers, endpoint_id, server, monkeypatch)
    accepted = await client.post(
        f"/settings/endpoints/{endpoint_id}/models/{model['gateway_alias']}/load",
        json={"context_length": 65536, "lanes": 4},
        headers=headers,
    )
    assert accepted.status_code == 202, accepted.text
    task = api_app.state.studio_loads[UUID(endpoint_id)]
    await asyncio.wait_for(task, timeout=10)
    job = await studio_api._stored_job(api_app, endpoint_id)
    assert job.state == "loaded", job.error
    assert "unsloth/Qwen3.5-4B-GGUF" in await _listed(session, endpoint_id)


async def test_a_load_does_not_reconnect_an_endpoint_a_newer_refresh_found_down(
    client: httpx.AsyncClient,
    users: dict[str, str],
    api_app,
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A post-load probe older than an owner's refresh that found Studio down and
    committed first leaves that newer failure standing instead of reconnecting."""
    from ge_api.services import studio_control
    from ge_core.models.self_hosted import EndpointStatus

    headers = as_user(users["contributor"])
    api_app.state.endpoint_transport = FakeServer(_STUDIO_ROUTES)
    endpoint_id = await _create_studio_endpoint(client, headers)
    (model,) = (await _refresh(client, headers, endpoint_id))["models"]
    server = FakeServer(_loaded_routes())
    api_app.state.endpoint_transport = server
    real_probe_now = studio_control.probe_now

    async def probe_then_owner_refresh_fails(*args, **kwargs):
        """Probe Studio, then let a newer refresh find it down and commit first."""
        probed = await real_probe_now(*args, **kwargs)
        listing = server.routes[("GET", "/v1/models")]
        server.routes[("GET", "/v1/models")] = (503, {})
        await client.post(f"/settings/endpoints/{endpoint_id}/refresh", headers=headers)
        server.routes[("GET", "/v1/models")] = listing
        return probed

    monkeypatch.setattr(studio_control, "probe_now", probe_then_owner_refresh_fails)
    accepted = await client.post(
        f"/settings/endpoints/{endpoint_id}/models/{model['gateway_alias']}/load",
        json={"context_length": 65536, "lanes": 4},
        headers=headers,
    )
    assert accepted.status_code == 202, accepted.text
    task = api_app.state.studio_loads[UUID(endpoint_id)]
    await asyncio.wait_for(task, timeout=10)
    endpoint = await session.get(ModelEndpoint, UUID(endpoint_id))
    await session.refresh(endpoint)
    assert endpoint.status is EndpointStatus.DISCONNECTED
    assert endpoint.last_probe_at is None
    job = await studio_api._stored_job(api_app, endpoint_id)
    assert job.state == "failed", job.error


async def test_a_slow_gateway_write_after_a_load_is_not_cut_by_the_lease_deadline(
    client: httpx.AsyncClient,
    users: dict[str, str],
    api_app,
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The post-load deadline bounds Studio's answers, not the gateway writes after the
    probe: past it, the refresh still commits the catalog the gateway registered."""
    from ge_api.services import studio_control

    finished: list[str] = []

    async def respond(request: httpx.Request) -> httpx.Response:
        """Answer every gateway write after a second, past the post-load deadline."""
        await asyncio.sleep(1.0)
        finished.append(request.url.path)
        if request.url.path == "/key/generate":
            return httpx.Response(200, json={"key": "sk-virtual", "token_id": "tok-1"})
        return httpx.Response(200, json={})

    headers = as_user(users["contributor"])
    api_app.state.endpoint_transport = FakeServer(_STUDIO_ROUTES)
    endpoint_id = await _create_studio_endpoint(client, headers)
    (model,) = (await _refresh(client, headers, endpoint_id))["models"]
    endpoint = await session.get(ModelEndpoint, UUID(endpoint_id))
    probed_before = endpoint.probed_at
    http = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    proxy = LiteLlmProxyClient(
        base_url="http://localhost:4000", master_key="sk-master", http=http
    )
    api_app.state.services = dataclasses.replace(
        api_app.state.services, litellm_proxy=proxy
    )
    monkeypatch.setattr(studio_control, "_SETTINGS_LEASE_SECONDS", 0.5)
    api_app.state.endpoint_transport = FakeServer(_loaded_routes())
    accepted = await client.post(
        f"/settings/endpoints/{endpoint_id}/models/{model['gateway_alias']}/load",
        json={"context_length": 65536, "lanes": 4},
        headers=headers,
    )
    assert accepted.status_code == 202, accepted.text
    task = api_app.state.studio_loads[UUID(endpoint_id)]
    await asyncio.wait_for(task, timeout=10)
    assert finished, "the gateway write ran to its end"
    await session.refresh(endpoint)
    assert endpoint.probed_at is not None and endpoint.probed_at > probed_before


async def test_an_unload_keeps_a_catalog_a_reconnect_voided_meanwhile(
    client: httpx.AsyncClient,
    users: dict[str, str],
    api_app,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A relay reconnect skips the advisory lock, so it can void the catalog mid-probe;
    the unload still answers that Studio unloaded, and the voided date stands."""
    from test_relay_plugin_api import _proxy_op, _registered

    from ge_api.services import studio_control

    headers = as_user(users["contributor"])
    user, token, port = await _registered(client, users["contributor"])
    plugin = "/relay/plugin/plugin-secret-studio"
    name = f"{user}.models"
    bind = _proxy_op(
        "NewProxy", user, token, proxy_name=name, proxy_type="tcp", remote_port=port
    )
    closed = _proxy_op("CloseProxy", user, token, proxy_name=name)
    assert (await client.post(plugin, json=bind)).json()["reject"] is False
    api_app.state.endpoint_transport = FakeServer(_STUDIO_ROUTES)
    (row,) = (await client.get("/settings/endpoints", headers=headers)).json()
    (model,) = (await _refresh(client, headers, row["endpoint_id"]))["models"]
    accepted = {"status": "unloaded", "model": "unsloth/Qwen3.8-Flash-Next-GGUF"}
    api_app.state.endpoint_transport = FakeServer(
        {**_STUDIO_ROUTES, ("POST", "/v1/unload"): (200, accepted)}
    )
    real_probe_now = studio_control.probe_now

    async def probe_then_reconnect(*args, **kwargs):
        """Probe Studio, then the connector drops and binds again through frps."""
        probed = await real_probe_now(*args, **kwargs)
        assert (await client.post(plugin, json=closed)).json()["reject"] is False
        assert (await client.post(plugin, json=bind)).json()["reject"] is False
        return probed

    monkeypatch.setattr(studio_control, "probe_now", probe_then_reconnect)
    unloaded = await client.post(
        f"/settings/endpoints/{row['endpoint_id']}/models/"
        f"{model['gateway_alias']}/unload",
        headers=headers,
    )
    assert unloaded.status_code == 200, unloaded.text
    assert unloaded.json()["last_probe_at"] is None
    assert unloaded.json()["probe_reason"] is None
