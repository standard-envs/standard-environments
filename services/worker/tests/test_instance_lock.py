"""One process per exclusive queue per work dir (2026-09-14: two workers raced
every job; the host and control queues are what may not be shared)."""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
import time
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from ge_core.config import TemporalSettings
from ge_worker import main as worker_main
from ge_worker.instance_lock import (
    WorkerAlreadyRunning,
    acquire_instance_locks,
    lock_path,
)
from ge_worker.schema_gate import DatabaseSchemaMismatch, WorkerFailFast


def test_a_second_process_on_the_same_queue_is_refused_with_the_holder_pid(
    tmp_path: Path,
) -> None:
    first = acquire_instance_locks(tmp_path, ["ge-runs-local-beast", "ge-runs-control"])
    try:
        with pytest.raises(WorkerAlreadyRunning) as refused:
            acquire_instance_locks(tmp_path, ["ge-runs-local-beast"])
        assert refused.value.queue == "ge-runs-local-beast"
        assert refused.value.holder_pid == os.getpid()
        assert refused.value.path == lock_path(tmp_path, "ge-runs-local-beast")
        assert str(os.getpid()) in str(refused.value)
    finally:
        first.release()


def test_disjoint_queues_share_a_work_dir(tmp_path: Path) -> None:
    first = acquire_instance_locks(tmp_path, ["ge-runs-local-beast"])
    try:
        second = acquire_instance_locks(tmp_path, ["ge-runs-control"])
        second.release()
    finally:
        first.release()


def test_a_refused_worker_holds_none_of_its_queues(tmp_path: Path) -> None:
    """All or nothing: a partial hold would block the pool that does run."""
    first = acquire_instance_locks(tmp_path, ["ge-runs-control"])
    try:
        with pytest.raises(WorkerAlreadyRunning):
            acquire_instance_locks(tmp_path, ["ge-runs-local-beast", "ge-runs-control"])
        # The host queue was taken then given back; a third worker may have it.
        third = acquire_instance_locks(tmp_path, ["ge-runs-local-beast"])
        third.release()
    finally:
        first.release()


def test_release_lets_the_next_worker_in(tmp_path: Path) -> None:
    first = acquire_instance_locks(tmp_path, ["ge-runs-local-beast"])
    first.release()
    second = acquire_instance_locks(tmp_path, ["ge-runs-local-beast"])
    second.release()


