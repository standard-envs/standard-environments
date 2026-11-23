"""A lease-expiry owner wake must not tear down an already applied gateway write."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import httpx
import sqlalchemy as sa
import test_studio_control_api as studio_api

from ge_api.db.tables import EndpointModel, ModelEndpoint, StudioLoadJob
from ge_api.services import studio_control as control
from ge_api.services.worker_wakes import LIVE_CHANNEL, worker_wakes
from ge_api.testing import as_user
from ge_core.adapters.litellm_proxy import LiteLlmProxyClient
from ge_core.adapters.self_hosted_probe import PROBE_TIMEOUT_SECONDS
from ge_core.models.self_hosted import EndpointAccess, EndpointStatus, ServerKind

relay_services = studio_api.relay_services
session = studio_api.session


class _AppliedGateway:
    """Apply the registration before holding its HTTP response for the witness."""

    def __init__(self) -> None:
        """Keep remote state independent of the API's uncommitted catalog rows."""
        self.applied = {}
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.cancelled = asyncio.Event()

    async def request(self, request: httpx.Request) -> httpx.Response:
        """Expose cancellation after the gateway has already changed upstream state."""
        assert request.method == "POST" and request.url.path == "/model/update"
        body = json.loads(request.content)
        self.applied[body["model_info"]["id"]] = body
        self.started.set()
        try:
            await self.release.wait()
        except asyncio.CancelledError:
            self.cancelled.set()
            raise
        return httpx.Response(200, json={})


async def _listener_barrier(factory) -> None:
    """Wait until the real shared PG listener has delivered all earlier notices."""
    marker = f"gateway-review:{uuid4().hex}"
    with worker_wakes.subscription([marker]) as delivered:
        async with factory.begin() as sender:
            await sender.execute(sa.select(sa.func.pg_notify(LIVE_CHANNEL, marker)))
        await delivered.wait()


