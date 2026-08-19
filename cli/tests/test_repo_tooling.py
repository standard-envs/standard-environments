"""Regression tests for repository-local developer tooling."""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import time
from pathlib import Path

import pytest


def test_pre_push_lock_rejects_overlap_and_recovers_stale_owner(tmp_path: Path):
    """The OS-backed clone lock must not strand future pushes after a crash."""
    source = Path(__file__).parents[2] / ".githooks" / "pre-push"
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    hook_dir = repo / ".githooks"
    hook_dir.mkdir()
    hook = hook_dir / "pre-push"
    shutil.copy2(source, hook)

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake_make = bin_dir / "make"
    fake_make.write_text(
        '#!/bin/sh\n[ -z "${GIT_DIR:-}${GIT_WORK_TREE:-}" ] || exit 99\nexit 0\n',
        encoding="utf-8",
    )
    fake_make.chmod(0o755)
    env = os.environ | {
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "PLAYWRIGHT_PORT": "32123",
        "GIT_DIR": str(repo / ".git"),
        "GIT_WORK_TREE": str(repo),
    }
    lock_file = repo / ".git" / "ge-prepush.lock"

    if shutil.which("flock"):
        import fcntl

        with lock_file.open("w") as owner:
            fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
            overlapping = subprocess.run(
                [str(hook)], cwd=repo, env=env, capture_output=True, text=True
            )
    else:
        subprocess.run(
            ["shlock", "-p", str(os.getpid()), "-f", str(lock_file)], check=True
        )
        overlapping = subprocess.run(
            [str(hook)], cwd=repo, env=env, capture_output=True, text=True
        )
        lock_file.unlink()

    assert overlapping.returncode == 1
    assert "another full verification gate is already running" in (overlapping.stderr)

    # flock ignores stale file contents and the kernel releases the lock when
    # its owner closes. shlock detects that this impossible PID is no longer
    # alive and atomically replaces the stale record.
    lock_file.write_text("999999999\n", encoding="ascii")
    if not shutil.which("flock"):
        # shlock intentionally gives a newly-created lock one second to finish
        # publishing its PID before it will classify that PID as stale.
        time.sleep(1.1)

    recovered = subprocess.run(
        [str(hook)], cwd=repo, env=env, capture_output=True, text=True, timeout=5
    )
    assert recovered.returncode == 0, recovered.stderr


@pytest.mark.skipif(
    shutil.which("shlock") is None or shutil.which("flock") is not None,
    reason="exercises the BSD/macOS shlock backend",
)
def test_pre_push_shlock_follows_the_running_gate_after_hook_crash(tmp_path: Path):
    """A killed hook shell must not make its surviving gate look stale."""
    source = Path(__file__).parents[2] / ".githooks" / "pre-push"
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    hook_dir = repo / ".githooks"
    hook_dir.mkdir()
    hook = hook_dir / "pre-push"
    shutil.copy2(source, hook)

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake_make = bin_dir / "make"
    fake_make.write_text(
        "#!/bin/sh\n"
        '[ -z "${GIT_DIR:-}${GIT_WORK_TREE:-}" ] || exit 99\n'
        'if [ -n "${GE_GATE_PID_FILE:-}" ]; then\n'
        '  printf \'%s\\n\' "$$" >"$GE_GATE_PID_FILE"\n'
        '  while [ ! -e "$GE_GATE_STOP_FILE" ]; do sleep 0.05; done\n'
        "fi\n",
        encoding="utf-8",
    )
    fake_make.chmod(0o755)
    pid_file = tmp_path / "gate.pid"
    stop_file = tmp_path / "gate.stop"
    env = os.environ | {
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "PLAYWRIGHT_PORT": "32123",
        "GE_GATE_PID_FILE": str(pid_file),
        "GE_GATE_STOP_FILE": str(stop_file),
        "GIT_DIR": str(repo / ".git"),
        "GIT_WORK_TREE": str(repo),
    }
    lock_file = repo / ".git" / "ge-prepush.lock"

    owner = subprocess.Popen(
        [str(hook)], cwd=repo, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE
    )
    gate_pid = None
    try:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not pid_file.exists():
            time.sleep(0.02)
        assert pid_file.exists(), "fake gate did not start"
        gate_pid = int(pid_file.read_text(encoding="ascii").strip())
        assert int(lock_file.read_text(encoding="ascii").strip()) == gate_pid

        owner.send_signal(signal.SIGKILL)
        owner.wait(timeout=5)
        overlapping = subprocess.run(
            [str(hook)], cwd=repo, env=env, capture_output=True, text=True, timeout=5
        )
        assert overlapping.returncode == 1
        assert "another full verification gate is already running" in overlapping.stderr

        stop_file.touch()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            try:
                os.kill(gate_pid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.02)
        else:
            raise AssertionError("fake gate did not stop")

        time.sleep(1.1)
        recovered = subprocess.run(
            [str(hook)],
            cwd=repo,
            env=os.environ
            | {
                "PATH": f"{bin_dir}:{os.environ['PATH']}",
                "PLAYWRIGHT_PORT": "32123",
            },
            capture_output=True,
            text=True,
            timeout=5,
        )
        assert recovered.returncode == 0, recovered.stderr
    finally:
        stop_file.touch(exist_ok=True)
        if owner.poll() is None:
            owner.kill()
            owner.wait(timeout=5)