def test_the_lock_is_held_across_real_processes(tmp_path: Path) -> None:
    """The production shape: `mise run worker` started twice in two terminals."""
    holder = subprocess.Popen(
        [
            sys.executable,
            "-c",
            textwrap.dedent(
                f"""
                import sys, time
                from ge_worker.instance_lock import acquire_instance_locks
                acquire_instance_locks({str(tmp_path)!r}, ["ge-runs-local-beast"])
                print("held", flush=True)
                time.sleep(30)
                """
            ),
        ],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout is not None
        assert holder.stdout.readline().strip() == "held"
        with pytest.raises(WorkerAlreadyRunning) as refused:
            acquire_instance_locks(tmp_path, ["ge-runs-local-beast"])
        assert refused.value.holder_pid == holder.pid
    finally:
        holder.kill()
        holder.wait()
    # The kernel drops the lock with the process; no stale-lock cleanup step.
    deadline = time.monotonic() + 5
    while True:
        try:
            acquire_instance_locks(tmp_path, ["ge-runs-local-beast"]).release()
            break
        except WorkerAlreadyRunning:  # pragma: no cover - only on a slow reap
            if time.monotonic() > deadline:
                raise
            time.sleep(0.05)


async def test_worker_refuses_before_the_schema_gate(monkeypatch, tmp_path) -> None:
    events: list[str] = []

    def refuse_lock(work_dir, kinds):
        events.append("lock")
        raise WorkerAlreadyRunning(
            "ge-runs-control", lock_path(work_dir, "ge-runs-control"), 4242
        )

    async def check_schema(_sessionmaker) -> None:  # pragma: no cover - must not run
        events.append("schema")

    monkeypatch.setattr(
        worker_main,
        "get_settings",
        lambda: SimpleNamespace(
            runner_work_dir=tmp_path,
            temporal=TemporalSettings(),
            job_temporal=TemporalSettings().for_deployment("prod"),
        ),
    )
    monkeypatch.setattr(worker_main, "acquire_instance_locks", refuse_lock)
    monkeypatch.setattr(worker_main, "assert_database_schema_current", check_schema)

    with pytest.raises(WorkerAlreadyRunning):
        await worker_main.run()

    assert events == ["lock"]


async def test_a_schema_refusal_releases_the_lock(monkeypatch, tmp_path) -> None:
    released: list[str] = []

    def take_lock(work_dir, kinds):
        return SimpleNamespace(release=lambda: released.append("released"))

    async def refuse_schema(_sessionmaker) -> None:
        raise DatabaseSchemaMismatch(("136a1b2c3d4e",))

    monkeypatch.setattr(
        worker_main,
        "get_settings",
        lambda: SimpleNamespace(
            runner_work_dir=tmp_path,
            temporal=TemporalSettings(),
            job_temporal=TemporalSettings().for_deployment("prod"),
        ),
    )
    monkeypatch.setattr(worker_main, "acquire_instance_locks", take_lock)
    monkeypatch.setattr(worker_main, "get_sessionmaker", lambda *_: object())
    monkeypatch.setattr(worker_main, "assert_database_schema_current", refuse_schema)

    with pytest.raises(DatabaseSchemaMismatch):
        await worker_main.run()

    assert released == ["released"]


async def test_the_worker_pool_can_grow_to_one_connection_per_vm(
    monkeypatch, tmp_path
) -> None:
    """Each running VM's poll holds two connections: its job row and its handle."""
    from ge_api.settings import ApiSettings
    from ge_worker.settings import WorkerSettings

    sized: list[ApiSettings] = []

    class Stop(Exception):
        pass

    def sessionmaker(settings):
        sized.append(settings)
        raise Stop

    monkeypatch.setattr(
        worker_main,
        "get_settings",
        lambda: SimpleNamespace(
            runner_work_dir=tmp_path,
            temporal=TemporalSettings(),
            job_temporal=TemporalSettings().for_deployment("prod"),
        ),
    )
    monkeypatch.setattr(
        worker_main,
        "acquire_instance_locks",
        lambda *_: SimpleNamespace(release=lambda: None),
    )
    monkeypatch.setattr(
        worker_main, "get_api_settings", lambda: ApiSettings(database_max_overflow=5)
    )
    monkeypatch.setattr(worker_main, "get_sessionmaker", sessionmaker)

    with pytest.raises(Stop):
        await worker_main.run()

    assert sized[0].database_max_overflow == 2 * WorkerSettings().max_concurrent_vms


async def test_an_empty_kind_list_is_refused_before_any_lock(
    monkeypatch, tmp_path
) -> None:
    from ge_worker.settings import WorkerSettings

    monkeypatch.setattr(
        worker_main, "get_worker_settings", lambda: WorkerSettings(kinds=[])
    )
    with pytest.raises(WorkerFailFast, match="GE_WORKER_KINDS is empty"):
        await worker_main.run()
    assert not (tmp_path / ".worker-locks").exists()


def test_only_the_host_queue_is_locked(tmp_path: Path) -> None:
    """The control queue's one-per-deployment rule is the database lease alone, so
    only the host queue, whose output trees live on this disk, takes a file lock."""
    from ge_worker.settings import WorkerSettings

    temporal = TemporalSettings(local_task_queue="ge-runs-local-beast")
    queues = worker_main.served_queues(WorkerSettings(), temporal, tmp_path)
    assert queues == {
        "shared": "ge-runs",
        "host": "ge-runs-local-beast",
        "control": "ge-runs-control",
        "imports": "ge-repo-imports",
        "scores": "ge-scores",
        "finish": "ge-finish",
    }
    assert worker_main.locked_queues(queues) == ["ge-runs-local-beast"]
    assert worker_main.served_queues(
        WorkerSettings(serves=["shared"]), temporal, tmp_path
    ) == {"shared": "ge-runs"}


def test_a_worker_that_serves_no_host_scope_writes_nothing(tmp_path: Path) -> None:
    """The hosted control plane serves shared, control and imports, never host: it
    makes no host queue marker and no lock folder, so it needs no work dir at all."""
    from ge_worker.settings import WorkerSettings

    work_dir = tmp_path / "never-created"
    settings = WorkerSettings(serves=["shared", "control", "imports"])
    temporal = TemporalSettings()

    queues = worker_main.served_queues(settings, temporal, work_dir)
    locks = acquire_instance_locks(work_dir, worker_main.locked_queues(queues))

    assert queues == {
        "shared": "ge-runs",
        "control": "ge-runs-control",
        "imports": "ge-repo-imports",
    }
    assert worker_main.host_queue_for(settings, temporal, work_dir) is None
    assert locks.paths == {}
    assert not work_dir.exists()


async def test_the_hosted_worker_starts_without_touching_its_work_dir(
    monkeypatch, tmp_path
) -> None:
    """`run` with production's `serves` reaches the database without making the work
    dir, a queue marker or a lock folder: the control lease is its only exclusion."""
    from ge_worker.settings import WorkerSettings

    class Stop(Exception):
        """Raised where the worker first reaches the database, to end the run there."""

    def sessionmaker(_settings):
        """Stand in for the database connection and stop the worker at that point."""
        raise Stop

    work_dir = tmp_path / "never-created"
    monkeypatch.setattr(
        worker_main,
        "get_worker_settings",
        lambda: WorkerSettings(serves=["shared", "control"]),
    )
    monkeypatch.setattr(
        worker_main,
        "get_settings",
        lambda: SimpleNamespace(
            runner_work_dir=work_dir,
            temporal=TemporalSettings(),
            job_temporal=TemporalSettings().for_deployment("prod"),
        ),
    )
    monkeypatch.setattr(worker_main, "get_sessionmaker", sessionmaker)

    with pytest.raises(Stop):
        await worker_main.run()

    assert not work_dir.exists()


def test_a_worker_that_serves_the_host_scope_keeps_its_marker_and_lock(
    tmp_path: Path,
) -> None:
    """A laptop or build-box worker still names its host queue from the work dir and
    refuses a second process on it."""
    from ge_worker.settings import WorkerSettings

    settings = WorkerSettings(serves=["host"])
    temporal = TemporalSettings()

    host_queue = worker_main.host_queue_for(settings, temporal, tmp_path)
    queues = worker_main.served_queues(settings, temporal, tmp_path)
    held = acquire_instance_locks(tmp_path, worker_main.locked_queues(queues))

    assert host_queue is not None and queues == {"host": host_queue}
    assert (tmp_path / ".host-queue-id").is_file()
    with pytest.raises(WorkerAlreadyRunning):
        acquire_instance_locks(tmp_path, worker_main.locked_queues(queues))
    held.release()


@pytest.mark.parametrize("scope", ["control", "host"])
def test_a_stop_lets_in_flight_steps_finish_for_one_heartbeat(
    monkeypatch, scope: str
) -> None:
    """A launch or build cancelled mid-step is recovered with its attempt spent."""
    from datetime import timedelta

    from ge_core.config import TemporalSettings as Temporal
    from ge_worker.activities import JobActivities
    from ge_worker.settings import WorkerSettings

    built: list[dict] = []

    def worker(client, **kwargs):
        built.append(kwargs)

    monkeypatch.setattr(worker_main, "Worker", worker)
    settings = WorkerSettings(activity_heartbeat_seconds=45)
    activities = JobActivities(object(), object(), Temporal(), host_queue="q")  # type: ignore[arg-type]

    worker_main._worker(object(), scope, "q", activities, settings)  # type: ignore[arg-type]

    assert built[0]["graceful_shutdown_timeout"] == timedelta(seconds=45)


async def test_every_running_vms_poll_gets_its_handle_connection(
    isolated_engine,
) -> None:
    """Review (layer 4): a poll holds its job connection while the handle store
    takes a second, so the pool fits two per VM even with the base slots busy."""
    import asyncio

    import sqlalchemy as sa
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from ge_api.services.runner_handles import PostgresHandleStore
    from ge_api.settings import ApiSettings
    from ge_worker.settings import WorkerSettings

    vms = 3
    sized = worker_main.database_settings(
        WorkerSettings(max_concurrent_vms=vms),
        ApiSettings(database_pool_size=2, database_max_overflow=0),
    )
    engine = create_async_engine(
        isolated_engine.url,
        pool_size=sized.database_pool_size,
        max_overflow=sized.database_max_overflow,
        pool_timeout=3,
    )
    sessions = async_sessionmaker(engine)
    store = PostgresHandleStore(sessions)
    polled = asyncio.Event()

    async def other_work() -> None:
        """Another activity holding a pooled connection until the polls finish."""
        async with sessions() as session:
            await session.execute(sa.text("select 1"))
            await polled.wait()

    async def poll() -> None:
        """One VM's poll: hold the job connection, then read the handle."""
        async with sessions() as session:
            await session.execute(sa.text("select 1"))
            await store.load(uuid4())

    try:
        others = [asyncio.create_task(other_work()) for _ in range(2)]
        await asyncio.sleep(0.2)
        await asyncio.gather(*(poll() for _ in range(vms)))
        polled.set()
        await asyncio.gather(*others)
    finally:
        polled.set()
        await engine.dispose()


def test_the_import_queue_is_named_per_deployment() -> None:
    """Two stacks on one namespace never take each other's imports (TM-29)."""
    temporal = TemporalSettings().for_deployment("dev")

    assert temporal.import_task_queue == "ge-repo-imports.dev"


def test_imports_get_their_own_capped_worker(monkeypatch) -> None:
    """Imports poll their own queue with their own slots, so they never take the
    control worker's; control keeps them registered so a run in flight drains."""
    from ge_worker.settings import WorkerSettings
    from ge_worker.workflows.repo_import import RepoImportWorkflow

    built: dict[str, dict] = {}
    monkeypatch.setattr(
        worker_main,
        "Worker",
        lambda client, **kw: built.setdefault(kw["task_queue"], kw),
    )

    class NoJobs:
        """`JobActivities` with no activities, enough to build a worker."""

        def all(self) -> list:
            """No job or control activities."""
            return []

    def read_folder() -> None:
        """Stands in for an import activity."""

    settings = WorkerSettings(max_concurrent_imports=7)
    for scope, queue in (("control", "c"), ("imports", "i")):
        worker_main._worker(None, scope, queue, NoJobs(), settings, [read_folder])

    assert built["i"]["workflows"] == [RepoImportWorkflow]
    assert built["i"]["activities"] == [read_folder]
    assert built["i"]["max_concurrent_activities"] == 7
    assert RepoImportWorkflow in built["c"]["workflows"]
    assert read_folder in built["c"]["activities"]


@pytest.mark.parametrize(
    "queue",
    ["run_task_queue", "control_task_queue", "local_task_queue", "dataset_task_queue"],
)
def test_the_import_queue_never_shares_another_queue(queue) -> None:
    """Imports sharing a queue would take that worker's slots again (TM-29)."""
    with pytest.raises(ValueError, match="import_task_queue"):
        TemporalSettings(**{queue: "same", "import_task_queue": "same"})


@pytest.mark.parametrize(
    "queue",
    [
        "run_task_queue",
        "control_task_queue",
        "local_task_queue",
        "dataset_task_queue",
        "import_task_queue",
    ],
)
def test_the_score_queue_never_shares_another_queue(queue) -> None:
    """A worker sharing the score queue would receive work it cannot run."""
    with pytest.raises(ValueError, match="score_task_queue"):
        TemporalSettings(**{queue: "same", "score_task_queue": "same"})


@pytest.mark.parametrize(
    "queue",
    [
        "run_task_queue",
        "control_task_queue",
        "local_task_queue",
        "dataset_task_queue",
        "import_task_queue",
        "score_task_queue",
    ],
)
def test_the_finish_queue_never_shares_another_queue(queue) -> None:
    """Sharing it would put finishing back beside the workflows it left."""
    with pytest.raises(ValueError, match="finish_task_queue"):
        TemporalSettings(**{queue: "same", "finish_task_queue": "same"})


def test_a_deployment_suffix_cannot_merge_the_import_queue() -> None:
    """The suffixed names are checked too: the dataset queue takes no suffix."""
    settings = TemporalSettings(dataset_task_queue="ge-repo-imports.prod")
    with pytest.raises(ValueError, match="import_task_queue"):
        settings.for_deployment("prod")
