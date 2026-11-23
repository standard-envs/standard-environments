"""A stale worker reply must not replace context committed by Refresh Models."""

from __future__ import annotations

import asyncio
import inspect
import json
from datetime import UTC, datetime
from uuid import uuid4

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlalchemy.orm import selectinload

from ge_api.db.tables import EndpointModel, ModelEndpoint, User
from ge_api.services.endpoints import refresh_endpoint
from ge_core.adapters.local_secrets import LocalFileSecretStore
from ge_core.adapters.self_hosted_probe import HttpResponse
from ge_core.config import Settings
from ge_core.models.self_hosted import EndpointAccess, EndpointStatus, ServerKind
from ge_core.ports.identity import Role
from ge_worker.studio_admission import _refresh_lane_facts

_MODEL_ID = "test/context-fence-model"
_OLD_CONTEXT = 4096
_NEW_CONTEXT = 8192


class _ContextStudio:
    """Serve recorded Studio response shapes with one model and a fixed context."""

    def __init__(self, context: int) -> None:
        """Keep the observed context independent of either database session."""
        self.context = context
        self.calls: list[tuple[str, str]] = []

    async def request(self, method: str, url: str, **kwargs) -> HttpResponse:
        """Expose status, model discovery and Anthropic detection to real probes."""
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
                        "display_name": "Context fence model",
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


class _HeldOldContext(_ContextStudio):
    """Hold the worker's old reply until a separate API refresh commits."""

    def __init__(self) -> None:
        """Expose a handshake without a clock-driven database read."""
        super().__init__(_OLD_CONTEXT)
        self.reached = asyncio.Event()
        self.release = asyncio.Event()

    async def request(self, method: str, url: str, **kwargs) -> HttpResponse:
        """Capture the old response before allowing the owner to refresh context."""
        response = await super().request(method, url, **kwargs)
        assert method == "GET" and url.endswith("/v1/status")
        self.reached.set()
        await self.release.wait()
        return response


class _PublicResolver:
    """Resolve the public fixture endpoint without external DNS."""

    async def resolve(self, host: str) -> tuple[str, ...]:
        """Return an address accepted by the actual probe target validation."""
        del host
        return ("1.1.1.1",)


async def test_api_refreshed_context_survives_a_worker_reply_matching_its_snapshot(
    isolated_engine, tmp_path
) -> None:
    """A context-only API refresh wins over a worker reply equal to its old snapshot."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    endpoint_id = uuid4()
    owner = f"context-fence-owner-{uuid4().hex}"
    async with factory() as seed:
        seed.add(User(user_id=owner, role=Role.CONTRIBUTOR))
        await seed.flush()
        seed.add(
            ModelEndpoint(
                endpoint_id=endpoint_id,
                user_id=owner,
                label="Context fence Studio",
                access=EndpointAccess.PUBLIC_URL,
                public_url="https://studio.example.com",
                status=EndpointStatus.CONNECTED,
                server_kind=ServerKind.UNSLOTH_STUDIO,
            )
        )
        await seed.flush()
        seed.add(
            EndpointModel(
                endpoint_id=endpoint_id,
                model_id=_MODEL_ID,
                display_name="Context fence model",
                gateway_alias=f"sh-{endpoint_id.hex[:8]}-context-q4-k-m",
                loaded=True,
                context_length=_OLD_CONTEXT,
                training_context_length=16384,
                parallel_slots=2,
                quantization="Q4_K_M",
                seen_at=datetime.now(UTC),
            )
        )
        await seed.commit()
    settings = Settings(_env_file=None)
    store = LocalFileSecretStore(tmp_path / "secrets")
    worker_transport = _HeldOldContext()
    api_transport = _ContextStudio(_NEW_CONTEXT)

    async def refresh_in_worker() -> None:
        """Use the real refresh with only its legacy cache argument adapted."""
        async with factory() as worker:
            await worker.execute(
                sa.text(
                    "SELECT pg_advisory_xact_lock(hashtext(current_database()), :key)"
                ),
                {"key": 0x474521},
            )
            compatibility = (
                {"refresh_cache": {}}
                if "refresh_cache" in inspect.signature(_refresh_lane_facts).parameters
                else {}
            )
            await _refresh_lane_facts(
                worker,
                {endpoint_id},
                store=store,
                settings=settings,
                resolver=_PublicResolver(),
                transport=worker_transport,
                **compatibility,
            )
            await worker.commit()

    worker_task = asyncio.create_task(refresh_in_worker())
    try:
        await asyncio.wait_for(worker_transport.reached.wait(), timeout=5)
        async with factory() as api:
            endpoint = await api.scalar(
                sa.select(ModelEndpoint)
                .where(ModelEndpoint.endpoint_id == endpoint_id)
                .options(
                    selectinload(ModelEndpoint.models), selectinload(ModelEndpoint.slot)
                )
            )
            assert endpoint is not None
            _, result = await refresh_endpoint(
                api,
                store,
                settings,
                None,
                endpoint,
                resolver=_PublicResolver(),
                transport=api_transport,
            )
            assert result.ok and result.server_kind is ServerKind.UNSLOTH_STUDIO
            await api.commit()
        async with factory() as reader:
            updated = await reader.get(EndpointModel, (endpoint_id, _MODEL_ID))
            assert updated is not None
            assert updated.loaded is True
            assert updated.context_length == _NEW_CONTEXT
        worker_transport.release.set()
        await asyncio.wait_for(worker_task, timeout=5)
        async with factory() as reader:
            final = await reader.get(EndpointModel, (endpoint_id, _MODEL_ID))
            assert final is not None and final.loaded is True
            assert final.context_length == _NEW_CONTEXT
        assert len(worker_transport.calls) == 1
        assert any(url.endswith("/v1/models") for _, url in api_transport.calls)
    finally:
        worker_transport.release.set()
        if not worker_task.done():
            worker_task.cancel()
        await asyncio.gather(worker_task, return_exceptions=True)
