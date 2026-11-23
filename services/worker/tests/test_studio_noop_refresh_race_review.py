"""A newer API observation must fence an older reply even when its facts match DB."""

from __future__ import annotations

import asyncio
import json
from uuid import uuid4

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlalchemy.orm import selectinload

from ge_api.db.tables import EndpointModel, ModelEndpoint, User
from ge_api.services.endpoints import refresh_endpoint
from ge_core.adapters.local_secrets import LocalFileSecretStore
from ge_core.adapters.self_hosted_probe import PROBE_TIMEOUT_SECONDS, HttpResponse
from ge_core.config import Settings
from ge_core.models.self_hosted import EndpointAccess, EndpointStatus
from ge_core.ports.identity import Role
from ge_worker.studio_admission import _refresh_lane_facts

_MODEL_ID = "test/noop-refresh-race"


class _Studio:
    """Serve real discovery/status response shapes with an independently set context."""

    def __init__(self, context: int) -> None:
        """Keep served context and request observations outside database state."""
        self.context = context
        self.calls = []

    async def request(self, method: str, url: str, **kwargs) -> HttpResponse:
        """Answer actual Studio probe requests without replacing the probe logic."""
        del kwargs
        self.calls.append((method, url))
        if method == "GET" and url.endswith("/v1/status"):
            body = {
                "active_model": _MODEL_ID,
                "model_identifier": _MODEL_ID,
                "loaded": [_MODEL_ID],
                "context_length": self.context,
                "native_context_length": 16384,
                "parallel_slots": 2,
                "is_gguf": True,
                "gguf_variant": "Q4_K_M",
                "llama_cpp_installed_tag": "b10909",
            }
        elif method == "GET" and url.endswith("/v1/models"):
            body = {
                "data": [
                    {
                        "id": _MODEL_ID,
                        "object": "model",
                        "owned_by": "unsloth-studio",
                        "display_name": "No-op refresh model",
                        "loaded": True,
                        "quant": "Q4_K_M",
                    }
                ]
            }
        elif method == "POST" and url.endswith("/v1/messages"):
            return HttpResponse(400, b"{}")
        else:
            return HttpResponse(404, b"{}")
        return HttpResponse(200, json.dumps(body).encode())


class _IntermediateStatus(_Studio):
    """Capture transient context before the newer API sees the restored server."""

    def __init__(self) -> None:
        """Hold the captured 8192 reply until the newer 4096 API refresh commits."""
        super().__init__(8192)
        self.reached = asyncio.Event()
        self.release = asyncio.Event()

    async def request(self, method: str, url: str, **kwargs) -> HttpResponse:
        """Retain the actual earlier status body across the API transaction."""
        assert method == "GET" and url.endswith("/v1/status")
        reply = await super().request(method, url, **kwargs)
        self.reached.set()
        await self.release.wait()
        return reply


class _Resolver:
    """Keep the real public-destination checks independent of DNS."""

    async def resolve(self, host: str) -> tuple[str, ...]:
        """Resolve only the seeded Studio server."""
        assert host == "studio.example.com"
        return ("1.1.1.1",)


async def test_noop_api_refresh_fences_an_older_intermediate_worker_reply(
    isolated_engine, tmp_path
) -> None:
    """A committed observation of 4096 must survive the earlier captured 8192 reply."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    endpoint_id = uuid4()
    owner = f"noop-refresh-owner-{uuid4().hex}"
    settings = Settings(_env_file=None)
    store = LocalFileSecretStore(tmp_path / "secrets")
    current = _Studio(4096)
    intermediate = _IntermediateStatus()
    async with factory() as seed:
        seed.add(User(user_id=owner, role=Role.CONTRIBUTOR))
        await seed.flush()
        seed.add(
            ModelEndpoint(
                endpoint_id=endpoint_id,
                user_id=owner,
                label="No-op refresh race Studio",
                access=EndpointAccess.PUBLIC_URL,
                public_url="https://studio.example.com",
                status=EndpointStatus.CONNECTED,
            )
        )
        await seed.commit()

    async def endpoint_for(session):
        """Load the current endpoint and catalog in each independent transaction."""
        endpoint = await session.scalar(
            sa.select(ModelEndpoint)
            .where(ModelEndpoint.endpoint_id == endpoint_id)
            .options(
                selectinload(ModelEndpoint.models), selectinload(ModelEndpoint.slot)
            )
        )
        assert endpoint is not None
        return endpoint

    async def api_refresh():
        """Run and commit the actual API refresh against the restored 4096 server."""
        async with factory() as api:
            _, result = await refresh_endpoint(
                api,
                store,
                settings,
                None,
                await endpoint_for(api),
                resolver=_Resolver(),
                transport=current,
            )
            assert result.ok
            await api.commit()

    async def persisted():
        """Read committed model facts and the optional branch fence independently."""
        async with factory() as reader:
            endpoint = await reader.get(ModelEndpoint, endpoint_id)
            model = await reader.get(EndpointModel, (endpoint_id, _MODEL_ID))
            assert endpoint is not None and model is not None
            return (
                (
                    model.loaded,
                    model.context_length,
                    model.training_context_length,
                    model.parallel_slots,
                    model.quantization,
                    model.load_settings,
                    model.judge_certified_at,
                    model.judge_certification_reason,
                ),
                getattr(endpoint, "studio_loaded_facts_version", None),
                getattr(endpoint, "studio_lane_refreshed_at", None),
            )

    async def worker_refresh():
        """Keep the real admission gate while the old live read is in flight."""
        async with factory() as worker:
            await worker.execute(
                sa.text(
                    "SELECT pg_advisory_xact_lock(hashtext(current_database()), :key)"
                ),
                {"key": 0x474521},
            )
            await _refresh_lane_facts(
                worker,
                {endpoint_id},
                store=store,
                settings=settings,
                resolver=_Resolver(),
                transport=intermediate,
            )
            await worker.commit()

    await api_refresh()
    stored_facts, before_version, _ = await persisted()
    assert stored_facts[:5] == (True, 4096, 16384, 2, "Q4_K_M")
    task = asyncio.create_task(worker_refresh())
    try:
        async with asyncio.timeout(PROBE_TIMEOUT_SECONDS):
            await intermediate.reached.wait()
            await api_refresh()
            api_facts, api_version, _ = await persisted()
            assert api_facts == stored_facts
            intermediate.release.set()
            await task
        final_facts, final_version, final_stamp = await persisted()
        assert len(intermediate.calls) == 1
        assert sum(url.endswith("/v1/status") for _method, url in current.calls) == 2
        print(
            f"stored_facts={stored_facts} newer_api_facts={api_facts} "
            f"final_worker_facts={final_facts} versions="
            f"{before_version}->{api_version}->{final_version} stamp={final_stamp}"
        )
        assert final_facts == api_facts, (
            "a newer successful no-op API refresh did not fence the captured "
            f"intermediate worker reply: newer={api_facts}, final={final_facts}"
        )
    finally:
        intermediate.release.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
