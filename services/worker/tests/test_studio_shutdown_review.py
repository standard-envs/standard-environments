"""Worker shutdown interrupts an active Studio load without failing its queued run."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from uuid import uuid4

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_durability import FakeRunner
from test_studio_admission_load import _FakeResolver, _StudioServer, _UnusedStore
from test_studio_lane_admission import _endpoint, _job

from ge_api.db.tables import JobSubmission, User
from ge_api.db.tables import StudioLoadJob as StudioLoadJobRow
from ge_api.services.studio_control import progress
from ge_api.services.worker_wakes import worker_wakes
from ge_core.adapters.factory import build_services
from ge_core.config import Settings
from ge_core.ports.identity import Role
from ge_core.ports.runner import RunStatus
from ge_worker.service import JobService
from ge_worker.settings import WorkerSettings
from ge_worker.studio_admission import (
    _load_endpoint_for_load,
    studio_admission_for_tick,
)


async def test_shutdown_interruption_is_not_consumed_as_a_worker_load_failure(
    isolated_engine,
) -> None:
    """A fresh worker retries a cancelled request; its page shows interruption."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    alias = f"sh-{uuid4().hex[:8]}-shutdown"
    async with factory() as seed:
        seed.add(User(user_id="dev-contributor", role=Role.CONTRIBUTOR))
        await seed.flush()
        endpoint, model = await _endpoint(
            seed,
            {"contributor": "dev-contributor"},
            label="Studio interrupted by worker shutdown",
            alias=alias,
            parallel_slots=None,
            loaded=False,
        )
        pending = _job(status=RunStatus.PENDING, alias=alias)
        seed.add(pending)
        await seed.commit()
        endpoint_id, model_id, job_id = (
            endpoint.endpoint_id,
            model.model_id,
            pending.job_id,
        )

    settings = Settings(_env_file=None)
    secrets = _UnusedStore()
    services = replace(build_services(settings), runner=FakeRunner(), secrets=secrets)
    original = JobService(factory, services, WorkerSettings())
    restarted = JobService(factory, services, WorkerSettings())
    server = _StudioServer(model_id, alias)
    server.hang_load = asyncio.Event()
    worker_wakes.resync()

    async def admission_tick(service: JobService):
        """Commit real admission and its failure consumer under the worker's gate."""
        async with factory() as session:
            await session.execute(
                sa.text(
                    "SELECT pg_advisory_xact_lock(hashtext(current_database()), :key)"
                ),
                {"key": 0x474521},
            )
            result = await studio_admission_for_tick(
                session,
                store=secrets,
                settings=settings,
                resolver=_FakeResolver(),
                transport=server,
                sessionmaker=factory,
                load_jobs=service._studio_load_jobs,
            )
            await service._fail_studio_load_losses(
                session,
                result.load_failures,
                failure_claims=result.failure_claims,
            )
            await session.commit()
            return result

    try:
        initial = await admission_tick(original)
        assert initial.blocked_job_ids == [job_id]
        assert initial.load_failures == {}
        await asyncio.wait_for(server.load_started.wait(), timeout=5)
        original_task = original._studio_load_jobs[endpoint_id]
        async with factory() as reader:
            row = await reader.get(StudioLoadJobRow, endpoint_id)
            assert row is not None and row.state == "loading"
            assert row.started_by_worker is True
            first_request_id = row.load_request_id

        await asyncio.wait_for(original.close(), timeout=5)
        assert original_task.cancelled()
        assert original._studio_load_jobs == {}
        async with factory() as page:
            endpoint = await _load_endpoint_for_load(page, endpoint_id)
            assert endpoint is not None
            view = await progress(
                page,
                secrets,
                settings,
                _FakeResolver(),
                server,
                endpoint,
                alias,
            )
            interrupted_row = await page.get(StudioLoadJobRow, endpoint_id)
            assert interrupted_row is not None
            assert interrupted_row.failure_consumed_by_job_id is None
            assert view.job is not None
            assert view.job.load_request_id == first_request_id

        assert restarted._studio_load_jobs == {}
        server.load_started.clear()
        retried = await admission_tick(restarted)
        async with factory() as reader:
            queued = await reader.get(JobSubmission, job_id)
            current = await reader.get(StudioLoadJobRow, endpoint_id)
            assert queued is not None and current is not None
            queued_status = queued.status
            consumed_by = current.failure_consumed_by_job_id
            current_request_id = current.load_request_id

        assert retried.load_failures == {}, (
            "shutdown cancellation became a consumable load failure: "
            f"{retried.load_failures}; job={queued_status}; consumer={consumed_by}"
        )
        assert queued_status is RunStatus.PENDING
        assert consumed_by is None
        assert current_request_id != first_request_id
        assert job_id in retried.blocked_job_ids
        assert view.state == "failed" and view.job.interrupted is True
        assert "interrupted" in (view.job.error or "").lower()
        await asyncio.wait_for(server.load_started.wait(), timeout=5)
        assert len(server.load_bodies) == 2
        assert endpoint_id in restarted._studio_load_jobs
    finally:
        # A close that fails must not skip the other service or the listener teardown.
        try:
            await asyncio.wait_for(original.close(), timeout=5)
        finally:
            try:
                await asyncio.wait_for(restarted.close(), timeout=5)
            finally:
                worker_wakes.disconnect()
