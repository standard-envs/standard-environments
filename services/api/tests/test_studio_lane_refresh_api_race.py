"""Studio API invalidation must survive a concurrent worker lane-status stamp."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from uuid import uuid4

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlalchemy.orm import selectinload

from ge_api.db.tables import EndpointModel, ModelEndpoint, User
from ge_api.services import endpoints
from ge_core.adapters.local_secrets import LocalFileSecretStore
from ge_core.adapters.self_hosted_probe import ProbedModel, ProbeResult, ProbeTarget
from ge_core.adapters.studio_control import StudioStatus
from ge_core.config import Settings
from ge_core.models.self_hosted import (
    EndpointAccess,
    EndpointStatus,
    ServerKind,
    gateway_alias,
)
from ge_core.ports.identity import Role
from ge_worker import studio_admission


async def test_api_loaded_change_preserves_worker_stamp_committed_during_probe(
    isolated_engine, tmp_path, monkeypatch
) -> None:
    """A stale API None must still invalidate the stamp a worker committed mid-probe."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    owner = f"lane-api-race-{uuid4().hex}"
    model_id = "test/model"
    async with factory() as seed:
        seed.add(User(user_id=owner, role=Role.CONTRIBUTOR))
        await seed.flush()
        endpoint = ModelEndpoint(
            user_id=owner,
            label="API stamp race",
            access=EndpointAccess.PUBLIC_URL,
            public_url="https://studio.example.com",
            status=EndpointStatus.CONNECTED,
            server_kind=ServerKind.UNSLOTH_STUDIO,
        )
        seed.add(endpoint)
        await seed.flush()
        endpoint_id = endpoint.endpoint_id
        seed.add(
            EndpointModel(
                endpoint_id=endpoint_id,
                model_id=model_id,
                display_name="Model",
                gateway_alias=gateway_alias(endpoint_id, model_id),
                loaded=False,
                parallel_slots=1,
                seen_at=datetime.now(UTC),
            )
        )
        await seed.commit()

    store = LocalFileSecretStore(tmp_path / "secrets")
    settings = Settings(_env_file=None)
    target = ProbeTarget("https://studio.example.com", "1.1.1.1")
    probing = asyncio.Event()
    release = asyncio.Event()

    async def held_api_probe(*args, **kwargs):
        """Pause after the API loaded its endpoint and took its own advisory lock."""
        probing.set()
        await release.wait()
        return target, ProbeResult(
            ServerKind.UNSLOTH_STUDIO,
            (ProbedModel(model_id, "Model", loaded=True, parallel_slots=1),),
            False,
        )

    async def worker_target(*args, **kwargs):
        """Resolve the same fixture endpoint for the production worker refresher."""
        return target

    async def worker_status(*args, **kwargs):
        """Keep the model unloaded while the worker records its completed attempt."""
        return StudioStatus(None, None, None, None)

    monkeypatch.setattr(endpoints, "_probe_at", held_api_probe)
    monkeypatch.setattr(studio_admission, "_probe_target", worker_target)
    monkeypatch.setattr(studio_admission, "fetch_status", worker_status)

    async def api_refresh() -> None:
        """Commit the real API refresh after the worker's independent transaction."""
        async with factory() as api:
            endpoint = await api.scalar(
                sa.select(ModelEndpoint)
                .where(ModelEndpoint.endpoint_id == endpoint_id)
                .options(
                    selectinload(ModelEndpoint.models), selectinload(ModelEndpoint.slot)
                )
            )
            assert endpoint is not None and endpoint.studio_lane_refreshed_at is None
            await endpoints.refresh_endpoint(api, store, settings, None, endpoint)
            await api.commit()

    refresh = asyncio.create_task(api_refresh())
    try:
        await asyncio.wait_for(probing.wait(), timeout=5)
        async with factory() as worker:
            await worker.execute(
                sa.text(
                    "SELECT pg_advisory_xact_lock(hashtext(current_database()), :key)"
                ),
                {"key": 0x474521},
            )
            await studio_admission._refresh_lane_facts(
                worker,
                {endpoint_id},
                store=store,
                settings=settings,
                resolver=None,
                transport=None,
            )
            stamp = await worker.scalar(
                sa.select(ModelEndpoint.studio_lane_refreshed_at).where(
                    ModelEndpoint.endpoint_id == endpoint_id
                )
            )
            assert stamp is not None
            await worker.commit()
    finally:
        release.set()
        await asyncio.wait_for(refresh, timeout=5)

    async with factory() as reader:
        assert (
            await reader.scalar(
                sa.select(EndpointModel.loaded).where(
                    EndpointModel.endpoint_id == endpoint_id
                )
            )
            is True
        )
        assert (
            await reader.scalar(
                sa.select(ModelEndpoint.studio_lane_refreshed_at).where(
                    ModelEndpoint.endpoint_id == endpoint_id
                )
            )
            == stamp
        )