async def test_owner_wake_after_expiry_does_not_cancel_applied_gateway_registration(
    client, users, api_app, isolated_engine, monkeypatch
) -> None:
    """An unrelated committed owner notice cannot strand gateway/catalog state."""
    headers = as_user(users["contributor"])
    api_app.state.endpoint_transport = studio_api.FakeServer(
        {
            ("GET", "/v1/status"): (200, studio_api.UNSLOTH_STUDIO_STATUS_IDLE),
            ("GET", "/v1/models"): (200, studio_api.UNSLOTH_STUDIO_MODELS),
            ("GET", "/version"): (200, {"version": "0.1"}),
            ("POST", "/v1/messages"): (400, {}),
        }
    )
    endpoint_id = await studio_api._create_studio_endpoint(client, headers)
    (model,) = (await studio_api._refresh(client, headers, endpoint_id))["models"]
    alias, model_id = model["gateway_alias"], model["model_id"]
    factory = api_app.state.sessionmaker
    unrelated_id = uuid4()
    async with factory.begin() as seed:
        seed.add(
            ModelEndpoint(
                endpoint_id=unrelated_id,
                user_id=users["contributor"],
                label="Unrelated endpoint before owner wake",
                access=EndpointAccess.PUBLIC_URL,
                public_url="https://other-studio.example.com",
                status=EndpointStatus.CONNECTED,
                server_kind=ServerKind.UNSLOTH_STUDIO,
            )
        )

    class Clock:
        """Cross the existing lease instant without changing any production bound."""

        current = datetime.now(UTC)

        @classmethod
        def now(cls, _timezone):
            """Return the controlled wall clock used by actual ownership checks."""
            return cls.current

    monkeypatch.setattr(control, "datetime", Clock)
    studio = studio_api.BlockingLoadServer(
        {
            ("GET", "/v1/status"): (
                200,
                {
                    **studio_api.UNSLOTH_STUDIO_STATUS_IDLE,
                    "active_model": model_id,
                    "model_identifier": model_id,
                    "is_gguf": True,
                    "context_length": 65536,
                    "parallel_slots": 4,
                    "gguf_variant": "UD-IQ1_M",
                },
            ),
            ("GET", "/v1/models"): (200, studio_api.UNSLOTH_STUDIO_MODELS),
            ("GET", "/version"): (200, {"version": "0.1"}),
            ("POST", "/v1/messages"): (400, {}),
            ("POST", "/v1/load"): (
                200,
                studio_api._load_response("v1_load_response_flashnext_64k.json"),
            ),
        }
    )
    api_app.state.endpoint_transport = studio
    gateway = _AppliedGateway()
    watcher_read = asyncio.Event()
    watchers = set()
    owner_notice = None
    expired = False

    def observe_watcher_read(_conn, _cursor, statement, _params, _context, _many):
        """Observe real completed watcher SELECTs without replacing their result."""
        if (
            "studio_load_jobs.load_request_id" in statement
            and "studio_load_jobs.state" in statement
            and "model_endpoints.revoked_at" in statement
            and "JOIN model_endpoints" in statement
        ):
            watcher = asyncio.current_task()
            if watcher is not None:
                watchers.add(watcher)
            if expired and owner_notice is not None and owner_notice.is_set():
                watcher_read.set()

    sa.event.listen(
        isolated_engine.sync_engine, "after_cursor_execute", observe_watcher_read
    )
    task = acknowledgement = None
    try:
        async with (
            httpx.AsyncClient(transport=httpx.MockTransport(gateway.request)) as http,
            asyncio.timeout(PROBE_TIMEOUT_SECONDS),
        ):
            api_app.state.services = replace(
                api_app.state.services,
                litellm_proxy=LiteLlmProxyClient(
                    base_url="http://localhost:4000", master_key="sk-master", http=http
                ),
            )
            accepted = await client.post(
                f"/settings/endpoints/{endpoint_id}/models/{alias}/load",
                json={"context_length": 65536, "lanes": 4},
                headers=headers,
            )
            assert accepted.status_code == 202, accepted.text
            task = api_app.state.studio_loads[UUID(endpoint_id)]
            await studio.reached.wait()
            async with factory() as reader:
                request = await reader.get(StudioLoadJob, UUID(endpoint_id))
                endpoint = await reader.get(ModelEndpoint, UUID(endpoint_id))
                assert request is not None and endpoint is not None
                lease_until = endpoint.studio_load_expires_at
                assert lease_until == request.started_at + timedelta(
                    seconds=control._SETTINGS_LEASE_SECONDS
                )
                request_id = request.load_request_id
            studio.release.set()
            await gateway.started.wait()
            assert gateway.applied[alias]["litellm_params"]["model"] == (
                f"openai/{model_id}"
            )
            async with factory() as reader:
                pending = await reader.get(EndpointModel, (UUID(endpoint_id), model_id))
                assert pending is not None and pending.loaded is False
            await _listener_barrier(factory)
            Clock.current = lease_until + datetime.resolution
            expired = True
            owner_subject = f"endpoints:{users['contributor']}"
            with worker_wakes.subscription([owner_subject]) as owner_notice:
                async with factory() as unrelated:
                    await unrelated.execute(
                        sa.update(ModelEndpoint)
                        .where(ModelEndpoint.endpoint_id == unrelated_id)
                        .values(label="Unrelated endpoint committed owner wake")
                    )
                    assert not owner_notice.is_set()
                    await unrelated.commit()
                await owner_notice.wait()
                acknowledgement = asyncio.create_task(watcher_read.wait())
                if watchers:
                    await asyncio.wait(
                        {*watchers, acknowledgement},
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                gateway.release.set()
                result = await asyncio.gather(task, return_exceptions=True)
            assert not task.cancelled(), (
                "an unrelated committed owner notice cancelled an already-applied "
                f"gateway write after lease expiry: {result}"
            )
            assert not gateway.cancelled.is_set()
            async with factory() as reader:
                request = await reader.get(StudioLoadJob, UUID(endpoint_id))
                endpoint = await reader.get(ModelEndpoint, UUID(endpoint_id))
                current = await reader.get(EndpointModel, (UUID(endpoint_id), model_id))
                assert (
                    request is not None and endpoint is not None and current is not None
                )
                assert request.load_request_id == request_id
                assert request.state == "loaded" and request.error is None
                assert endpoint.studio_load_expires_at is None
                assert current.loaded is True
                assert current.context_length == 65536 and current.parallel_slots == 4
                assert alias in gateway.applied
    finally:
        studio.release.set()
        gateway.release.set()
        tasks = [item for item in (task, acknowledgement) if item is not None]
        for pending in tasks:
            if not pending.done():
                pending.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        sa.event.remove(
            isolated_engine.sync_engine, "after_cursor_execute", observe_watcher_read
        )
