"""An edited Studio route must reject a reply already read from its predecessor."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlalchemy.orm import selectinload

from ge_api.db.tables import EndpointModel, ModelEndpoint, User
from ge_api.services.endpoints import refresh_endpoint, update_endpoint
from ge_core.adapters.local_secrets import LocalFileSecretStore
from ge_core.adapters.self_hosted_probe import HttpResponse
from ge_core.config import Settings
from ge_core.models.self_hosted import EndpointAccess, EndpointStatus, ServerKind
from ge_core.ports.identity import Role
from ge_worker.studio_admission import _refresh_lane_facts

_MODEL_ID = "test/route-fence-model"
_OLD_URL = "https://old-studio.example.com"
_NEW_URL = "https://new-studio.example.com"
_OLD_KEY = "lm-studio-token-old-123456789"
_NEW_KEY = "lm-studio-token-new-987654321"


class _RouteStatus:
    """Check the actual target and return a distinct status for that server."""

    def __init__(self, url: str, key: str, context: int) -> None:
        """Keep the server's answer independent of the stored model facts."""
        self.url = url
        self.key = key
        self.context = context
        self.calls = 0

    async def request(self, method: str, url: str, **kwargs) -> HttpResponse:
        """Validate URL and credential selected by the real worker target resolver."""
        assert method == "GET" and url == f"{self.url}/v1/status"
        assert kwargs["headers"]["Authorization"] == f"Bearer {self.key}"
        self.calls += 1
        return HttpResponse(
            200,
            json.dumps(
                {
                    "active_model": _MODEL_ID,
                    "model_identifier": _MODEL_ID,
                    "context_length": self.context,
                    "native_context_length": 16384,
                    "parallel_slots": 2,
                    "is_gguf": True,
                    "gguf_variant": "Q4_K_M",
                }
            ).encode(),
        )


class _HeldOldRoute(_RouteStatus):
    """Hold the old server's captured reply across an independently committed edit."""

    def __init__(self) -> None:
        """Expose event handshakes without repeated database reads."""
        super().__init__(_OLD_URL, _OLD_KEY, 8192)
        self.reached = asyncio.Event()
        self.release = asyncio.Event()

    async def request(self, method: str, url: str, **kwargs) -> HttpResponse:
        """Capture the response before the API changes its source."""
        response = await super().request(method, url, **kwargs)
        self.reached.set()
        await self.release.wait()
        return response


class _FailedNewRoute:
    """Fail the edit's real follow-up probe without changing any model facts."""

    def __init__(self, url: str, key: str) -> None:
        """Record that the API actually probed the newly installed source."""
        self.url = url
        self.key = key
        self.calls = 0

    async def request(self, method: str, url: str, **kwargs) -> HttpResponse:
        """Reject all discovery requests on the edited URL and credential."""
        del method
        assert url.startswith(f"{self.url}/")
        assert kwargs["headers"]["Authorization"] == f"Bearer {self.key}"
        self.calls += 1
        return HttpResponse(503, b"{}")


class _PublicResolver:
    """Resolve both fixture servers without external DNS."""

    async def resolve(self, host: str) -> tuple[str, ...]:
        """Supply a public address accepted by production target validation."""
        del host
        return ("1.1.1.1",)


