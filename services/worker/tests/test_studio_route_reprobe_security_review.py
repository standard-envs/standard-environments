"""A route edit must not restart Studio's admission-blocking refresh window."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from uuid import uuid4

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlalchemy.orm import selectinload
from test_studio_lane_admission import _endpoint, _job

from ge_api.db.tables import EndpointModel, JobSubmission, ModelEndpoint, User
from ge_api.services.endpoints import update_endpoint
from ge_core.adapters.local_secrets import LocalFileSecretStore
from ge_core.adapters.self_hosted_probe import HttpResponse
from ge_core.config import Settings
from ge_core.ports.identity import Role
from ge_core.ports.runner import RunStatus
from ge_worker.studio_admission import (
    STUDIO_LANE_REFRESH_SECONDS,
    studio_admission_for_tick,
)


class _Resolver:
    """Resolve old and edited public routes without external DNS."""

    async def resolve(self, host: str) -> tuple[str, ...]:
        """Preserve production public-address validation for either fixture host."""
        assert host in {"studio.example.com", "edited-studio.example.com"}
        return ("1.1.1.1",)


class _Status:
    """Record real status requests and verify that each holds global admission."""

    def __init__(self, factory, model_id: str) -> None:
        """Keep external request observations independent of the stored stamp."""
        self.factory = factory
        self.model_id = model_id
        self.urls = []

    async def request(self, method: str, url: str, **kwargs) -> HttpResponse:
        """Serve identical model facts on both actual worker-selected URLs."""
        del kwargs
        assert method == "GET" and url.endswith("/v1/status")
        async with self.factory() as claimant:
            admission_available = await claimant.scalar(
                sa.text(
                    "SELECT pg_try_advisory_xact_lock("
                    "hashtext(current_database()), :key)"
                ),
                {"key": 0x474521},
            )
        assert admission_available is False
        self.urls.append(url)
        return HttpResponse(
            200,
            json.dumps(
                {
                    "active_model": self.model_id,
                    "model_identifier": self.model_id,
                    "parallel_slots": 2,
                }
            ).encode(),
        )


class _HeldStatus(_Status):
    """Hold one actual status response across the independently committed edit."""

    def __init__(self, factory, model_id: str) -> None:
        """Expose request/release events without a second database read."""
        super().__init__(factory, model_id)
        self.reached = asyncio.Event()
        self.release = asyncio.Event()

    async def request(self, method: str, url: str, **kwargs) -> HttpResponse:
        """Capture the old source response while the real admission lock is held."""
        response = await super().request(method, url, **kwargs)
        self.reached.set()
        await self.release.wait()
        return response


async def test_url_edit_does_not_reopen_status_refresh_inside_existing_window(
    isolated_engine, tmp_path
) -> None:
    """Alternating committed URL edits must not restart the existing probe window."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    settings = Settings(_env_file=None)
    store = LocalFileSecretStore(tmp_path / "secrets")
    async with factory.begin() as seed:
        seed.add(User(user_id="dev-contributor", role=Role.CONTRIBUTOR))
    observations = {}

    for edit_url in (False, True):
        async with factory() as seed:
            endpoint, model = await _endpoint(
                seed,
                {"contributor": "dev-contributor"},
                label="URL refresh-window security witness",
                alias=f"sh-{uuid4().hex[:8]}-route-security",
                parallel_slots=2,
            )
            pending = _job(status=RunStatus.PENDING, alias=model.gateway_alias)
            seed.add(pending)
            await seed.commit()
            endpoint_id = endpoint.endpoint_id
            status = _Status(factory, model.model_id)

        async def tick(transport=status) -> None:
            """Use actual admission under its real transaction-wide global gate."""
            async with factory() as worker:
                await worker.execute(
                    sa.text(
                        "SELECT pg_advisory_xact_lock("
                        "hashtext(current_database()), :key)"
                    ),
                    {"key": 0x474521},
                )
                await studio_admission_for_tick(
                    worker,
                    store=store,
                    settings=settings,
                    resolver=_Resolver(),
                    transport=transport,
                )
                await worker.commit()

        started_at = datetime.now(UTC)
        await tick()
        assert status.urls == ["https://studio.example.com/v1/status"]
        stamps = []
        for next_url in (
            "https://edited-studio.example.com",
            "https://studio.example.com",
        ):
            async with factory() as api:
                endpoint = await api.scalar(
                    sa.select(ModelEndpoint)
                    .where(ModelEndpoint.endpoint_id == endpoint_id)
                    .options(
                        selectinload(ModelEndpoint.models),
                        selectinload(ModelEndpoint.slot),
                    )
                )
                assert endpoint is not None
                before_stamp = endpoint.studio_lane_refreshed_at
                _, _, routing_changed = await update_endpoint(
                    api,
                    store,
                    settings,
                    endpoint=endpoint,
                    public_url=next_url if edit_url else None,
                    label=None if edit_url else "Unchanged URL control",
                )
                assert routing_changed is edit_url
                await api.commit()
            async with factory() as reader:
                endpoint = await reader.get(ModelEndpoint, endpoint_id)
                assert endpoint is not None
                stamps.append((before_stamp, endpoint.studio_lane_refreshed_at))
                assert endpoint.public_url == (
                    next_url if edit_url else "https://studio.example.com"
                )
            await tick()
        elapsed = (datetime.now(UTC) - started_at).total_seconds()
        assert elapsed < STUDIO_LANE_REFRESH_SECONDS
        observations[edit_url] = list(status.urls)
        print(
            f"url_edit={edit_url} status_urls={status.urls} elapsed={elapsed:.3f}s "
            f"stamp_changes={stamps}"
        )
        # Retire this scenario's candidate before the next independent comparison.
        async with factory.begin() as cleanup:
            await cleanup.execute(
                sa.update(JobSubmission)
                .where(JobSubmission.job_id == pending.job_id)
                .values(status=RunStatus.SUCCEEDED)
            )

    assert observations[False] == ["https://studio.example.com/v1/status"]
    assert len(observations[True]) == 1, (
        "a committed URL edit reopened admission-blocking Studio I/O inside "
        f"the existing refresh window: control={observations[False]}, "
        f"edited={observations[True]}"
    )


