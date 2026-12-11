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

from ge_core.harbor_runtime import (
    RuntimeRecord,
    _write_record,
    process_start_identity,
    runtime_state,
    signal_runtime,
    write_launch_intent,
)
from ge_core.ports.runner import RuntimeState


def test_fractional_intent_deadline_matches_authoritative_expiry(tmp_path, monkeypatch):
    """A rounded timestamp keeps its positive remainder until authority expires."""
    import math
    from types import SimpleNamespace

    import ge_core.harbor_runtime as harbor_runtime

    created = 1793979658.9094431
    boundary = created + 0.05
    now = [boundary]

    def clock():
        """Return the controlled timestamp at each expiry decision."""
        return now[0]

    def missing_owner(_pid):
        """Represent an exited launcher."""
        return None

    path = tmp_path / "runtime.json"
    harbor_runtime._publish_launch_intent(
        path, harbor_runtime.LaunchIntent(str(uuid4()), 999999, "dead", created)
    )
    monkeypatch.setattr(harbor_runtime, "time", SimpleNamespace(time=clock))
    monkeypatch.setattr(harbor_runtime, "process_start_identity", missing_owner)
    assert harbor_runtime.launch_intent_remaining(path, timeout_seconds=0.05) > 0
    assert (
        runtime_state(path, launch_intent_timeout_seconds=0.05) is RuntimeState.UNKNOWN
    )
    now[0] = math.nextafter(boundary, math.inf)
    assert harbor_runtime.launch_intent_remaining(path, timeout_seconds=0.05) == 0
    assert (
        runtime_state(path, launch_intent_timeout_seconds=0.05) is RuntimeState.INACTIVE
    )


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
    # The pid is written beside the file and renamed in, so the polled path never
    # exists empty (a read between create and write failed the gate on 2026-10-08).
    leader_code = (
        "import os, pathlib, subprocess, sys, time; "
        f"child=subprocess.Popen([sys.executable, '-c', {child_code!r}]); "
        f"pathlib.Path({str(child_pid_path) + '.part'!r}).write_text(str(child.pid)); "
        f"os.replace({str(child_pid_path) + '.part'!r}, {str(child_pid_path)!r}); "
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


def test_importing_harbor_runtime_defers_ports_runner() -> None:
    """`ge_core.harbor_runtime` stays lightweight so child startup skips `ports`."""
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import sys, ge_core.harbor_runtime; "
                "assert 'ge_core.ports.runner' not in sys.modules"
            ),
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
