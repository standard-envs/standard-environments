"""A live preview retires on its job row's own committed write, over a real LISTEN."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker

from ge_api.db.tables import JobSubmission, User
from ge_api.services.task_share_invalidation import TaskShareAuthorizationListener
from ge_api.services.worker_wakes import LIVE_CHANNEL, WorkerWakes
from ge_core.adapters.factory import build_services
from ge_core.config import Settings
from ge_core.live.watcher import TrialWatcher
from ge_core.ports.identity import Role
from ge_core.ports.runner import RunStatus
from ge_worker.service import JobService
from ge_worker.settings import WorkerSettings


class _RetireRecorder(TrialWatcher):
    """A watcher that records the output trees it was told to retire."""

    def __init__(self) -> None:
        """Start with nothing retired."""
        self.retired: list[Path] = []

    def watch_job(self, *args: Any, **kwargs: Any) -> Any:
        """Watch nothing."""
        return []

    def retire_job(self, output_dir) -> None:
        """Record the retirement."""
        self.retired.append(Path(output_dir))


async def test_a_job_rows_committed_write_retires_its_preview_over_a_real_listener(
    isolated_engine, tmp_path, monkeypatch
) -> None:
    """The row's own trigger wakes the parked wait; no notice is sent by hand."""
    from ge_worker import service as worker_service

    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    watcher = _RetireRecorder()
    worker = JobService(
        factory,
        build_services(Settings(data_dir=tmp_path / "data")),
        WorkerSettings(),
        trial_watcher=watcher,
    )
    async with factory() as seed:
        seed.add(User(user_id="dev-contributor", role=Role.CONTRIBUTOR))
        await seed.flush()
        job = await worker.submit(seed, {"jobs": []}, submitted_by="dev-contributor")
        job.status = RunStatus.RUNNING
        job.environment = "docker"
        job.output_dir = str(tmp_path / "out")
        await seed.commit()

    wakes = WorkerWakes()
    monkeypatch.setattr(worker_service, "worker_wakes", wakes)
    reads: list[bool] = []
    parked = asyncio.Event()
    read_row = worker._job_is_live

    async def spy(job_id):
        """Read the row as the worker does, noting when the wait has parked."""
        live = await read_row(job_id)
        reads.append(live)
        if live:
            parked.set()
        return live

    monkeypatch.setattr(worker, "_job_is_live", spy)
    listener = TaskShareAuthorizationListener(
        isolated_engine.url.render_as_string(hide_password=False),
        channels={LIVE_CHANNEL: wakes.receive},
        on_reconnect=(wakes.resync,),
        on_disconnect=(wakes.disconnect,),
    )
    await listener.start()
    assert listener.connected
    wakes.resync()
    try:
        worker._schedule_live_preview(job)
        wait = worker._preview_waits[job.job_id]
        await asyncio.wait_for(parked.wait(), timeout=10)
        async with factory.begin() as writer:
            await writer.execute(
                sa.update(JobSubmission)
                .where(JobSubmission.job_id == job.job_id)
                .values(status=RunStatus.FAILED)
            )
        await asyncio.wait({wait}, timeout=10)
        assert wait.done()
        await asyncio.wait_for(
            asyncio.gather(*worker._preview_tasks.values()), timeout=10
        )
    finally:
        await listener.close()

    assert reads == [True, False]
    assert watcher.retired == [Path(job.output_dir)]