@pytest.mark.parametrize("edit", ("public-url", "upstream-key"))
async def test_route_edit_rejects_old_worker_reply_and_checks_new_route(
    isolated_engine, tmp_path, edit: str
) -> None:
    """A late old-source reply changes neither facts nor the new route's freshness."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    endpoint_id = uuid4()
    owner = f"route-fence-owner-{uuid4().hex}"
    settings = Settings(_env_file=None)
    store = LocalFileSecretStore(tmp_path / "secrets")
    old_ref = await store.put(_OLD_KEY)
    async with factory() as seed:
        seed.add(User(user_id=owner, role=Role.CONTRIBUTOR))
        await seed.flush()
        seed.add(
            ModelEndpoint(
                endpoint_id=endpoint_id,
                user_id=owner,
                label="Route fence Studio",
                access=EndpointAccess.PUBLIC_URL,
                public_url=_OLD_URL,
                upstream_key_secret_ref=old_ref,
                status=EndpointStatus.CONNECTED,
                server_kind=ServerKind.UNSLOTH_STUDIO,
            )
        )
        await seed.flush()
        seed.add(
            EndpointModel(
                endpoint_id=endpoint_id,
                model_id=_MODEL_ID,
                display_name="Route fence model",
                gateway_alias=f"sh-{endpoint_id.hex[:8]}-route-q4-k-m",
                loaded=True,
                context_length=4096,
                training_context_length=16384,
                parallel_slots=2,
                quantization="Q4_K_M",
                seen_at=datetime.now(UTC),
            )
        )
        await seed.commit()

    old_route = _HeldOldRoute()
    new_url = _NEW_URL if edit == "public-url" else _OLD_URL
    new_key = _NEW_KEY if edit == "upstream-key" else _OLD_KEY
    failed_probe = _FailedNewRoute(new_url, new_key)
    new_route = _RouteStatus(new_url, new_key, 12288)

    async def worker_refresh(transport) -> None:
        """Use real worker refresh under its global admission gate."""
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
                transport=transport,
            )
            await worker.commit()

    worker_task = asyncio.create_task(worker_refresh(old_route))
    try:
        await asyncio.wait_for(old_route.reached.wait(), timeout=5)
        async with factory() as api:
            endpoint = await api.scalar(
                sa.select(ModelEndpoint)
                .where(ModelEndpoint.endpoint_id == endpoint_id)
                .options(
                    selectinload(ModelEndpoint.models), selectinload(ModelEndpoint.slot)
                )
            )
            assert endpoint is not None
            endpoint, _, changed = await update_endpoint(
                api,
                store,
                settings,
                endpoint=endpoint,
                public_url=new_url if edit == "public-url" else None,
                upstream_api_key=new_key if edit == "upstream-key" else None,
            )
            assert changed
            # The PATCH route commits the edit before starting its follow-up probe.
            await api.commit()
            _, result = await refresh_endpoint(
                api,
                store,
                settings,
                None,
                endpoint,
                resolver=_PublicResolver(),
                transport=failed_probe,
            )
            assert not result.ok
            await api.commit()
        assert failed_probe.calls > 0
        old_route.release.set()
        await asyncio.wait_for(worker_task, timeout=5)
        async with factory() as reader:
            endpoint = await reader.get(ModelEndpoint, endpoint_id)
            model = await reader.get(EndpointModel, (endpoint_id, _MODEL_ID))
            assert endpoint is not None and model is not None
            assert endpoint.public_url == new_url
            assert endpoint.last_probe_at is None
            assert model.loaded is True
            assert model.context_length == 4096
            assert endpoint.studio_lane_refreshed_at is not None
        assert old_route.calls == 1
        await asyncio.wait_for(worker_refresh(new_route), timeout=5)
        # The 2026-11-23 ruling keeps the old attempt's cooldown after an edit;
        # the new route is read once that existing window has passed.
        assert new_route.calls == 0
        async with factory.begin() as expire:
            await expire.execute(
                sa.update(ModelEndpoint)
                .where(ModelEndpoint.endpoint_id == endpoint_id)
                .values(
                    studio_lane_refreshed_at=datetime.now(UTC) - timedelta(minutes=1)
                )
            )
        await asyncio.wait_for(worker_refresh(new_route), timeout=5)
        assert new_route.calls == 1
        async with factory() as reader:
            model = await reader.get(EndpointModel, (endpoint_id, _MODEL_ID))
            assert model is not None and model.context_length == 12288
    finally:
        old_route.release.set()
        if not worker_task.done():
            worker_task.cancel()
        await asyncio.gather(worker_task, return_exceptions=True)
