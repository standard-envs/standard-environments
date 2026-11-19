"""A local job's supervisor exit wakes its workflow; a starting host worker marks and
wakes supervisors that ended while no worker ran (U7, KTD7)."""

from __future__ import annotations

import asyncio
import contextlib
import errno
import json
import os
import signal
import subprocess
import sys
import threading
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from ge_api.db import background
from ge_api.db.tables import JobSubmission
from ge_core.adapters.factory import build_services
from ge_core.adapters.local_runner import LocalHarborRunner
from ge_core.config import RunnerEnvironment, Settings, TemporalSettings
from ge_core.ports.runner import JobSpec, RunHandle, RunStatus
from ge_worker.activities import JobActivities
from ge_worker.service import JobService
from ge_worker.settings import WorkerSettings

DEPLOYMENT = "local-test"


def _service(
    session: AsyncSession,
    runner: LocalHarborRunner,
    *,
    serves: list[str] | None = None,
) -> Any:
    """The real service methods over the test's savepoint-bound connection."""
    service = WorkerSettings(
        _env_file=None,  # type: ignore[call-arg]
        serves=serves if serves is not None else ["host", "control"],  # type: ignore[arg-type]
    )
    instance: Any = JobService.__new__(JobService)
    instance._sessionmaker = async_sessionmaker(
        bind=session.bind,
        expire_on_commit=False,
        join_transaction_mode="create_savepoint",
    )
    instance._settings = service
    # As `build_services` makes them: the default lane's runner is no row of `runners`.
    instance._services = SimpleNamespace(
        settings=SimpleNamespace(
            deployment=DEPLOYMENT,
            runner=SimpleNamespace(environment=RunnerEnvironment.DOCKER),
        ),
        runner=runner,
        runners={},
        kind_runners={},
    )
    return instance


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


async def test_the_sweep_wakes_only_rows_whose_supervisor_exited(
    session: AsyncSession, tmp_path: Path
) -> None:
    """Only the row with an exit-code file gets a look."""
    runner = LocalHarborRunner(tmp_path / "runs")
    ended, running = _running(), _running()
    session.add_all([ended, running])
    await session.flush()
    runner.job_dir(ended.job_id).mkdir(parents=True)
    (runner.job_dir(ended.job_id) / "exit_code").write_text("0\n")

    assert await _service(session, runner).mark_exited_supervisors() == [ended.job_id]
    assert await _look_at(session, ended.job_id) is not None
    assert await _look_at(session, running.job_id) is None


