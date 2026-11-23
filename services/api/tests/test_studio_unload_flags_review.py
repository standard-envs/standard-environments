"""An unload that retires a sent reload leaves no alias marked loaded, probe or not."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker

from ge_api.db.tables import EndpointModel, ModelEndpoint
from ge_api.deps import get_session
from ge_api.services.task_share_invalidation import TaskShareAuthorizationListener
from ge_api.services.worker_wakes import LIVE_CHANNEL, worker_wakes
from ge_api.testing import as_user
from ge_core.adapters.self_hosted_probe import HttpResponse
from ge_core.models.self_hosted import EndpointAccess, EndpointStatus, ServerKind


@pytest.fixture
async def session(isolated_engine):
    """Give setup and every HTTP request independently committed transactions."""
    async with async_sessionmaker(isolated_engine, expire_on_commit=False)() as session:
        yield session


class _Resolver:
    """Resolve the fixture server to a production-valid public address."""

    async def resolve(self, host):
        """Avoid external DNS while the real target validation still runs."""
        return ("1.1.1.1",)


class _Server:
    """Hold the sent `/v1/load` and fail the catalog probe that follows the unload."""

    def __init__(self):
        """Provide the held load's barriers."""
        self.load_started = asyncio.Event()
        self.release_load = asyncio.Event()

    async def request(self, method, url, **kwargs):
        """Serve the adapter protocol; only `/v1/models` fails."""
        path = "/" + url.split("://", 1)[1].partition("/")[2]
        if method == "POST" and path == "/v1/load":
            self.load_started.set()
            await self.release_load.wait()
            return HttpResponse(500, b'{"error":{"message":"load rejected"}}')
        if method == "GET" and path == "/v1/models":
            return HttpResponse(500, b"{}")
        if method == "POST" and path == "/v1/unload":
            body = {"status": "unloaded", "model": kwargs["json_body"]["model_path"]}
        elif method == "GET" and path == "/v1/status":
            body = {"active_model": None, "model_identifier": None, "loaded": []}
        elif method == "GET" and path == "/version":
            body = {"version": "0.1"}
        else:
            return HttpResponse(404, b"{}")
        return HttpResponse(200, json.dumps(body).encode())


async def test_unload_of_a_sent_reload_with_a_failed_probe_clears_loaded_flags(
    api_app, client, session, users
) -> None:
    """The cancelled reload finds no row, so the unload's retirement clears them."""
    owner = users["contributor"]
    endpoint = ModelEndpoint(
        user_id=owner,
        label="Studio unload flags",
        access=EndpointAccess.PUBLIC_URL,
        public_url="https://studio.example.com",
        status=EndpointStatus.CONNECTED,
        server_kind=ServerKind.UNSLOTH_STUDIO,
    )
    session.add(endpoint)
    await session.flush()
    aliases = {}
    for name, loaded in (("old", True), ("reload", False)):
        aliases[name] = f"sh-{uuid4().hex[:8]}-{name}"
        session.add(
            EndpointModel(
                endpoint_id=endpoint.endpoint_id,
                model_id=f"unsloth/{name}",
                display_name=name,
                gateway_alias=aliases[name],
                loaded=loaded,
                quantization="Q4_K_M",
                context_length=4096,
                parallel_slots=1,
                seen_at=datetime.now(UTC),
            )
        )
    await session.commit()
    endpoint_id = endpoint.endpoint_id
    factory = async_sessionmaker(session.bind, expire_on_commit=False, autoflush=False)
    api_app.state.sessionmaker = factory
    api_app.dependency_overrides.pop(get_session, None)
    api_app.state.studio_loads = {}
    server = _Server()
    api_app.state.endpoint_transport = server
    api_app.state.endpoint_resolver = _Resolver()
    listener = TaskShareAuthorizationListener(
        session.bind.url.render_as_string(hide_password=False),
        channels={LIVE_CHANNEL: worker_wakes.receive},
        on_reconnect=(worker_wakes.resync,),
        on_disconnect=(worker_wakes.disconnect,),
    )
    await listener.start()
    worker_wakes.resync()
    headers = as_user(owner)
    root = f"/settings/endpoints/{endpoint_id}/models"
    task = None
    try:
        loaded = await client.post(
            f"{root}/{aliases['reload']}/load",
            json={"context_length": 4096, "lanes": 1},
            headers=headers,
        )
        assert loaded.status_code == 202, loaded.text
        task = api_app.state.studio_loads[endpoint_id]
        await asyncio.wait_for(server.load_started.wait(), 5)
        unloaded = await asyncio.wait_for(
            client.post(f"{root}/{aliases['reload']}/unload", headers=headers), 10
        )
        assert unloaded.status_code == 200, unloaded.text
        await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 5)
        assert task.cancelled()
        async with factory() as reader:
            rows = await reader.execute(
                sa.select(EndpointModel.display_name, EndpointModel.loaded).where(
                    EndpointModel.endpoint_id == endpoint_id
                )
            )
        assert dict(rows.all()) == {"old": False, "reload": False}
    finally:
        server.release_load.set()
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await listener.close()
        worker_wakes.disconnect()
