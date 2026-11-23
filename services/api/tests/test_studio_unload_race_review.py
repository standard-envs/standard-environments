"""An accepted unload retires only its matching pending reload before probing."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker

from ge_api.db import tables
from ge_api.db.tables import (
    EndpointModel,
    JobGatewayRoute,
    JobSubmission,
    ModelEndpoint,
)
from ge_api.deps import get_session
from ge_api.services import studio_control as control
from ge_api.services.task_share_invalidation import TaskShareAuthorizationListener
from ge_api.services.worker_wakes import LIVE_CHANNEL, worker_wakes
from ge_api.testing import as_user
from ge_core.adapters.self_hosted_probe import HttpResponse
from ge_core.models.self_hosted import EndpointAccess, EndpointStatus, ServerKind
from ge_core.ports.runner import RunStatus


@pytest.fixture
async def session(isolated_engine):
    """Give setup and every HTTP request independently committed transactions."""
    async with async_sessionmaker(isolated_engine, expire_on_commit=False)() as session:
        yield session


class _Resolver:
    """Resolve the fixture server to a production-valid public address."""

    async def resolve(self, host):
        """Avoid external DNS while retaining the actual target validation."""
        assert host == "studio.example.com"
        return ("1.1.1.1",)


class _UnloadServer:
    """Hold the catalog probe after unload acceptance and any later load dispatch."""

    def __init__(self, models):
        """Provide barriers for accepted unload, held probe and forbidden reload."""
        self.models = models
        self.accepted = asyncio.Event()
        self.probe_started = asyncio.Event()
        self.release_probe = asyncio.Event()
        self.load_started = asyncio.Event()
        self.release_load = asyncio.Event()
        self.loads = []

    async def request(self, method, url, **kwargs):
        """Serve the real adapter protocol while controlling only network completion."""
        path = "/" + url.split("://", 1)[1].partition("/")[2]
        if method == "POST" and path == "/v1/unload":
            self.accepted.set()
            body = {"status": "unloaded", "model": kwargs["json_body"]["model_path"]}
        elif method == "POST" and path == "/v1/load":
            self.loads.append(dict(kwargs["json_body"]))
            self.load_started.set()
            await self.release_load.wait()
            return HttpResponse(500, b'{"error":{"message":"load rejected"}}')
        elif method == "GET" and path == "/v1/models":
            self.probe_started.set()
            await self.release_probe.wait()
            body = {"data": self.models}
        elif method == "GET" and path == "/v1/status":
            body = {
                "active_model": None,
                "model_identifier": None,
                "loaded": [],
                "is_gguf": False,
                "llama_cpp_installed_tag": "b10909",
            }
        elif method == "GET" and path == "/version":
            body = {"version": "0.1"}
        elif method == "POST" and path == "/v1/messages":
            return HttpResponse(400, b"{}")
        else:
            return HttpResponse(404, b"{}")
        return HttpResponse(200, json.dumps(body).encode())


def _task(value):
    """Accept B's task-only map or main's legacy job.task without changing behavior."""
    return value if isinstance(value, asyncio.Task) else value.task


@pytest.fixture
async def unload_case(api_app, session, users, monkeypatch):
    """Seed a running trial and use production HTTP sessions and PostgreSQL wakes."""
    owner = users["contributor"]
    endpoint = ModelEndpoint(
        user_id=owner,
        label="Studio unload race",
        access=EndpointAccess.PUBLIC_URL,
        public_url="https://studio.example.com",
        status=EndpointStatus.CONNECTED,
        server_kind=ServerKind.UNSLOTH_STUDIO,
    )
    session.add(endpoint)
    await session.flush()
    models, aliases = [], []
    for name in ("reload", "other"):
        alias = f"sh-{uuid4().hex[:8]}-{name}"
        model_id = f"unsloth/{name}"
        aliases.append(alias)
        session.add(
            EndpointModel(
                endpoint_id=endpoint.endpoint_id,
                model_id=model_id,
                display_name=name,
                gateway_alias=alias,
                loaded=False,
                quantization="Q4_K_M",
                context_length=4096,
                parallel_slots=1,
                seen_at=datetime.now(UTC),
            )
        )
        models.append(
            {
                "id": model_id,
                "object": "model",
                "owned_by": "unsloth-studio",
                "loaded": False,
                "quant": "Q4_K_M",
                "display_name": name,
            }
        )
    running = JobSubmission(
        job_id=uuid4(),
        submitted_by=owner,
        kind="harbor_run",
        status=RunStatus.RUNNING,
        harbor_job_config={},
        gateway_route=JobGatewayRoute(
            gateway_id="https://gateway.example",
            key_alias=f"ge-job-{uuid4()}",
            model=aliases[0],
            secret_ref="secret://gateway/unload-review",
        ),
    )
    session.add(running)
    await session.commit()
    factory = async_sessionmaker(session.bind, expire_on_commit=False, autoflush=False)
    api_app.state.sessionmaker = factory
    api_app.dependency_overrides.pop(get_session, None)
    api_app.state.studio_loads = {}
    server = _UnloadServer(models)
    api_app.state.endpoint_transport = server
    api_app.state.endpoint_resolver = _Resolver()
    busy_seen = asyncio.Event()
    real_in_use = control._endpoint_in_use

    async def observed_in_use(db_session, endpoint_id):
        """Mark a real background wait read without substituting its predicate."""
        busy = await real_in_use(db_session, endpoint_id)
        tracked = api_app.state.studio_loads.get(endpoint_id)
        if busy and tracked is not None and asyncio.current_task() is _task(tracked):
            busy_seen.set()
        return busy

    monkeypatch.setattr(control, "_endpoint_in_use", observed_in_use)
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
        yield (
            api_app,
            factory,
            server,
            endpoint.endpoint_id,
            aliases,
            running.job_id,
            busy_seen,
        )
    finally:
        server.release_probe.set()
        server.release_load.set()
        tasks = [_task(value) for value in api_app.state.studio_loads.values()]
        for task in tasks:
            if task is not None:
                task.cancel()
        await asyncio.wait_for(
            asyncio.gather(*(task for task in tasks if task), return_exceptions=True), 5
        )
        await listener.close()
        worker_wakes.disconnect()


async def _pending_row(factory, endpoint_id):
    """Read the endpoint load row's request id, state and lease from the database."""
    async with factory() as reader:
        row = await reader.get(tables.StudioLoadJob, endpoint_id)
        endpoint = await reader.get(ModelEndpoint, endpoint_id)
        assert row is not None and endpoint is not None
        return row.load_request_id, row.state, endpoint.studio_load_expires_at


