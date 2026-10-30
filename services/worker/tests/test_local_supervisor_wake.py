"""A local job's supervisor exit wakes its workflow; after a restart the reconcile
finds the exit-code file instead (U7, KTD7)."""

from __future__ import annotations

import asyncio
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.tables import JobSubmission
from ge_core.adapters.local_runner import LocalHarborRunner
from ge_core.ports.runner import RunHandle, RunStatus
from ge_worker.service import JobService

DEPLOYMENT = "local-test"


def _service(session: AsyncSession, runner: LocalHarborRunner) -> Any:
    """The real service methods over the test's savepoint-bound connection."""
    service: Any = JobService.__new__(JobService)
    service._sessionmaker = async_sessionmaker(
        bind=session.bind,
        expire_on_commit=False,
        join_transaction_mode="create_savepoint",
    )
    service._services = SimpleNamespace(
        settings=SimpleNamespace(deployment=DEPLOYMENT),
        runners={"docker": runner},
        kind_runners={},
    )
    return service


def _running() -> JobSubmission:
    """A running docker row this deployment's workflow owns."""
    return JobSubmission(
        job_id=uuid4(),
        kind="harbor_run",
        status=RunStatus.RUNNING,
        environment="docker",
        harbor_job_config={"n_attempts": 1, "agents": [{"name": "nop"}]},
        max_attempts=3,
        deployment=DEPLOYMENT,
        workflow_run_id="run-1",
    )


async def _look_at(session: AsyncSession, job_id: UUID) -> Any:
    """The row's committed `look_at`."""
    row = await session.get(JobSubmission, job_id, populate_existing=True)
    assert row is not None
    return row.look_at


async def test_the_reconcile_wakes_only_rows_whose_supervisor_exited(
    session: AsyncSession, tmp_path: Path
) -> None:
    runner = LocalHarborRunner(tmp_path / "runs")
    ended, running = _running(), _running()
    session.add_all([ended, running])
    await session.flush()
    runner.job_dir(ended.job_id).mkdir(parents=True)
    (runner.job_dir(ended.job_id) / "exit_code").write_text("0\n")

    assert await _service(session, runner).mark_exited_supervisors() == [ended.job_id]
    assert await _look_at(session, ended.job_id) is not None
    assert await _look_at(session, running.job_id) is None


async def test_the_reconcile_wakes_a_row_whose_supervisor_died_with_no_exit_code(
    session: AsyncSession, tmp_path: Path
) -> None:
    """A kill leaves no exit-code file and a restart loses the waiter, so only the dead
    pid says so; the look then fails the job as `_status_sync` always has."""
    runner = LocalHarborRunner(tmp_path / "runs")
    died, alive = _running(), _running()
    session.add_all([died, alive])
    await session.flush()
    gone = subprocess.Popen(["true"])
    gone.wait()
    for row, pid in ((died, gone.pid), (alive, os.getpid())):
        runner.job_dir(row.job_id).mkdir(parents=True)
        runner._write_handle(
            RunHandle(
                job_id=row.job_id, status=RunStatus.RUNNING, external_ref=str(pid)
            )
        )

    assert await _service(session, runner).mark_exited_supervisors() == [died.job_id]
    assert await _look_at(session, alive.job_id) is None


async def test_a_watched_supervisor_exit_marks_its_row_due(
    session: AsyncSession, tmp_path: Path
) -> None:
    runner = LocalHarborRunner(tmp_path / "runs")
    row = _running()
    session.add(row)
    await session.flush()
    service = _service(session, runner)
    service.watch_supervisors(asyncio.get_running_loop())
    assert runner.on_supervisor_exit is not None
    await asyncio.to_thread(runner.on_supervisor_exit, row.job_id)
    for _ in range(100):
        if await _look_at(session, row.job_id) is not None:
            break
        await asyncio.sleep(0.02)
    assert await _look_at(session, row.job_id) is not None
