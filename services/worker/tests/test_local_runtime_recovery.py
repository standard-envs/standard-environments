"""Worker recovery when a local supervisor dies beside Harbor or a launch intent."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import signal
import subprocess
import sys
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from ge_api.db import background
from ge_api.db.tables import JobSubmission
from ge_core.adapters import local_runner as local_runner_mod
from ge_core.adapters.factory import build_services
from ge_core.adapters.local_runner import LocalHarborRunner
from ge_core.config import Settings
from ge_core.ports.runner import JobSpec, RunHandle, RunStatus
from ge_worker.service import JobService
from ge_worker.settings import WorkerSettings

DEPLOYMENT = "local-test"


def _running() -> JobSubmission:
    """A running docker row owned by this deployment's workflow."""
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


def _engine_service(
    engine: AsyncEngine,
    runner: LocalHarborRunner,
    data_dir: Path,
) -> tuple[async_sessionmaker[AsyncSession], JobService]:
    """Build a `JobService` over an isolated engine pool."""
    factory = async_sessionmaker(engine, expire_on_commit=False)
    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        data_dir=data_dir,
        deployment_name=DEPLOYMENT,
    )
    services = replace(build_services(settings), runner=runner)
    return factory, JobService(
        factory,
        services,
        WorkerSettings(_env_file=None, serves=["host", "control"]),  # type: ignore[call-arg]
    )


def _fifo_harbor_script(tmp_path: Path) -> tuple[Path, Path, Path]:
    """Write a stub Harbor script gated by two FIFOs (zero polling in test or child)."""
    started_fifo = tmp_path / f"harbor-{uuid4().hex}.started"
    release_fifo = tmp_path / f"harbor-{uuid4().hex}.release"
    os.mkfifo(started_fifo)
    os.mkfifo(release_fifo)
    script = tmp_path / f"fifo-harbor-{uuid4().hex}"
    script.write_text(
        f"#!{sys.executable}\n"
        "import os, pathlib\n"
        f"pathlib.Path({str(started_fifo)!r}).write_text(f'{{os.getpid()}}\\n')\n"
        f"pathlib.Path({str(release_fifo)!r}).read_text()\n"
    )
    script.chmod(0o755)
    return script, started_fifo, release_fifo


