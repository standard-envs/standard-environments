"""One worker per kind per work dir (2026-09-14: two workers raced every job)."""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from ge_worker import main as worker_main
from ge_worker.instance_lock import (
    WorkerAlreadyRunning,
    acquire_instance_locks,
    lock_path,
)
from ge_worker.schema_gate import DatabaseSchemaMismatch, WorkerFailFast


def test_a_second_worker_on_the_same_kind_is_refused_with_the_holder_pid(
    tmp_path: Path,
) -> None:
    first = acquire_instance_locks(tmp_path, ["harbor_run", "trial_analyze"])
    try:
        with pytest.raises(WorkerAlreadyRunning) as refused:
            acquire_instance_locks(tmp_path, ["harbor_run"])
        assert refused.value.kind == "harbor_run"
        assert refused.value.holder_pid == os.getpid()
        assert refused.value.path == lock_path(tmp_path, "harbor_run")
        assert str(os.getpid()) in str(refused.value)
    finally:
        first.release()


def test_disjoint_kind_pools_share_a_work_dir(tmp_path: Path) -> None:
    first = acquire_instance_locks(tmp_path, ["harbor_run"])
    try:
        second = acquire_instance_locks(tmp_path, ["image_build"])
        second.release()
    finally:
        first.release()


def test_a_refused_worker_holds_none_of_its_kinds(tmp_path: Path) -> None:
    """All or nothing: a partial hold would block the pool that does run."""
    first = acquire_instance_locks(tmp_path, ["validity_gate"])
    try:
        with pytest.raises(WorkerAlreadyRunning):
            acquire_instance_locks(tmp_path, ["harbor_run", "validity_gate"])
        # `harbor_run` was taken then given back; a third worker may have it.
        third = acquire_instance_locks(tmp_path, ["harbor_run"])
        third.release()
    finally:
        first.release()


def test_release_lets_the_next_worker_in(tmp_path: Path) -> None:
    first = acquire_instance_locks(tmp_path, ["harbor_run"])
    first.release()
    second = acquire_instance_locks(tmp_path, ["harbor_run"])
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
                acquire_instance_locks({str(tmp_path)!r}, ["harbor_run"])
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
            acquire_instance_locks(tmp_path, ["harbor_run"])
        assert refused.value.holder_pid == holder.pid
    finally:
        holder.kill()
        holder.wait()
    # The kernel drops the lock with the process; no stale-lock cleanup step.
    deadline = time.monotonic() + 5
    while True:
        try:
            acquire_instance_locks(tmp_path, ["harbor_run"]).release()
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
            "harbor_run", lock_path(work_dir, "harbor_run"), 4242
        )

    async def check_schema(_sessionmaker) -> None:  # pragma: no cover - must not run
        events.append("schema")

    monkeypatch.setattr(
        worker_main, "get_settings", lambda: SimpleNamespace(runner_work_dir=tmp_path)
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
        worker_main, "get_settings", lambda: SimpleNamespace(runner_work_dir=tmp_path)
    )
    monkeypatch.setattr(worker_main, "acquire_instance_locks", take_lock)
    monkeypatch.setattr(worker_main, "assert_database_schema_current", refuse_schema)

    with pytest.raises(DatabaseSchemaMismatch):
        await worker_main.run()

    assert released == ["released"]


def test_an_empty_kind_list_is_refused(tmp_path: Path) -> None:
    """`store.adopt_running` treats no kinds as no filter: it must not run unlocked."""
    with pytest.raises(WorkerFailFast, match="GE_WORKER_KINDS is empty"):
        acquire_instance_locks(tmp_path, [])
    assert not (tmp_path / ".worker-locks").exists()
