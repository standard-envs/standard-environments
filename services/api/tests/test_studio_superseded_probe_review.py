"""A superseded failed load probe still verifies the live required settings."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker

from ge_api.db import tables
from ge_api.db.tables import EndpointModel, ModelEndpoint
from ge_api.deps import get_session
from ge_api.services import studio_control as control
from ge_api.services.task_share_invalidation import TaskShareAuthorizationListener
from ge_api.services.worker_wakes import LIVE_CHANNEL, worker_wakes
from ge_api.testing import as_user
from ge_core.adapters.self_hosted_probe import HttpResponse
from ge_core.models.self_hosted import EndpointAccess, EndpointStatus, ServerKind


@pytest.fixture
async def session(isolated_engine):
    """Let HTTP requests and background loads use real independent commits."""
    async with async_sessionmaker(isolated_engine, expire_on_commit=False)() as session:
        yield session


class _Resolver:
    """Resolve the public fixture without an external DNS dependency."""

    async def resolve(self, host):
        """Retain production address validation with a deterministic public IP."""
        assert host == "studio.example.com"
        return ("1.1.1.1",)


class _RecoveringStudio:
    """Accept a load, fail its initial probe, then recover for a newer refresh."""

    def __init__(self, context):
        """Keep the recovery transition and actual verification reads observable."""
        self.context = context
        self.healthy = False
        self.old_probe_released = False
        self.verification_reads = 0
        self.load_requests = []

    async def request(self, method, url, **kwargs):
        """Expose actual failed and successful Studio probe protocol responses."""
        path = "/" + url.split("://", 1)[1].partition("/")[2]
        if method == "POST" and path == "/v1/load":
            self.load_requests.append(dict(kwargs["json_body"]))
            body = {
                "model": "unsloth/review-active",
                "context_length": 4096,
                "native_context_length": 32768,
                "parallel_slots": 2,
                "gguf_variant": "Q4_K_M",
            }
        elif not self.healthy:
            return HttpResponse(503, b"{}")
        elif method == "GET" and path == "/v1/status":
            if self.old_probe_released:
                self.verification_reads += 1
            body = {
                "active_model": "unsloth/review-active",
                "model_identifier": "unsloth/review-active",
                "loaded": [],
                "is_gguf": True,
                "gguf_variant": "Q4_K_M",
                "context_length": self.context,
                "native_context_length": 32768,
                "parallel_slots": 2,
                "llama_cpp_installed_tag": "b10909",
            }
        elif method == "GET" and path == "/v1/models":
            body = {
                "data": [
                    {
                        "id": model_id,
                        "object": "model",
                        "owned_by": "unsloth-studio",
                        "display_name": name,
                        "loaded": model_id == "unsloth/review-active",
                        "quant": "Q4_K_M",
                    }
                    for model_id, name in (
                        ("unsloth/review-active", "active"),
                        ("unsloth/newer-catalog-only", "newer catalog sentinel"),
                    )
                ]
            }
        elif method == "POST" and path == "/v1/messages":
            return HttpResponse(400, b"{}")
        else:
            return HttpResponse(404, b"{}")
        return HttpResponse(200, json.dumps(body).encode())


def _task(value):
    """Normalize B's task handle and main's job.task for the same lifecycle check."""
    return value if isinstance(value, asyncio.Task) else value.task


@pytest.mark.parametrize(
    ("catalog_context", "live_context"),
    [(8192, 4096), (4096, 8192)],
    ids=["matching", "mismatch"],
)
async def test_superseded_failed_probe_verifies_live_required_settings(
    api_app, client, session, users, monkeypatch, catalog_context, live_context
):
    """A newer successful API catalog survives while the old load verifies Studio."""
    alias = f"sh-{uuid4().hex[:8]}-superseded"
    endpoint = ModelEndpoint(
        user_id=users["contributor"],
        label="Studio superseded probe",
        access=EndpointAccess.PUBLIC_URL,
        public_url="https://studio.example.com",
        status=EndpointStatus.CONNECTED,
        server_kind=ServerKind.UNSLOTH_STUDIO,
    )
    session.add(endpoint)
    await session.flush()
    session.add(
        EndpointModel(
            endpoint_id=endpoint.endpoint_id,
            model_id="unsloth/review-active",
            display_name="active",
            gateway_alias=alias,
            loaded=False,
            context_length=4096,
            training_context_length=32768,
            parallel_slots=2,
            quantization="Q4_K_M",
            seen_at=datetime.now(UTC),
        )
    )
    await session.commit()
    endpoint_id = endpoint.endpoint_id
    factory = async_sessionmaker(session.bind, expire_on_commit=False, autoflush=False)
    api_app.state.sessionmaker = factory
    api_app.dependency_overrides.pop(get_session, None)
    api_app.state.studio_loads = {}
    server = _RecoveringStudio(catalog_context)
    api_app.state.endpoint_transport = server
    api_app.state.endpoint_resolver = _Resolver()
    old_probe_finished = asyncio.Event()
    release_old_probe = asyncio.Event()
    real_probe = control.probe_now

    async def hold_failed_probe(*args, **kwargs):
        """Hold an actual failed response before its caller can merge or commit it."""
        result = await real_probe(*args, **kwargs)
        assert result[2].ok is False
        old_probe_finished.set()
        await release_old_probe.wait()
        return result

    monkeypatch.setattr(control, "probe_now", hold_failed_probe)
    listener = TaskShareAuthorizationListener(
        session.bind.url.render_as_string(hide_password=False),
        channels={LIVE_CHANNEL: worker_wakes.receive},
        on_reconnect=(worker_wakes.resync,),
        on_disconnect=(worker_wakes.disconnect,),
    )
    await listener.start()
    assert listener.connected
    worker_wakes.resync()
    task = None
    try:
        headers = as_user(users["contributor"])
        root = f"/settings/endpoints/{endpoint_id}"
        accepted = await client.post(
            f"{root}/models/{alias}/load",
            json={"context_length": 4096, "lanes": 2},
            headers=headers,
        )
        assert accepted.status_code == 202, accepted.text
        tracked = api_app.state.studio_loads[endpoint_id]
        task = _task(tracked)
        assert task is not None
        await asyncio.wait_for(old_probe_finished.wait(), 5)
        server.healthy = True
        newer = await asyncio.wait_for(
            client.post(f"{root}/refresh", headers=headers), 5
        )
        assert newer.status_code == 200, newer.text
        assert len(newer.json()["models"]) == 2
        async with factory() as reader:
            refreshed = await reader.get(ModelEndpoint, endpoint_id)
            assert refreshed is not None
            newer_probe_date = refreshed.probed_at
            newer_catalog_date = refreshed.last_probe_at
            assert newer_probe_date is not None and newer_catalog_date is not None

        # The refreshed catalog keeps its value; only Studio itself now reports another.
        server.context = live_context
        server.old_probe_released = True
        release_old_probe.set()
        await asyncio.wait_for(asyncio.shield(task), 5)
        async with factory() as reader:
            settled = await reader.get(ModelEndpoint, endpoint_id)
            assert settled is not None
            assert settled.status is EndpointStatus.CONNECTED
            assert settled.probed_at == newer_probe_date
            assert settled.last_probe_at == newer_catalog_date
            listed = set(
                await reader.scalars(
                    sa.select(EndpointModel.model_id).where(
                        EndpointModel.endpoint_id == endpoint_id,
                        EndpointModel.disappeared_at.is_(None),
                    )
                )
            )
            assert listed == {"unsloth/review-active", "unsloth/newer-catalog-only"}
            active = await reader.get(
                EndpointModel, (endpoint_id, "unsloth/review-active")
            )
            assert active is not None and active.context_length == catalog_context
            durable_type = getattr(tables, "StudioLoadJob", None)
            outcome = (
                await reader.get(durable_type, endpoint_id)
                if durable_type is not None
                else tracked
            )
            assert outcome is not None
            state, error = outcome.state, outcome.error
        assert len(server.load_requests) == 1
        if live_context == 4096:
            assert state == "loaded", error
        else:
            assert state == "failed", (
                "the superseded failed probe skipped required-settings verification: "
                f"state={state}; error={error}; live_context={live_context}"
            )
            assert "requested 4096, actual 8192" in (error or "")
        assert server.verification_reads >= 1, "Studio was never read for verification"
    finally:
        release_old_probe.set()
        if task is not None and not task.done():
            task.cancel()
        if task is not None:
            await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 5)
        await listener.close()
        worker_wakes.disconnect()
