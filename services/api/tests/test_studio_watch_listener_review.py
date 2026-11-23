"""Losing the change listener or one watcher read must not cancel an applied load."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from types import SimpleNamespace
from uuid import UUID, uuid4

import httpx
import pytest
import sqlalchemy as sa
import test_studio_control_api as studio_api
from test_studio_load_jobs import AfterTheLease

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
    """Apply the registration upstream, then hold its HTTP response for the witness."""

    def __init__(self) -> None:
        """Expose handshakes for the applied write, its release and its cancellation."""
        self.applied: dict[str, dict] = {}
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.cancelled = asyncio.Event()

    async def request(self, request: httpx.Request) -> httpx.Response:
        """Record the upstream change, then wait for release or surface cancellation."""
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
    marker = f"watch-review:{uuid4().hex}"
    with worker_wakes.subscription([marker]) as delivered:
        async with factory.begin() as sender:
            await sender.execute(sa.select(sa.func.pg_notify(LIVE_CHANNEL, marker)))
        await delivered.wait()


async def _owner_wake(factory, owner: str, unrelated_id: UUID) -> None:
    """Commit an unrelated change of the owner's and wait for its notice to arrive."""
    with worker_wakes.subscription([f"endpoints:{owner}"]) as delivered:
        async with factory.begin() as writer:
            await writer.execute(
                sa.update(ModelEndpoint)
                .where(ModelEndpoint.endpoint_id == unrelated_id)
                .values(label=f"Unrelated change {uuid4().hex}")
            )
        await delivered.wait()


@asynccontextmanager
async def _held_load(
    client, users, api_app, isolated_engine, *, in_gateway: bool = True
) -> AsyncIterator[SimpleNamespace]:
    """Run a real load held in its gateway write, or in the Studio load call."""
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
                label="Unrelated endpoint",
                access=EndpointAccess.PUBLIC_URL,
                public_url="https://other-studio.example.com",
                status=EndpointStatus.CONNECTED,
                server_kind=ServerKind.UNSLOTH_STUDIO,
            )
        )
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
    task = None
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
            if in_gateway:
                studio.release.set()
                await gateway.started.wait()
            yield SimpleNamespace(
                task=task,
                gateway=gateway,
                factory=factory,
                engine=isolated_engine,
                endpoint_id=UUID(endpoint_id),
                alias=alias,
                model_id=model_id,
                owner=users["contributor"],
                unrelated_id=unrelated_id,
            )
    finally:
        worker_wakes.resync()
        studio.release.set()
        gateway.release.set()
        if task is not None:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)


async def _assert_loaded_and_committed(held) -> None:
    """The task survived and its stored outcome, lease and loaded flag are committed."""
    result = await asyncio.gather(held.task, return_exceptions=True)
    assert not held.task.cancelled(), f"the applied load was cancelled: {result}"
    assert not held.gateway.cancelled.is_set()
    async with held.factory() as reader:
        request = await reader.get(StudioLoadJob, held.endpoint_id)
        endpoint = await reader.get(ModelEndpoint, held.endpoint_id)
        current = await reader.get(EndpointModel, (held.endpoint_id, held.model_id))
        assert request is not None and endpoint is not None and current is not None
        assert request.state == "loaded" and request.error is None
        assert endpoint.studio_load_expires_at is None
        assert current.loaded is True


async def test_listener_loss_and_resync_does_not_cancel_an_applied_load(
    client, users, api_app, isolated_engine
) -> None:
    """A listener outage is not a committed fact, so it must not cancel the load."""
    async with _held_load(client, users, api_app, isolated_engine) as held:
        worker_wakes.disconnect()
        # A real round trip lets the watcher react to the outage before it ends.
        await _listener_barrier(held.factory)
        worker_wakes.resync()
        await _listener_barrier(held.factory)
        held.gateway.release.set()
        await _assert_loaded_and_committed(held)