async def test_fenced_inflight_attempt_still_throttles_the_next_admission_tick(
    isolated_engine, tmp_path
) -> None:
    """An edit during a probe must not allow another probe in the same window."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    settings = Settings(_env_file=None)
    store = LocalFileSecretStore(tmp_path / "secrets")
    async with factory() as seed:
        seed.add(User(user_id="dev-contributor", role=Role.CONTRIBUTOR))
        await seed.flush()
        endpoint, model = await _endpoint(
            seed,
            {"contributor": "dev-contributor"},
            label="Route edit during Studio status",
            alias=f"sh-{uuid4().hex[:8]}-inflight-security",
            parallel_slots=2,
        )
        seed.add(_job(status=RunStatus.PENDING, alias=model.gateway_alias))
        await seed.commit()
        endpoint_id, model_id = endpoint.endpoint_id, model.model_id
    status = _HeldStatus(factory, model_id)

    async def tick() -> None:
        """Run real admission in a separate transaction for each wake."""
        async with factory() as worker:
            await worker.execute(
                sa.text(
                    "SELECT pg_advisory_xact_lock(hashtext(current_database()), :key)"
                ),
                {"key": 0x474521},
            )
            await studio_admission_for_tick(
                worker,
                store=store,
                settings=settings,
                resolver=_Resolver(),
                transport=status,
            )
            await worker.commit()

    started_at = datetime.now(UTC)
    task = asyncio.create_task(tick())
    try:
        await asyncio.wait_for(status.reached.wait(), STUDIO_LANE_REFRESH_SECONDS)
        async with factory() as api:
            endpoint = await api.scalar(
                sa.select(ModelEndpoint)
                .where(ModelEndpoint.endpoint_id == endpoint_id)
                .options(
                    selectinload(ModelEndpoint.models), selectinload(ModelEndpoint.slot)
                )
            )
            assert endpoint is not None
            _, _, changed = await update_endpoint(
                api,
                store,
                settings,
                endpoint=endpoint,
                public_url="https://edited-studio.example.com",
            )
            assert changed
            await api.commit()
        status.release.set()
        await asyncio.wait_for(task, STUDIO_LANE_REFRESH_SECONDS)
        async with factory() as reader:
            endpoint = await reader.get(ModelEndpoint, endpoint_id)
            model = await reader.get(EndpointModel, (endpoint_id, model_id))
            assert endpoint is not None and model is not None
            assert endpoint.public_url == "https://edited-studio.example.com"
            assert model.loaded is True and model.parallel_slots == 2
            fenced_attempt_stamp = endpoint.studio_lane_refreshed_at
            assert fenced_attempt_stamp is not None
        assert status.urls == ["https://studio.example.com/v1/status"]
        await asyncio.wait_for(tick(), STUDIO_LANE_REFRESH_SECONDS)
        elapsed = (datetime.now(UTC) - started_at).total_seconds()
        assert elapsed < STUDIO_LANE_REFRESH_SECONDS
        print(
            f"inflight_edit status_urls={status.urls} elapsed={elapsed:.3f}s "
            f"fenced_attempt_stamp={fenced_attempt_stamp}"
        )
        assert len(status.urls) == 1, (
            "a fenced status attempt failed to retain the refresh window: "
            f"{status.urls}; stamp={fenced_attempt_stamp}"
        )
    finally:
        status.release.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
