"""A local job's supervisor exit wakes its workflow; a starting host worker marks and
wakes supervisors that ended while no worker ran (U7, KTD7)."""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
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
from ge_core.adapters.local_runner import LocalHarborRunner
from ge_core.config import RunnerEnvironment, TemporalSettings
from ge_core.ports.runner import RunHandle, RunStatus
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
    service: Any = JobService.__new__(JobService)
    service._sessionmaker = async_sessionmaker(
        bind=session.bind,
        expire_on_commit=False,
        join_transaction_mode="create_savepoint",
    )
    service._settings = WorkerSettings(
        _env_file=None,
        serves=serves if serves is not None else ["host", "control"],  # type: ignore[arg-type]
    )
    # As `build_services` makes them: the default lane's runner is no row of `runners`.
    service._services = SimpleNamespace(
        settings=SimpleNamespace(
            deployment=DEPLOYMENT,
            runner=SimpleNamespace(environment=RunnerEnvironment.DOCKER),
        ),
        runner=runner,
        runners={},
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
