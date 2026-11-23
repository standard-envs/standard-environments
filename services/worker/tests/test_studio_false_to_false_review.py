"""A dispatched load with unknown outcome must fence an older worker status."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from uuid import uuid4

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlalchemy.orm import selectinload

from ge_api.db.tables import EndpointModel, ModelEndpoint, StudioLoadJob, User
from ge_api.services.studio_control import begin_load
from ge_api.services.worker_wakes import worker_wakes
from ge_core.adapters.local_secrets import LocalFileSecretStore
from ge_core.adapters.self_hosted_probe import HttpResponse
from ge_core.adapters.studio_control import StudioLoadOptions
from ge_core.config import Settings
from ge_core.models.self_hosted import EndpointAccess, EndpointStatus, ServerKind
from ge_core.ports.identity import Role
from ge_worker.studio_admission import _refresh_lane_facts

_MODEL_A = "test/false-to-false-a"
_MODEL_B = "test/false-to-false-b"


class _LostLoadStudio:
    """Switch the real served model, then lose the dispatched load's HTTP reply."""

    def __init__(self) -> None:
        """Expose the dispatch and switch handshakes independently of stored facts."""
        self.active_model = _MODEL_A
        self.load_reached = asyncio.Event()
        self.allow_switch = asyncio.Event()
        self.loads: list[str] = []

    def status_reply(self) -> HttpResponse:
        """Capture the model Studio serves when a status read reaches it."""
        return HttpResponse(
            200,
            json.dumps(
                {
                    "active_model": self.active_model,
                    "model_identifier": self.active_model,
                    "context_length": 4096,
                    "native_context_length": 16384,
                    "parallel_slots": 1,
                    "is_gguf": True,
                    "gguf_variant": "Q4_K_M",
                    "llama_cpp_installed_tag": "b10909",
                }
            ).encode(),
        )

    async def request(self, method: str, url: str, **kwargs) -> HttpResponse:
        """Dispatch B after the worker captures A, and fail after the actual switch."""
        assert method == "POST" and url.endswith("/v1/load")
        model = kwargs["json_body"]["model_path"]
        assert model == _MODEL_B
        self.loads.append(model)
        self.load_reached.set()
        await self.allow_switch.wait()
        self.active_model = model
        raise OSError("connection lost after Studio switched the model")


class _HeldOldStatus:
    """Retain the status captured before the failed load switches the server."""

    def __init__(self, studio: _LostLoadStudio) -> None:
        """Use Events to hold one response without another database read."""
        self.studio = studio
        self.reached = asyncio.Event()
        self.release = asyncio.Event()
        self.calls = 0

    async def request(self, method: str, url: str, **kwargs) -> HttpResponse:
        """Return the captured A status only after B's cleanup has committed."""
        del kwargs
        assert method == "GET" and url.endswith("/v1/status")
        self.calls += 1
        response = self.studio.status_reply()
        self.reached.set()
        await self.release.wait()
        return response


class _PublicResolver:
    """Keep the actual destination validation independent of external DNS."""

    async def resolve(self, host: str) -> tuple[str, ...]:
        """Return a public fixture address."""
        del host
        return ("1.1.1.1",)


async def test_failed_dispatched_load_fences_old_status_when_flags_were_already_false(
    isolated_engine, tmp_path
) -> None:
    """False-to-false cleanup must not let a pre-switch status resurrect model A."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    endpoint_id = uuid4()
    owner = f"false-to-false-owner-{uuid4().hex}"
    aliases = {
        model_id: f"sh-{endpoint_id.hex[:8]}-model-{suffix}-q4-k-m"
        for model_id, suffix in ((_MODEL_A, "a"), (_MODEL_B, "b"))
    }
    async with factory() as seed:
        seed.add(User(user_id=owner, role=Role.CONTRIBUTOR))
        await seed.flush()
        seed.add(
            ModelEndpoint(
                endpoint_id=endpoint_id,
                user_id=owner,
                label="False-to-false Studio",
                access=EndpointAccess.PUBLIC_URL,
                public_url="https://studio.example.com",
                status=EndpointStatus.CONNECTED,
                server_kind=ServerKind.UNSLOTH_STUDIO,
            )
        )
        await seed.flush()
        for model_id in (_MODEL_A, _MODEL_B):
            seed.add(
                EndpointModel(
                    endpoint_id=endpoint_id,
                    model_id=model_id,
                    display_name=model_id,
                    gateway_alias=aliases[model_id],
                    loaded=False,
                    context_length=4096,
                    training_context_length=16384,
                    parallel_slots=1,
                    quantization="Q4_K_M",
                    seen_at=datetime.now(UTC),
                )
            )
        await seed.commit()
    studio = _LostLoadStudio()
    held_status = _HeldOldStatus(studio)
    settings = Settings(_env_file=None)
    store = LocalFileSecretStore(tmp_path / "secrets")
    jobs = {}
    worker_wakes.resync()

    async def refresh_in_worker() -> None:
        """Read through the production path after the API releases admission's lock."""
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
                resolver=_PublicResolver(),
                transport=held_status,
            )
            await worker.commit()

    async def committed_flags():
        """Observe the flags and lease without either operation's identity map."""
        async with factory() as reader:
            flags = dict(
                (
                    await reader.execute(
                        sa.select(EndpointModel.model_id, EndpointModel.loaded).where(
                            EndpointModel.endpoint_id == endpoint_id
                        )
                    )
                ).all()
            )
            endpoint = await reader.get(ModelEndpoint, endpoint_id)
            assert endpoint is not None
            return flags, endpoint.studio_load_expires_at

    worker_task = None
    load_task = None
    try:
        # The reservation commits before the worker takes the shared admission lock.
        async with factory() as api:
            endpoint = await api.scalar(
                sa.select(ModelEndpoint)
                .where(ModelEndpoint.endpoint_id == endpoint_id)
                .options(
                    selectinload(ModelEndpoint.models), selectinload(ModelEndpoint.slot)
                )
            )
            assert endpoint is not None
            load = await begin_load(
                api,
                store,
                settings,
                _PublicResolver(),
                studio,
                None,
                endpoint,
                aliases[_MODEL_B],
                StudioLoadOptions(context_length=4096, lanes=1, gguf_variant="Q4_K_M"),
                jobs=jobs,
                sessionmaker=factory,
                remember=False,
            )
            await api.commit()
            load_task = jobs[endpoint_id]
        await asyncio.wait_for(studio.load_reached.wait(), timeout=5)
        worker_task = asyncio.create_task(refresh_in_worker())
        await asyncio.wait_for(held_status.reached.wait(), timeout=5)
        studio.allow_switch.set()
        await asyncio.wait_for(load_task, timeout=5)
        async with factory() as reader:
            stored_load = await reader.get(StudioLoadJob, endpoint_id)
            assert stored_load is not None
            assert stored_load.load_request_id == load.load_request_id
            assert stored_load.state == "failed"
            assert (
                stored_load.error == "connection lost after Studio switched the model"
            )
        assert studio.active_model == _MODEL_B
        assert await committed_flags() == ({_MODEL_A: False, _MODEL_B: False}, None)
        held_status.release.set()
        await asyncio.wait_for(worker_task, timeout=5)
        assert held_status.calls == 1
        assert studio.loads == [_MODEL_B]
        assert await committed_flags() == ({_MODEL_A: False, _MODEL_B: False}, None)
    finally:
        studio.allow_switch.set()
        held_status.release.set()
        tasks = [task for task in (load_task, worker_task) if task is not None]
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        worker_wakes.disconnect()
