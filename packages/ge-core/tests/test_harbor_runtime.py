"""Security properties of durable Harbor process identity records."""

from __future__ import annotations

import contextlib
import os
import signal
import stat
import subprocess
import sys
import time
from pathlib import Path
from uuid import uuid4

import pytest

from ge_core.harbor_runtime import (
    RuntimeRecord,
    _write_record,
    claim_launch_intent,
    process_is_alive,
    process_start_identity,
    runtime_state,
    signal_runtime,
    write_launch_intent,
)
from ge_core.ports.runner import RunHandle, RunStatus, RuntimeState


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux /proc proof")
def test_unreaped_launch_owner_expires_without_reaping_its_identity(
    tmp_path: Path,
) -> None:
    from ge_core.adapters.local_runner import LocalHarborRunner

    runner = LocalHarborRunner(tmp_path / "work", harbor_bin="true")
    job_id = uuid4()
    job_dir = runner.job_dir(job_id)
    job_dir.mkdir(parents=True)
    path = job_dir / "runtime.json"
    secrets = job_dir / "secrets"
    secrets.mkdir(mode=0o700)
    (secrets / "agent.json").write_text("synthetic-credential")
    run_id = str(uuid4())
    child = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "from pathlib import Path; from ge_core.harbor_runtime import "
            "write_launch_intent; import sys; "
            "write_launch_intent(Path(sys.argv[1]), sys.argv[2])",
            str(path),
            run_id,
        ]
    )
    try:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            stat_text = Path(f"/proc/{child.pid}/stat").read_text()
            if stat_text[stat_text.rfind(")") + 2 :].split()[0] == "Z":
                break
            time.sleep(0.01)
        assert not process_is_alive(child.pid)
        # Group identity must still be available for any surviving descendants.
        assert process_start_identity(child.pid) is not None
        assert (
            runtime_state(path, launch_intent_timeout_seconds=0)
            is RuntimeState.INACTIVE
        )
        assert not claim_launch_intent(path, run_id)
        handle = RunHandle(
            job_id=job_id, status=RunStatus.RUNNING, external_ref=str(child.pid)
        )
        runner._write_handle(handle)
        assert runner._status_sync(handle).status is RunStatus.FAILED
        assert not secrets.exists()
    finally:
        try:
            child.wait(timeout=5)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait(timeout=5)


def test_launch_intent_is_owner_only_fsynced_unknown_state(
    tmp_path: Path,
) -> None:
    import ge_core.harbor_runtime as harbor_runtime

    runtime_path = tmp_path / "runtime.json"
    run_id = str(uuid4())

    assert hasattr(harbor_runtime, "write_launch_intent")
    harbor_runtime.write_launch_intent(runtime_path, run_id)

    assert stat.S_IMODE(runtime_path.stat().st_mode) == 0o600
    assert runtime_state(runtime_path) is RuntimeState.UNKNOWN
    assert run_id in runtime_path.read_text()


def test_staged_launch_publication_never_expires_to_inactive(tmp_path: Path) -> None:
    """A partial replacement is unprovable even after its owner has exited."""
    runtime_path = tmp_path / "runtime.json"
    run_id = str(uuid4())
    writer = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "from pathlib import Path; "
                "from ge_core.harbor_runtime import write_launch_intent; "
                f"write_launch_intent(Path({str(runtime_path)!r}), {run_id!r})"
            ),
        ],
        check=False,
    )
    assert writer.returncode == 0
    runtime_path.with_name(f".{runtime_path.name}.interrupted.tmp").write_text(
        "partial"
    )

    assert (
        runtime_state(runtime_path, launch_intent_timeout_seconds=0)
        is RuntimeState.UNKNOWN
    )


def test_valid_published_runtime_record_wins_over_orphaned_stage(
    tmp_path: Path, monkeypatch
) -> None:
    import ge_core.harbor_runtime as harbor_runtime

    runtime_path = tmp_path / "runtime.json"
    staged = runtime_path.with_name(f".{runtime_path.name}.orphan.tmp")
    run_id = str(uuid4())
    identity = "test-kernel-start-identity"
    monkeypatch.setattr(harbor_runtime, "process_start_identity", lambda _pid: identity)
    write_launch_intent(runtime_path, run_id)
    _write_record(
        runtime_path,
        RuntimeRecord(run_id=run_id, pid=4242, pgid=4242, start_identity=identity),
    )
    staged.write_text("interrupted later publication")
    monkeypatch.setattr(harbor_runtime.os, "killpg", lambda _pgid, _signal: None)

    assert runtime_state(runtime_path) is RuntimeState.ACTIVE


def test_group_with_exited_leader_remains_active_until_descendant_stops(
    tmp_path: Path,
) -> None:
    child_pid_path = tmp_path / "child.pid"
    release_leader = tmp_path / "release"
    child_code = "import time; time.sleep(60)"
    leader_code = (
        "import pathlib, subprocess, sys, time; "
        f"child=subprocess.Popen([sys.executable, '-c', {child_code!r}]); "
        f"pathlib.Path({str(child_pid_path)!r}).write_text(str(child.pid)); "
        f"release=pathlib.Path({str(release_leader)!r}); "
        "\nwhile not release.exists(): time.sleep(0.01)"
    )
    leader = subprocess.Popen(
        [sys.executable, "-c", leader_code],
        start_new_session=True,
    )
    runtime_path = tmp_path / "runtime.json"
    child_pid: int | None = None
    try:
        deadline = 500
        while not child_pid_path.exists() and deadline:
            deadline -= 1
            time.sleep(0.01)
        assert child_pid_path.exists()
        child_pid = int(child_pid_path.read_text())
        identity = process_start_identity(leader.pid)
        assert identity is not None
        run_id = str(uuid4())
        write_launch_intent(runtime_path, run_id)
        _write_record(
            runtime_path,
            RuntimeRecord(
                run_id=run_id,
                pid=leader.pid,
                pgid=leader.pid,
                start_identity=identity,
            ),
        )
        release_leader.write_text("exit")
        leader.wait(timeout=5)

        assert runtime_state(runtime_path) is RuntimeState.ACTIVE

        os.killpg(leader.pid, signal.SIGKILL)
        deadline = 500
        while runtime_state(runtime_path) is not RuntimeState.INACTIVE and deadline:
            deadline -= 1
            time.sleep(0.01)
        assert runtime_state(runtime_path) is RuntimeState.INACTIVE
    finally:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(leader.pid, signal.SIGKILL)
        if leader.poll() is None:
            leader.wait(timeout=5)
        if child_pid is not None:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.kill(child_pid, signal.SIGKILL)


def test_mismatched_start_identity_is_unknown_and_never_signalled(
    tmp_path: Path,
) -> None:
    process = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        start_new_session=True,
    )
    runtime_path = tmp_path / "runtime.json"
    try:
        identity = process_start_identity(process.pid)
        assert identity is not None
        run_id = str(uuid4())
        write_launch_intent(runtime_path, run_id)
        _write_record(
            runtime_path,
            RuntimeRecord(
                run_id=run_id,
                pid=process.pid,
                pgid=process.pid,
                start_identity=f"{identity}-reused",
            ),
        )

        assert stat.S_IMODE(runtime_path.stat().st_mode) == 0o600
        assert runtime_state(runtime_path) is RuntimeState.UNKNOWN
        assert signal_runtime(runtime_path, signal.SIGTERM) is False
        assert process.poll() is None
    finally:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(process.pid, signal.SIGKILL)
        process.wait(timeout=5)