async def test_the_sweep_wakes_a_row_whose_supervisor_died_with_no_exit_code(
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


async def test_the_sweep_leaves_a_row_waiting_on_its_own_due_time(
    session: AsyncSession, tmp_path: Path
) -> None:
    """A terminalize retry arms `due_at`: a wake each sweep would undo its backoff."""
    runner = LocalHarborRunner(tmp_path / "runs")
    row = _running()
    row.due_at = datetime.now(UTC) + timedelta(minutes=5)
    session.add(row)
    await session.flush()
    runner.job_dir(row.job_id).mkdir(parents=True)
    (runner.job_dir(row.job_id) / "exit_code").write_text("0\n")

    assert await _service(session, runner).mark_exited_supervisors() == []
    assert await _look_at(session, row.job_id) is None


async def test_a_watched_supervisor_exit_wakes_its_job_at_once(
    session: AsyncSession, tmp_path: Path
) -> None:
    """The look alone waits for the next dispatcher pass, up to 30 s per job: the exit
    signals the workflow itself, as a provider event does."""
    runner = LocalHarborRunner(tmp_path / "runs")
    row = _running()
    session.add(row)
    await session.flush()
    woken: list[UUID] = []
    done = asyncio.Event()

    async def wake(ids: list[UUID]) -> int:
        """Check the look is committed before the signal, then record it."""
        assert await _look_at(session, ids[0]) is not None
        woken.extend(ids)
        done.set()
        return len(ids)

    _service(session, runner).watch_supervisors(asyncio.get_running_loop(), wake)
    assert runner.on_supervisor_exit is not None
    await asyncio.to_thread(runner.on_supervisor_exit, row.job_id)
    await asyncio.wait_for(done.wait(), timeout=2)
    assert woken == [row.job_id]


async def test_a_failed_wake_leaves_the_look_for_the_dispatcher(
    session: AsyncSession, tmp_path: Path
) -> None:
    """Temporal being away must not lose the exit: the row still says look."""
    runner = LocalHarborRunner(tmp_path / "runs")
    row = _running()
    session.add(row)
    await session.flush()
    called = asyncio.Event()

    async def wake(ids: list[UUID]) -> int:
        """Stand in for Temporal being unreachable."""
        called.set()
        raise ConnectionError("temporal is down")

    _service(session, runner).watch_supervisors(asyncio.get_running_loop(), wake)
    assert runner.on_supervisor_exit is not None
    await asyncio.to_thread(runner.on_supervisor_exit, row.job_id)
    await asyncio.wait_for(called.wait(), timeout=2)
    await asyncio.sleep(0)
    assert await _look_at(session, row.job_id) is not None


async def test_a_worker_without_host_scope_issues_no_supervisor_queries_in_sweep(
    session: AsyncSession,
    engine: AsyncEngine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Production constructs a default `LocalHarborRunner` while serving no `host`
    queue: neither `mark_exited_supervisors` nor the sweep queries local rows."""
    runner = LocalHarborRunner(tmp_path / "runs")
    ended = _running()
    session.add(ended)
    await session.flush()
    runner.job_dir(ended.job_id).mkdir(parents=True)
    (runner.job_dir(ended.job_id) / "exit_code").write_text("0\n")

    service = _service(session, runner, serves=["shared", "control", "imports"])
    statements: list[str] = []

    def record(_conn: Any, _cursor: Any, statement: str, *_rest: Any) -> None:
        """Record non-savepoint SQL statements issued on this engine."""
        if not statement.lstrip().upper().startswith(("SAVEPOINT", "RELEASE")):
            statements.append(statement)

    sa.event.listen(engine.sync_engine, "before_cursor_execute", record)
    try:
        assert await service.mark_exited_supervisors() == []
        assert statements == []

        service.mark_revoked_runs = AsyncMock(return_value=([], []))
        service.held_heads = AsyncMock(return_value=[])
        activities = JobActivities(
            service, AsyncMock(), TemporalSettings(), host_queue=None
        )
        monkeypatch.setattr(activities, "wake_deleted_rows", AsyncMock(return_value=0))
        assert await activities.sweep_batch_status() == 0
        assert statements == []
    finally:
        sa.event.remove(engine.sync_engine, "before_cursor_execute", record)
    service.watch_supervisors(asyncio.get_running_loop(), AsyncMock(return_value=0))
    assert runner.on_supervisor_exit is None
    assert await _look_at(session, ended.job_id) is None


async def test_sweep_batch_status_never_checks_local_supervisors_even_on_host_worker(
    session: AsyncSession, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Local supervisor recovery runs at worker start, never on the 10-second row."""
    runner = LocalHarborRunner(tmp_path / "runs")
    ended = _running()
    session.add(ended)
    await session.flush()
    runner.job_dir(ended.job_id).mkdir(parents=True)
    (runner.job_dir(ended.job_id) / "exit_code").write_text("0\n")

    service = _service(session, runner, serves=["host", "control"])
    service.mark_revoked_runs = AsyncMock(return_value=([], []))
    service.held_heads = AsyncMock(return_value=[])
    activities = JobActivities(
        service, AsyncMock(), TemporalSettings(), host_queue="ge-runs-local-test"
    )
    monkeypatch.setattr(activities, "wake_deleted_rows", AsyncMock(return_value=0))

    assert await activities.sweep_batch_status() == 0
    assert await _look_at(session, ended.job_id) is None


async def test_wake_exited_beside_marks_and_wakes_at_start_and_retries_a_failed_pass(
    session: AsyncSession, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A starting host worker marks and wakes exited supervisors once, retrying if its
    initial database pass fails."""
    from ge_worker.service import wake_exited_beside

    monkeypatch.setattr(background, "FIRST_RETRY_WAIT", 0.01)
    runner = LocalHarborRunner(tmp_path / "runs")
    ended = _running()
    session.add(ended)
    await session.flush()
    runner.job_dir(ended.job_id).mkdir(parents=True)
    (runner.job_dir(ended.job_id) / "exit_code").write_text("0\n")

    service = _service(session, runner, serves=["host", "control"])
    real_mark = service.mark_exited_supervisors
    attempts = 0

    async def flaky_mark() -> list[UUID]:
        """Fail once before delegating to the real supervisor check."""
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise ConnectionError("database briefly unreachable")
        return await real_mark()

    service.mark_exited_supervisors = flaky_mark
    woken: list[UUID] = []
    done = asyncio.Event()

    async def wake(ids: list[UUID]) -> int:
        """Record woken job ids once their look is committed."""
        assert await _look_at(session, ids[0]) is not None
        woken.extend(ids)
        done.set()
        return len(ids)

    try:
        wake_exited_beside(service, wake)
        await asyncio.wait_for(done.wait(), timeout=2)
    finally:
        await background.stop_beside()
    assert attempts == 2
    assert woken == [ended.job_id]


async def test_a_failed_mark_looks_retries_until_committed_and_woken(
    session: AsyncSession, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With `exited` out of the 10-second sweep, a supervisor exit whose `mark_looks`
    write fails retries on failure-only backoff instead of losing the exit."""
    monkeypatch.setattr(background, "FIRST_RETRY_WAIT", 0.01)
    runner = LocalHarborRunner(tmp_path / "runs")
    row = _running()
    session.add(row)
    await session.flush()

    service = _service(session, runner, serves=["host", "control"])
    real_sessions = service._sessionmaker
    writes = 0

    def flaky_sessions() -> Any:
        """Fail the first session checkout, then succeed."""
        nonlocal writes
        writes += 1
        if writes == 1:
            raise ConnectionError("transient database outage")
        return real_sessions()

    service._sessionmaker = flaky_sessions
    woken: list[UUID] = []
    done = asyncio.Event()

    async def wake(ids: list[UUID]) -> int:
        """Record woken job ids once the retry commits `look_at`."""
        service._sessionmaker = real_sessions
        assert await _look_at(session, ids[0]) is not None
        woken.extend(ids)
        done.set()
        return len(ids)

    try:
        service.watch_supervisors(asyncio.get_running_loop(), wake)
        assert runner.on_supervisor_exit is not None
        await asyncio.to_thread(runner.on_supervisor_exit, row.job_id)
        await asyncio.wait_for(done.wait(), timeout=2)
    finally:
        await background.stop_beside()
    assert writes >= 2
    assert woken == [row.job_id]


async def test_a_supervisor_alive_at_worker_start_wakes_its_job_when_it_later_exits(
    session: AsyncSession, tmp_path: Path
) -> None:
    """A detached supervisor alive across a host-worker restart gets an OS exit waiter
    in the start pass and wakes its job on exit, with no second start or sweep."""
    from ge_worker.service import wake_exited_beside

    runner = LocalHarborRunner(tmp_path / "runs")
    row = _running()
    session.add(row)
    await session.flush()
    proc = subprocess.Popen(
        [sys.executable, "-c", "import sys; sys.stdin.read()"],
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    runner.job_dir(row.job_id).mkdir(parents=True)
    runner._write_handle(
        RunHandle(
            job_id=row.job_id, status=RunStatus.RUNNING, external_ref=str(proc.pid)
        )
    )

    service = _service(session, runner, serves=["host", "control"])
    real_mark = service.mark_exited_supervisors
    start_finished = asyncio.Event()

    async def observe_start() -> list[UUID]:
        """Signal once the startup pass has inspected the live supervisor."""
        result = await real_mark()
        start_finished.set()
        return result

    service.mark_exited_supervisors = observe_start
    woken: list[UUID] = []
    done = asyncio.Event()

    async def wake(ids: list[UUID]) -> int:
        """Verify `look_at` committed before waking, then record the job id."""
        assert await _look_at(session, ids[0]) is not None
        woken.extend(ids)
        done.set()
        return len(ids)

    try:
        service.watch_supervisors(asyncio.get_running_loop(), wake)
        wake_exited_beside(service, wake)
        await asyncio.wait_for(start_finished.wait(), timeout=2)
        assert woken == []
        assert await _look_at(session, row.job_id) is None

        assert proc.stdin is not None
        proc.stdin.close()
        await asyncio.wait_for(done.wait(), timeout=2)
    finally:
        if proc.stdin is not None and not proc.stdin.closed:
            proc.stdin.close()
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=5)
        await background.stop_beside()
    assert woken == [row.job_id]
    assert await _look_at(session, row.job_id) is not None


async def test_an_exit_right_after_the_dead_pid_check_wakes_from_the_prearmed_waiter(
    session: AsyncSession, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Because `adopt_or_exited` arms the kernel exit subscription before `exited`, a
    supervisor that dies right after `exited` returns False still wakes its job."""
    runner = LocalHarborRunner(tmp_path / "runs")
    row = _running()
    session.add(row)
    await session.flush()
    proc = subprocess.Popen(
        [sys.executable, "-c", "import sys; sys.stdin.read()"],
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    runner.job_dir(row.job_id).mkdir(parents=True)
    runner._write_handle(
        RunHandle(
            job_id=row.job_id, status=RunStatus.RUNNING, external_ref=str(proc.pid)
        )
    )

    real_exited = runner.exited

    def exit_after_check(job_id: UUID) -> bool:
        """Observe the pid alive, then terminate it before the waiter thread runs."""
        already_dead = real_exited(job_id)
        assert not already_dead
        assert proc.stdin is not None
        proc.stdin.close()
        proc.wait(timeout=5)
        return False

    monkeypatch.setattr(runner, "exited", exit_after_check)
    service = _service(session, runner, serves=["host", "control"])
    woken: list[UUID] = []
    done = asyncio.Event()

    async def wake(ids: list[UUID]) -> int:
        """Record the wake triggered by the pre-armed kernel exit event."""
        assert await _look_at(session, ids[0]) is not None
        woken.extend(ids)
        done.set()
        return len(ids)

    try:
        service.watch_supervisors(asyncio.get_running_loop(), wake)
        assert await service.mark_exited_supervisors() == []
        await asyncio.wait_for(done.wait(), timeout=2)
    finally:
        if proc.stdin is not None and not proc.stdin.closed:
            proc.stdin.close()
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=5)
        await background.stop_beside()
    assert woken == [row.job_id]


def _engine_service(
    engine: AsyncEngine,
    runner: LocalHarborRunner,
    data_dir: Path,
) -> tuple[async_sessionmaker[AsyncSession], JobService]:
    """Build a complete `JobService` over an isolated engine pool."""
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


async def test_live_supervisors_with_look_at_or_due_at_at_start_still_wake_on_exit(
    isolated_engine: AsyncEngine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Defect A: running local rows that carry `look_at` or `due_at` at worker start
    still adopt exit waiters (without overwriting `due_at`) and wake when they exit."""
    from ge_worker.service import wake_exited_beside

    runner = LocalHarborRunner(tmp_path / "runs")
    factory, service = _engine_service(isolated_engine, runner, tmp_path / "data")
    with_look, with_due = _running(), _running()
    due_time = datetime.now(UTC) + timedelta(minutes=5)
    with_look.look_at = datetime.now(UTC)
    with_due.due_at = due_time
    async with factory.begin() as setup:
        setup.add_all([with_look, with_due])

    procs = [
        subprocess.Popen(
            [sys.executable, "-c", "import sys; sys.stdin.read()"],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        for _ in range(2)
    ]
    for row, proc in zip((with_look, with_due), procs, strict=True):
        runner.job_dir(row.job_id).mkdir(parents=True)
        runner._write_handle(
            RunHandle(
                job_id=row.job_id, status=RunStatus.RUNNING, external_ref=str(proc.pid)
            )
        )

    real_mark = service.mark_exited_supervisors
    started = asyncio.Event()

    async def observe_start() -> list[UUID]:
        """Record completion of the initial adoption pass."""
        result = await real_mark()
        started.set()
        return result

    monkeypatch.setattr(service, "mark_exited_supervisors", observe_start)
    woken: set[UUID] = set()
    both_woken = asyncio.Event()

    async def wake(ids: list[UUID]) -> int:
        """Record each woken job id once both have exited."""
        woken.update(ids)
        if {with_look.job_id, with_due.job_id} <= woken:
            both_woken.set()
        return len(ids)

    try:
        service.watch_supervisors(asyncio.get_running_loop(), wake)
        wake_exited_beside(service, wake)
        await asyncio.wait_for(started.wait(), timeout=2)
        async with factory() as check:
            refreshed_due = await check.get_one(JobSubmission, with_due.job_id)
        assert refreshed_due.due_at == due_time
        async with factory.begin() as clear:
            await clear.execute(
                sa.update(JobSubmission)
                .where(JobSubmission.job_id.in_([with_look.job_id, with_due.job_id]))
                .values(look_at=None, due_at=None)
            )
        for proc in procs:
            assert proc.stdin is not None
            proc.stdin.close()
        await asyncio.wait_for(both_woken.wait(), timeout=2)
    finally:
        for proc in procs:
            if proc.stdin is not None and not proc.stdin.closed:
                proc.stdin.close()
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=5)
        await background.stop_beside()
    async with factory() as check:
        assert (await check.get_one(JobSubmission, with_look.job_id)).look_at is not (
            None
        )
        assert (await check.get_one(JobSubmission, with_due.job_id)).look_at is not None


async def test_a_sigkilled_supervisor_with_live_runtime_wakes_and_fails_on_exit(
    isolated_engine: AsyncEngine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Defect B (live): SIGKILLing the supervisor wakes `poll_once` once (keeping the
    job RUNNING with `due_at=None`), then Harbor's exit wakes and fails the job."""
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
    """Defect B (restart): a starting host worker that finds a dead supervisor beside a
    live Harbor runtime adopts the runtime process and wakes when Harbor exits."""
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


async def test_a_zombie_only_runtime_group_does_not_spin_and_recovers_via_retry_beside(
    isolated_engine: AsyncEngine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Condition 1: a dead supervisor's zombie-only runtime group arms no immediate
    waiter (zero spin) and `retry_beside` wakes the row once the zombie is reaped."""
    monkeypatch.setattr(background, "FIRST_RETRY_WAIT", 0.05)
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
    run_id = str(uuid4())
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
    done = asyncio.Event()

    async def wake(ids: list[UUID]) -> int:
        """Record wakes delivered once the zombie group disappears."""
        wakes.extend(ids)
        done.set()
        return len(ids)

    try:
        assert holder.stdout is not None
        zombie_line = (await asyncio.to_thread(holder.stdout.readline)).strip()
        zombie_pid_str, zombie_ident = zombie_line.split("\t", 1)
        zombie_pid = int(zombie_pid_str)
        runtime_path.write_text(
            json.dumps(
                {
                    "run_id": run_id,
                    "pid": zombie_pid,
                    "pgid": zombie_pid,
                    "start_identity": zombie_ident,
                }
            )
        )
        os.chmod(runtime_path, 0o600)

        service.watch_supervisors(asyncio.get_running_loop(), wake)
        assert await service.poll_once(row.job_id, "run-1", arm=True) is True
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(done.wait(), timeout=0.12)
        assert wakes == []

        assert holder.stdin is not None
        holder.stdin.close()
        await asyncio.to_thread(holder.wait, 5)
        await asyncio.wait_for(done.wait(), timeout=2)
        assert wakes == [row.job_id]
        assert await service.poll_once(row.job_id, "run-1", arm=False) is False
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
    """Defect B (launch intent): an unclaimed launch intent whose owner died sets its
    one-shot expiry in `row.due_at` instead of stranding `due_at=None`."""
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

    assert await service.poll_once(row.job_id, "run-1", arm=True) is True
    async with factory() as check:
        persisted = await check.get_one(JobSubmission, row.job_id)
    assert persisted.status is RunStatus.RUNNING
    assert persisted.due_at is not None
    remaining = (persisted.due_at - datetime.now(UTC)).total_seconds()
    assert 0 < remaining <= 12.5


async def test_a_row_failing_to_arm_still_marks_and_wakes_other_exited_rows_and_retries(
    session: AsyncSession, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Defect C: one row raising `OSError` in `adopt_or_exited` does not prevent marking
    and waking exited siblings, and `retry_beside` retries the failed row."""
    from ge_worker.service import wake_exited_beside

    monkeypatch.setattr(background, "FIRST_RETRY_WAIT", 0.02)
    runner = LocalHarborRunner(tmp_path / "runs")
    broken, ended = _running(), _running()
    session.add_all([broken, ended])
    await session.flush()
    for row in (broken, ended):
        runner.job_dir(row.job_id).mkdir(parents=True)
        (runner.job_dir(row.job_id) / "exit_code").write_text("0\n")

    real_adopt = runner.adopt_or_exited
    failed_once = False

    def flaky_adopt(job_id: UUID) -> bool:
        """Raise `EMFILE` once for `broken`, letting `ended` succeed."""
        nonlocal failed_once
        if job_id == broken.job_id and not failed_once:
            failed_once = True
            raise OSError(errno.EMFILE, "too many open files")
        return real_adopt(job_id)

    monkeypatch.setattr(runner, "adopt_or_exited", flaky_adopt)
    service = _service(session, runner, serves=["host", "control"])
    woken_batches: list[list[UUID]] = []
    both = asyncio.Event()

    async def wake(ids: list[UUID]) -> int:
        """Record each woken batch until both `ended` and retried `broken` arrive."""
        woken_batches.append(list(ids))
        flat = {jid for batch in woken_batches for jid in batch}
        if {broken.job_id, ended.job_id} <= flat:
            both.set()
        return len(ids)

    try:
        service.watch_supervisors(asyncio.get_running_loop(), wake)
        wake_exited_beside(service, wake)
        await asyncio.wait_for(both.wait(), timeout=2)
    finally:
        await background.stop_beside()
    assert woken_batches[0] == [ended.job_id]
    assert broken.job_id in woken_batches[1]


async def test_dead_supervisor_with_no_exit_code_and_callback_marks_and_wakes(
    session: AsyncSession, tmp_path: Path
) -> None:
    """Defect D: with `on_supervisor_exit` installed, a dead supervisor without an
    `exit_code` file hits `armed is None` in `adopt_or_exited` and wakes at startup."""
    from ge_worker.service import wake_exited_beside

    runner = LocalHarborRunner(tmp_path / "runs")
    died = _running()
    session.add(died)
    await session.flush()
    gone = subprocess.Popen(["true"])
    gone.wait()
    runner.job_dir(died.job_id).mkdir(parents=True)
    runner._write_handle(
        RunHandle(
            job_id=died.job_id, status=RunStatus.RUNNING, external_ref=str(gone.pid)
        )
    )

    service = _service(session, runner, serves=["host", "control"])
    woken: list[UUID] = []
    done = asyncio.Event()

    async def wake(ids: list[UUID]) -> int:
        """Record the startup wake for the disappeared supervisor."""
        assert await _look_at(session, ids[0]) is not None
        woken.extend(ids)
        done.set()
        return len(ids)

    try:
        service.watch_supervisors(asyncio.get_running_loop(), wake)
        assert runner.on_supervisor_exit is not None
        wake_exited_beside(service, wake)
        await asyncio.wait_for(done.wait(), timeout=2)
    finally:
        await background.stop_beside()
    assert woken == [died.job_id]


async def test_mark_exited_supervisors_adopts_off_loop_with_no_open_transaction(
    isolated_engine: AsyncEngine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`mark_exited_supervisors` closes its read transaction before calling
    `adopt_or_exited` on a worker thread, then commits `look_at` in a short session."""
    runner = LocalHarborRunner(tmp_path / "runs")
    factory, service = _engine_service(isolated_engine, runner, tmp_path / "data")
    ended = _running()
    async with factory.begin() as setup:
        setup.add(ended)
    async with factory.begin() as clear:
        await clear.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id == ended.job_id)
            .values(look_at=None)
        )
    runner.job_dir(ended.job_id).mkdir(parents=True)
    (runner.job_dir(ended.job_id) / "exit_code").write_text("0\n")

    open_txns = 0

    def on_begin(_conn: Any) -> None:
        """Count active SQLAlchemy transactions on the service engine."""
        nonlocal open_txns
        open_txns += 1

    def on_end(_conn: Any) -> None:
        """Decrement active SQLAlchemy transactions on commit or rollback."""
        nonlocal open_txns
        open_txns -= 1

    sa.event.listen(isolated_engine.sync_engine, "begin", on_begin)
    sa.event.listen(isolated_engine.sync_engine, "commit", on_end)
    sa.event.listen(isolated_engine.sync_engine, "rollback", on_end)
    loop_thread = threading.current_thread()
    real_adopt = runner.adopt_or_exited
    observed: list[tuple[bool, int]] = []

    def inspect_adopt(job_id: UUID) -> bool:
        """Record whether adoption ran on the event-loop thread or inside a txn."""
        observed.append((threading.current_thread() is loop_thread, open_txns))
        return real_adopt(job_id)

    monkeypatch.setattr(runner, "adopt_or_exited", inspect_adopt)
    try:
        assert await service.mark_exited_supervisors() == [ended.job_id]
    finally:
        sa.event.remove(isolated_engine.sync_engine, "begin", on_begin)
        sa.event.remove(isolated_engine.sync_engine, "commit", on_end)
        sa.event.remove(isolated_engine.sync_engine, "rollback", on_end)
    assert observed == [(False, 0)]
    async with factory() as check:
        assert (await check.get_one(JobSubmission, ended.job_id)).look_at is not None
