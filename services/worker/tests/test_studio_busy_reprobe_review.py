"""Compare busy-endpoint cooldowns through real admission ticks on A and main."""

from __future__ import annotations

import asyncio
import inspect
import json
from datetime import UTC, datetime
from uuid import uuid4

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_studio_lane_admission import _endpoint, _job

from ge_api.db.tables import EndpointModel, ModelEndpoint, User
from ge_core.adapters.local_secrets import LocalFileSecretStore
from ge_core.adapters.self_hosted_probe import HttpResponse
from ge_core.config import Settings
from ge_core.ports.identity import Role
from ge_core.ports.runner import RunStatus
from ge_worker import store
from ge_worker.studio_admission import (
    STUDIO_LANE_REFRESH_SECONDS,
    studio_admission_for_tick,
)


class BusyStatus:
    """Return unchanged facts once and hold a second request if one actually arrives."""

    def __init__(self, model_id: str, *, hold_first=False) -> None:
        """Keep test observations and an explicit release for the unexpected request."""
        self.model_id = model_id
        self.calls = 0
        self.hold_first = hold_first
        self.first_request = asyncio.Event()
        self.release_first = asyncio.Event()
        self.second_request = asyncio.Event()
        self.release = asyncio.Event()

    async def request(self, method: str, url: str, **kwargs) -> HttpResponse:
        """Preserve every stored status fact so main need not write a locked model."""
        del kwargs
        assert method == "GET" and url.endswith("/v1/status")
        self.calls += 1
        if self.calls == 1:
            self.first_request.set()
            if self.hold_first:
                await self.release_first.wait()
        if self.calls == 2:
            self.second_request.set()
            await self.release.wait()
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


class PublicResolver:
    """Keep the endpoint probe independent of external DNS."""

    async def resolve(self, host: str) -> tuple[str, ...]:
        """Return a production-valid public address."""
        del host
        return ("1.1.1.1",)


async def test_busy_unchanged_endpoint_keeps_cooldown_between_admission_ticks(
    isolated_engine, tmp_path
) -> None:
    """Three wakes under one API hold probe at most once and claim unrelated work."""
    await _exercise_three_wakes(
        isolated_engine, tmp_path, hold_after_probe_started=False
    )


async def test_hold_after_probe_precheck_does_not_repeat_probes(
    isolated_engine, tmp_path
) -> None:
    """A hold during the first probe permits that probe alone across three wakes."""
    await _exercise_three_wakes(
        isolated_engine, tmp_path, hold_after_probe_started=True
    )


async def _exercise_three_wakes(isolated_engine, tmp_path, *, hold_after_probe_started):
    """Exercise the real cache or precheck across three ticks under one hold."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    alias = f"sh-{uuid4().hex[:8]}-busy-review"
    async with factory() as seed:
        seed.add(User(user_id="dev-contributor", role=Role.CONTRIBUTOR))
        await seed.flush()
        endpoint, model = await _endpoint(
            seed,
            {"contributor": "dev-contributor"},
            label="busy unchanged endpoint",
            alias=alias,
            parallel_slots=2,
        )
        related = _job(status=RunStatus.PENDING, alias=alias)
        unrelated = [
            _job(
                status=RunStatus.PENDING,
                alias=f"sh-{uuid4().hex[:8]}-unrelated-review",
            )
            for _wake in range(3)
        ]
        seed.add_all([related, *unrelated])
        await seed.commit()
        endpoint_id, model_id = endpoint.endpoint_id, model.model_id
        unrelated_ids = [job.job_id for job in unrelated]
    transport = BusyStatus(model_id, hold_first=hold_after_probe_started)
    settings = Settings(_env_file=None)
    secrets = LocalFileSecretStore(tmp_path / "secrets")
    refresh_cache = {}
    uses_process_cache = (
        "refresh_cache" in inspect.signature(studio_admission_for_tick).parameters
    )

    async def admission_tick() -> None:
        """Run one real tick with its production global admission gate and commit."""
        async with factory() as worker:
            await worker.execute(
                sa.text(
                    "SELECT pg_advisory_xact_lock(hashtext(current_database()), :key)"
                ),
                {"key": 0x474521},
            )
            options = {"refresh_cache": refresh_cache} if uses_process_cache else {}
            await studio_admission_for_tick(
                worker,
                store=secrets,
                settings=settings,
                resolver=PublicResolver(),
                transport=transport,
                **options,
            )
            await worker.commit()

    async def hold_api_rows(api_refresh):
        """Acquire the same endpoint and model row locks as an API refresh flush."""
        await api_refresh.execute(
            sa.update(ModelEndpoint)
            .where(ModelEndpoint.endpoint_id == endpoint_id)
            .values(probed_at=datetime.now(UTC))
        )
        await api_refresh.execute(
            sa.update(EndpointModel)
            .where(EndpointModel.endpoint_id == endpoint_id)
            .values(seen_at=datetime.now(UTC))
        )

    async with factory() as api_refresh:
        tick = probe_notice = None
        claimed_ids = []
        try:
            if hold_after_probe_started:
                tick = asyncio.create_task(admission_tick())
                await asyncio.wait_for(
                    transport.first_request.wait(), timeout=STUDIO_LANE_REFRESH_SECONDS
                )
                assert transport.calls == 1
            await asyncio.wait_for(
                hold_api_rows(api_refresh), timeout=STUDIO_LANE_REFRESH_SECONDS
            )
            hold_started_at = datetime.now(UTC)
            transport.release_first.set()
            for unrelated_id in unrelated_ids:
                if tick is None:
                    tick = asyncio.create_task(admission_tick())
                probe_notice = asyncio.create_task(transport.second_request.wait())
                done, _ = await asyncio.wait(
                    {tick, probe_notice},
                    return_when=asyncio.FIRST_COMPLETED,
                    timeout=STUDIO_LANE_REFRESH_SECONDS,
                )
                assert done, (
                    "neither the admission tick nor a second status request completed"
                )
                assert (datetime.now(UTC) - hold_started_at).total_seconds() < (
                    STUDIO_LANE_REFRESH_SECONDS
                )
                if tick in done:
                    await tick
                else:
                    assert transport.calls == 2
                    assert not tick.done()
                async with factory() as independent_claimant:
                    admission_available = await independent_claimant.scalar(
                        sa.text(
                            "SELECT pg_try_advisory_xact_lock("
                            "hashtext(current_database()), :key)"
                        ),
                        {"key": 0x474521},
                    )
                    claimed = (
                        await store.claim(independent_claimant, job_ids=[unrelated_id])
                        if admission_available
                        else None
                    )
                    await independent_claimant.commit()
                assert admission_available is True, (
                    "an unchanged-endpoint re-probe during the same API hold "
                    "retained global admission and blocked the unrelated claim"
                )
                assert claimed is not None and claimed.job_id == unrelated_id
                claimed_ids.append(claimed.job_id)
                assert transport.calls <= 1
                assert not transport.second_request.is_set()
                probe_notice.cancel()
                await asyncio.gather(probe_notice, return_exceptions=True)
                tick = probe_notice = None
            assert claimed_ids == unrelated_ids
            assert transport.calls <= 1
            if hold_after_probe_started:
                assert transport.calls == 1
        finally:
            transport.release_first.set()
            transport.release.set()
            if probe_notice is not None:
                probe_notice.cancel()
                await asyncio.gather(probe_notice, return_exceptions=True)
            await api_refresh.rollback()
            if tick is not None:
                await asyncio.wait_for(tick, timeout=STUDIO_LANE_REFRESH_SECONDS)