async def _assert_retired(factory, endpoint_id):
    """Assert committed retirement survives both successful and late cleanup writes."""
    async with factory() as reader:
        endpoint = await reader.get(ModelEndpoint, endpoint_id)
        assert endpoint is not None and endpoint.studio_load_expires_at is None
        durable_type = getattr(tables, "StudioLoadJob", None)
        if durable_type is not None:
            assert await reader.get(durable_type, endpoint_id) is None
            consumable = await reader.scalar(
                sa.select(sa.func.count())
                .select_from(durable_type)
                .where(
                    durable_type.endpoint_id == endpoint_id,
                    durable_type.state == "failed",
                    durable_type.started_by_worker.is_(True),
                    durable_type.failure_consumed_by_job_id.is_(None),
                )
            )
            assert consumable == 0


@pytest.mark.parametrize(
    "different_alias", [False, True], ids=["matching", "other-alias"]
)
async def test_accepted_unload_prevents_matching_reload_during_held_probe(
    client, users, unload_case, different_alias
):
    """A trial release cannot undo an accepted unload while its refresh is held."""
    app, factory, server, endpoint_id, aliases, running_id, busy_seen = unload_case
    headers = as_user(users["contributor"])
    root = f"/settings/endpoints/{endpoint_id}/models"
    loaded = await client.post(
        f"{root}/{aliases[0]}/load",
        json={"context_length": 4096, "lanes": 1},
        headers=headers,
    )
    assert loaded.status_code == 202, loaded.text
    task = _task(app.state.studio_loads[endpoint_id])
    assert task is not None
    await asyncio.wait_for(busy_seen.wait(), 5)
    assert not server.loads
    pending = await _pending_row(factory, endpoint_id)
    unload_alias = aliases[1] if different_alias else aliases[0]
    request = asyncio.create_task(
        client.post(f"{root}/{unload_alias}/unload", headers=headers)
    )
    try:
        await asyncio.wait_for(server.probe_started.wait(), 5)
        assert server.accepted.is_set() and not request.done()
        if not different_alias:
            assert endpoint_id not in app.state.studio_loads, (
                "the accepted unload did not commit matching retirement before probing"
            )
            assert task.cancelling() or task.cancelled()
            if getattr(tables, "StudioLoadJob", None) is not None:
                await _assert_retired(factory, endpoint_id)
        async with factory() as release_trial:
            await release_trial.execute(
                sa.update(JobSubmission)
                .where(JobSubmission.job_id == running_id)
                .values(status=RunStatus.SUCCEEDED)
            )
            await release_trial.commit()
        if different_alias:
            await asyncio.wait_for(server.load_started.wait(), 5)
        loads_before_probe_release = list(server.loads)
        server.release_probe.set()
        response = await asyncio.wait_for(request, 5)
        assert response.status_code == 200, response.text
        if different_alias:
            assert len(loads_before_probe_release) == 1
            assert loads_before_probe_release[0]["model_path"] == "unsloth/reload"
            # The unrelated reload keeps its request, state and lease.
            assert await _pending_row(factory, endpoint_id) == pending
        else:
            assert loads_before_probe_release == [], (
                "a matching reload dispatched after Studio accepted unload "
                "while the unload refresh was still blocked"
            )
            assert endpoint_id not in app.state.studio_loads
            await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 5)
            assert task.cancelled()
            assert server.loads == []
            await _assert_retired(factory, endpoint_id)
    finally:
        server.release_probe.set()
        server.release_load.set()
        if not request.done():
            request.cancel()
        await asyncio.gather(request, return_exceptions=True)
        task.cancel()
        await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 5)