async def test_a_sigkilled_supervisor_with_live_runtime_wakes_and_fails_on_exit(
    isolated_engine: AsyncEngine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """SIGKILLing the supervisor wakes `poll_once` once (keeping the job RUNNING with
    `due_at=None`), then Harbor's exit wakes and fails the job."""
    monkeypatch.setattr(background, "FIRST_RETRY_WAIT", 0.02)
    script, started_fifo, release_fifo = _fifo_harbor_script(tmp_path)
    runner = LocalHarborRunner(tmp_path / "runs", harbor_bin=str(script))
    factory, service = _engine_service(isolated_engine, runner, tmp_path / "data")
    row = _running()
    async with factory.begin() as setup:
        setup.add(row)

    wakes: asyncio.Queue[list[UUID]] = asyncio.Queue()

    async def wake(ids: list[UUID]) -> int:
        """Queue each exit-driven wake."""
        wakes.put_nowait(list(ids))
        return len(ids)

    service.watch_supervisors(asyncio.get_running_loop(), wake)
    spec = JobSpec(
        job_id=row.job_id,
        harbor_job_config={"agents": [{"name": "nop"}], "tasks": [{"path": "t"}]},
    )
    handle = await runner.submit(spec)
    assert handle.external_ref is not None
    supervisor_pid = int(handle.external_ref)
    async with factory.begin() as setup:
        stored = await setup.get_one(JobSubmission, row.job_id)
        stored.external_ref = handle.external_ref
        stored.output_dir = str(handle.output_dir) if handle.output_dir else None
    harbor_pid: int | None = None
    try:
        harbor_pid = int((await asyncio.to_thread(started_fifo.read_text)).strip())
        os.killpg(os.getpgid(supervisor_pid), signal.SIGKILL)
        first_wake = await asyncio.wait_for(wakes.get(), timeout=2)
        assert first_wake == [row.job_id]

        async with factory.begin() as clear:
            await clear.execute(
                sa.update(JobSubmission)
                .where(JobSubmission.job_id == row.job_id)
                .values(look_at=None)
            )
        assert await service.poll_once(row.job_id, "run-1", arm=True) is True
        async with factory() as check:
            persisted = await check.get_one(JobSubmission, row.job_id)
        assert persisted.status is RunStatus.RUNNING
        assert persisted.due_at is None

        await asyncio.to_thread(release_fifo.write_text, "go\n")
        second_wake = await asyncio.wait_for(wakes.get(), timeout=2)
        assert second_wake == [row.job_id]
        if await service.poll_once(row.job_id, "run-1", arm=True):
            assert await asyncio.wait_for(wakes.get(), timeout=2) == [row.job_id]
            assert await service.poll_once(row.job_id, "run-1", arm=True) is False
        await service.terminalize(row.job_id, "run-1")
        async with factory() as check:
            finished = await check.get_one(JobSubmission, row.job_id)
        assert finished.status is RunStatus.FAILED
    finally:
        with contextlib.suppress(OSError):
            fd = os.open(release_fifo, os.O_WRONLY | os.O_NONBLOCK)
            os.close(fd)
        if harbor_pid is not None:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(os.getpgid(harbor_pid), signal.SIGKILL)
        with contextlib.suppress(ProcessLookupError, ChildProcessError):
            os.killpg(os.getpgid(supervisor_pid), signal.SIGKILL)
        await background.stop_beside()


async def test_a_restarted_worker_adopts_a_runtime_whose_supervisor_already_died(
    isolated_engine: AsyncEngine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A starting host worker that finds a dead supervisor beside a live Harbor runtime
    adopts the runtime process and wakes when Harbor exits."""
    from ge_worker.service import wake_exited_beside

    monkeypatch.setattr(background, "FIRST_RETRY_WAIT", 0.02)
    script, started_fifo, release_fifo = _fifo_harbor_script(tmp_path)
    first_runner = LocalHarborRunner(tmp_path / "runs", harbor_bin=str(script))
    reaped = asyncio.Event()
    loop = asyncio.get_running_loop()

    def mark_reaped(_jid: UUID) -> None:
        """Signal on the test loop once the first runner reaps its supervisor."""
        loop.call_soon_threadsafe(reaped.set)

    first_runner.on_supervisor_exit = mark_reaped
    restarted_runner = LocalHarborRunner(tmp_path / "runs", harbor_bin=str(script))
    factory, service = _engine_service(
        isolated_engine, restarted_runner, tmp_path / "data"
    )
    row = _running()
    async with factory.begin() as setup:
        setup.add(row)
    spec = JobSpec(
        job_id=row.job_id,
        harbor_job_config={"agents": [{"name": "nop"}], "tasks": [{"path": "t"}]},
    )
    handle = await first_runner.submit(spec)
    assert handle.external_ref is not None
    supervisor_pid = int(handle.external_ref)
    async with factory.begin() as setup:
        stored = await setup.get_one(JobSubmission, row.job_id)
        stored.external_ref = handle.external_ref
        stored.output_dir = str(handle.output_dir) if handle.output_dir else None
    async with factory.begin() as clear:
        await clear.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id == row.job_id)
            .values(look_at=None)
        )

    real_mark = service.mark_exited_supervisors
    started = asyncio.Event()

    async def observe_start() -> list[UUID]:
        """Signal once the restarted worker finishes its startup adoption pass."""
        result = await real_mark()
        started.set()
        return result

    monkeypatch.setattr(service, "mark_exited_supervisors", observe_start)
    wakes: asyncio.Queue[list[UUID]] = asyncio.Queue()

    async def wake(ids: list[UUID]) -> int:
        """Queue wakes delivered to the restarted worker."""
        wakes.put_nowait(list(ids))
        return len(ids)

    harbor_pid: int | None = None
    try:
        harbor_pid = int((await asyncio.to_thread(started_fifo.read_text)).strip())
        os.killpg(os.getpgid(supervisor_pid), signal.SIGKILL)
        await asyncio.wait_for(reaped.wait(), timeout=2)

        service.watch_supervisors(loop, wake)
        wake_exited_beside(service, wake)
        await asyncio.wait_for(started.wait(), timeout=2)
        assert wakes.empty()
        async with factory() as check:
            assert (await check.get_one(JobSubmission, row.job_id)).look_at is None

        await asyncio.to_thread(release_fifo.write_text, "go\n")
        woken = await asyncio.wait_for(wakes.get(), timeout=2)
        assert woken == [row.job_id]
        if await service.poll_once(row.job_id, "run-1", arm=True):
            assert await asyncio.wait_for(wakes.get(), timeout=2) == [row.job_id]
            assert await service.poll_once(row.job_id, "run-1", arm=True) is False
        await service.terminalize(row.job_id, "run-1")
        async with factory() as check:
            finished = await check.get_one(JobSubmission, row.job_id)
        assert finished.status is RunStatus.FAILED
    finally:
        with contextlib.suppress(OSError):
            fd = os.open(release_fifo, os.O_WRONLY | os.O_NONBLOCK)
            os.close(fd)
        if harbor_pid is not None:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(os.getpgid(harbor_pid), signal.SIGKILL)
        await background.stop_beside()


async def test_a_zombie_only_runtime_group_terminalizes_on_poll_once_without_retry_loop(
    isolated_engine: AsyncEngine, tmp_path: Path
) -> None:
    """A dead supervisor's zombie-only (`Z`) runtime group ends `poll_once` at once
    without arming `retry_beside` or waiting for the zombie's parent to reap it."""
    runner = LocalHarborRunner(tmp_path / "runs")
    factory, service = _engine_service(isolated_engine, runner, tmp_path / "data")
    row = _running()
    gone = subprocess.Popen(["true"])
    gone.wait()
    row.external_ref = str(gone.pid)
    async with factory.begin() as setup:
        setup.add(row)

    job_dir = runner.job_dir(row.job_id)
    job_dir.mkdir(parents=True)
    runner._write_handle(
        RunHandle(
            job_id=row.job_id, status=RunStatus.RUNNING, external_ref=str(gone.pid)
        )
    )
    runtime_path = job_dir / "runtime.json"
    holder_code = (
        "import os, sys\n"
        "from ge_core.harbor_runtime import process_start_identity\n"
        "r, w = os.pipe()\n"
        "pid = os.fork()\n"
        "if pid == 0:\n"
        "    os.close(r)\n"
        "    os.setsid()\n"
        "    ident = process_start_identity(os.getpid())\n"
        "    os.write(w, f'{os.getpid()}\\t{ident}\\n'.encode())\n"
        "    os.close(w)\n"
        "    os._exit(0)\n"
        "os.close(w)\n"
        "sys.stdout.write(os.read(r, 512).decode())\n"
        "sys.stdout.flush()\n"
        "os.close(r)\n"
        "sys.stdin.read()\n"
        "os.waitpid(pid, 0)\n"
    )
    holder = subprocess.Popen(
        [sys.executable, "-c", holder_code],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    wakes: list[UUID] = []

    async def wake(ids: list[UUID]) -> int:
        """Record any unexpected wake."""
        wakes.extend(ids)
        return len(ids)

    try:
        assert holder.stdout is not None
        zombie_line = (await asyncio.to_thread(holder.stdout.readline)).strip()
        zombie_pid_str, zombie_ident = zombie_line.split("\t", 1)
        zombie_pid = int(zombie_pid_str)
        armed = local_runner_mod._arm_pid_exit_wait(zombie_pid)
        if armed is not None:
            wait_exit, close_wait = armed
            try:
                await asyncio.to_thread(wait_exit)
            finally:
                close_wait()

        runtime_path.write_text(
            json.dumps(
                {
                    "run_id": str(uuid4()),
                    "pid": zombie_pid,
                    "pgid": zombie_pid,
                    "start_identity": zombie_ident,
                }
            )
        )
        os.chmod(runtime_path, 0o600)

        service.watch_supervisors(asyncio.get_running_loop(), wake)
        assert await service.poll_once(row.job_id, "run-1", arm=True) is False
        assert background._retries == {}
        assert wakes == []
        await service.terminalize(row.job_id, "run-1")
        async with factory() as check:
            finished = await check.get_one(JobSubmission, row.job_id)
        assert finished.status is RunStatus.FAILED
    finally:
        if holder.stdin is not None and not holder.stdin.closed:
            holder.stdin.close()
        if holder.poll() is None:
            holder.kill()
        holder.wait(timeout=5)
        await background.stop_beside()


async def test_a_dead_owner_launch_intent_sets_a_one_shot_expiry_deadline(
    isolated_engine: AsyncEngine, tmp_path: Path
) -> None:
    """An unclaimed launch intent whose owner died sets its one-shot expiry in
    `row.due_at` instead of stranding `due_at=None`."""
    runner = LocalHarborRunner(tmp_path / "runs", launch_intent_timeout_seconds=12.0)
    factory, service = _engine_service(isolated_engine, runner, tmp_path / "data")
    row = _running()
    gone = subprocess.Popen(["true"])
    gone.wait()
    row.external_ref = str(gone.pid)
    async with factory.begin() as setup:
        setup.add(row)

    job_dir = runner.job_dir(row.job_id)
    job_dir.mkdir(parents=True)
    runner._write_handle(
        RunHandle(
            job_id=row.job_id, status=RunStatus.RUNNING, external_ref=str(gone.pid)
        )
    )
    runtime_path = job_dir / "runtime.json"
    writer = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "from pathlib import Path\n"
            "from uuid import uuid4\n"
            "from ge_core.harbor_runtime import write_launch_intent\n"
            f"write_launch_intent(Path({str(runtime_path)!r}), str(uuid4()))\n",
        ],
        start_new_session=True,
    )
    await asyncio.to_thread(writer.wait, 5)
    assert writer.returncode == 0

    staged = job_dir / ".runtime.json.handoff.tmp"
    staged.write_text("partial")
    assert await service.poll_once(row.job_id, "run-1", arm=True) is True
    async with factory() as check:
        staged_persisted = await check.get_one(JobSubmission, row.job_id)
    assert staged_persisted.status is RunStatus.RUNNING
    assert staged_persisted.due_at is None
    staged.unlink()

    assert await service.poll_once(row.job_id, "run-1", arm=True) is True
    async with factory() as check:
        persisted = await check.get_one(JobSubmission, row.job_id)
    assert persisted.status is RunStatus.RUNNING
    assert persisted.due_at is not None
    remaining = (persisted.due_at - datetime.now(UTC)).total_seconds()
    assert 0 < remaining <= 12.5