async def test_one_failed_watcher_read_does_not_cancel_an_applied_load(
    client, users, api_app, isolated_engine
) -> None:
    """A failed watcher SELECT is not a committed fact about the load either."""
    async with _held_load(client, users, api_app, isolated_engine) as held:
        armed = True
        failed = asyncio.Event()

        def fail_first_watcher_read(_conn, _cursor, statement, *_rest) -> None:
            """Fail the watcher's next real SELECT once, like a dropped connection."""
            nonlocal armed
            task = asyncio.current_task()
            coro = task.get_coro() if task is not None else None
            if (
                armed
                and getattr(coro, "__name__", "") == "_watch_load"
                and "studio_load_jobs" in statement
            ):
                armed = False
                failed.set()
                raise ConnectionError("watcher read failed once")

        sa.event.listen(
            isolated_engine.sync_engine,
            "before_cursor_execute",
            fail_first_watcher_read,
        )
        try:
            await _owner_wake(held.factory, held.owner, held.unrelated_id)
            await failed.wait()
            await _listener_barrier(held.factory)
            await _owner_wake(held.factory, held.owner, held.unrelated_id)
            await _listener_barrier(held.factory)
        finally:
            sa.event.remove(
                isolated_engine.sync_engine,
                "before_cursor_execute",
                fail_first_watcher_read,
            )
        held.gateway.release.set()
        await _assert_loaded_and_committed(held)


async def test_committed_retirement_after_resync_still_cancels_the_load(
    client, users, api_app, isolated_engine
) -> None:
    """After a listener reconnect, a committed row deletion still stops the load."""
    # A gateway hold keeps row locks a retirement must wait for; hold the load call.
    async with _held_load(
        client, users, api_app, isolated_engine, in_gateway=False
    ) as held:
        worker_wakes.disconnect()
        worker_wakes.resync()
        await _listener_barrier(held.factory)
        assert not held.task.done()
        # A separate job map: only the watcher's committed-row read may cancel it.
        async with held.factory() as evictor:
            await control.evict_job(
                evictor, {}, held.endpoint_id, gateway_alias=held.alias
            )
            await evictor.flush()
            await _listener_barrier(held.factory)
            assert not held.task.done()
            await evictor.commit()
        # asyncio.wait never cancels the task, so only the watcher can end it.
        await asyncio.wait({held.task}, timeout=PROBE_TIMEOUT_SECONDS / 2)
        assert held.task.cancelled(), "the committed retirement was never seen"
        async with held.factory() as reader:
            assert await reader.get(StudioLoadJob, held.endpoint_id) is None


@pytest.mark.parametrize("lease_lapsed", [False, True], ids=["leased", "lapsed"])
async def test_a_failed_read_after_a_committed_retirement_still_cancels_the_load(
    client, users, api_app, isolated_engine, monkeypatch, lease_lapsed
) -> None:
    """The retirement's wake meets a failing read; the load must still be cancelled."""
    async with _held_load(
        client, users, api_app, isolated_engine, in_gateway=False
    ) as held:
        await _listener_barrier(held.factory)
        if lease_lapsed:
            monkeypatch.setattr(control, "datetime", AfterTheLease)
        armed = False
        failed = asyncio.Event()

        def fail_first_watcher_read(_conn, _cursor, statement, *_rest) -> None:
            """Fail the watcher's first read after the commit, like a dropped link."""
            nonlocal armed
            task = asyncio.current_task()
            coro = task.get_coro() if task is not None else None
            if (
                armed
                and getattr(coro, "__name__", "") == "_watch_load"
                and "studio_load_jobs" in statement
            ):
                armed = False
                failed.set()
                raise ConnectionError("watcher read failed once")

        sa.event.listen(
            isolated_engine.sync_engine,
            "before_cursor_execute",
            fail_first_watcher_read,
        )
        try:
            async with held.factory() as evictor:
                await control.evict_job(
                    evictor, {}, held.endpoint_id, gateway_alias=held.alias
                )
                await evictor.flush()
                armed = True
                await evictor.commit()
            await failed.wait()
            # asyncio.wait never cancels the task, so a miss shows as not cancelled.
            await asyncio.wait({held.task}, timeout=PROBE_TIMEOUT_SECONDS / 2)
            assert held.task.cancelled(), "the committed retirement was never seen"
        finally:
            sa.event.remove(
                isolated_engine.sync_engine,
                "before_cursor_execute",
                fail_first_watcher_read,
            )
        async with held.factory() as reader:
            assert await reader.get(StudioLoadJob, held.endpoint_id) is None