async def test_accepted_unload_probe_timeout_releases_matching_reservation(
    client, users, unload_case, monkeypatch
):
    """An accepted unload retires its pending load even when refresh times out."""
    app, factory, server, endpoint_id, aliases, _running_id, busy_seen = unload_case
    headers = as_user(users["contributor"])
    root = f"/settings/endpoints/{endpoint_id}/models/{aliases[0]}"
    loaded = await client.post(
        f"{root}/load", json={"context_length": 4096, "lanes": 1}, headers=headers
    )
    assert loaded.status_code == 202, loaded.text
    task = _task(app.state.studio_loads[endpoint_id])
    assert task is not None
    try:
        await asyncio.wait_for(busy_seen.wait(), 5)
        monkeypatch.setattr(control, "STUDIO_LOAD_TIMEOUT_SECONDS", 0.5)
        response = await asyncio.wait_for(
            client.post(f"{root}/unload", headers=headers), 5
        )
        assert server.accepted.is_set() and server.probe_started.is_set()
        assert response.status_code == 502, response.text
        assert "unloaded the model" in response.text
        async with factory() as reader:
            endpoint = await reader.get(ModelEndpoint, endpoint_id)
            assert endpoint is not None
            lease = endpoint.studio_load_expires_at
        assert endpoint_id not in app.state.studio_loads, (
            "the timed-out refresh retained the matching reload after accepted unload"
        )
        assert task.cancelling() or task.cancelled()
        if getattr(tables, "StudioLoadJob", None) is not None:
            assert lease is None
            await _assert_retired(factory, endpoint_id)
        await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 5)
        assert task.cancelled()
        await _assert_retired(factory, endpoint_id)
        assert server.loads == []
    finally:
        task.cancel()
        await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 5)


async def test_failed_retirement_after_an_accepted_unload_keeps_the_pending_load(
    client, users, unload_case, isolated_engine
):
    """A retirement that fails after Studio unloaded is a 502 and retires nothing."""
    app, factory, server, endpoint_id, aliases, _running_id, busy_seen = unload_case
    headers = as_user(users["contributor"])
    root = f"/settings/endpoints/{endpoint_id}/models/{aliases[0]}"
    server.release_probe.set()
    loaded = await client.post(
        f"{root}/load", json={"context_length": 4096, "lanes": 1}, headers=headers
    )
    assert loaded.status_code == 202, loaded.text
    task = _task(app.state.studio_loads[endpoint_id])
    failing = {"on": True}

    def fail_retirement(_conn, _cursor, statement, *_rest) -> None:
        """Drop the retirement's row delete like a lost connection, while armed."""
        if failing["on"] and "delete from studio_load_jobs" in statement.lower():
            raise ConnectionError("retirement connection lost")

    sa.event.listen(
        isolated_engine.sync_engine, "before_cursor_execute", fail_retirement
    )
    try:
        await asyncio.wait_for(busy_seen.wait(), 5)
        pending = await _pending_row(factory, endpoint_id)
        response = await asyncio.wait_for(
            client.post(f"{root}/unload", headers=headers), 5
        )
        assert server.accepted.is_set()
        assert response.status_code == 502, response.text
        assert "could not be retired" in response.text
        assert await _pending_row(factory, endpoint_id) == pending
        assert _task(app.state.studio_loads[endpoint_id]) is task and not task.done()
        failing["on"] = False
        retried = await asyncio.wait_for(
            client.post(f"{root}/unload", headers=headers), 5
        )
        assert retried.status_code == 200, retried.text
        await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 5)
        assert task.cancelled()
        await _assert_retired(factory, endpoint_id)
    finally:
        sa.event.remove(
            isolated_engine.sync_engine, "before_cursor_execute", fail_retirement
        )
        task.cancel()
        await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 5)
