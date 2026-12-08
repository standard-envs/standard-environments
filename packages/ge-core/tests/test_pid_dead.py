"""`pid_dead`: a live process is never reported dead, a zombie or a gone one is."""

from __future__ import annotations

import errno
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest
from process_support import pid_dead


async def test_a_live_process_is_not_dead_with_or_without_procfs(
    tmp_path: Path,
) -> None:
    """Review (gate-flake PR): without procfs (macOS) a live child must not pass."""
    child = subprocess.Popen(["sleep", "30"])
    try:
        assert not await pid_dead(child.pid, deadline=0.2)
        assert not await pid_dead(child.pid, deadline=0.2, proc=tmp_path / "noproc")
    finally:
        child.kill()
        child.wait()


@pytest.mark.skipif(not Path("/proc").is_dir(), reason="zombie state needs procfs")
async def test_an_unreaped_zombie_counts_as_dead() -> None:
    """An exited child nobody has waited for is a zombie: it no longer runs."""
    child = subprocess.Popen(["true"])
    try:
        assert await pid_dead(child.pid)
    finally:
        child.wait()


async def test_a_reaped_process_is_dead() -> None:
    """A process that is gone entirely is dead on any platform."""
    child = subprocess.Popen(["true"])
    child.wait()
    assert await pid_dead(child.pid, deadline=0.2)


async def test_a_process_reaped_while_its_stat_is_read_is_dead(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A reap that lands between `open` and `read` of `/proc/<pid>/stat` fails the
    read with ESRCH; that process is gone, and the race must not fail the caller."""
    child = subprocess.Popen(["sleep", "30"])
    stat = tmp_path / "proc" / str(child.pid) / "stat"
    stat.parent.mkdir(parents=True)
    stat.write_text(f"{child.pid} (sleep) S 1")
    real_read_text = Path.read_text

    def reaped_mid_read(path: Path, *args: Any, **kwargs: Any) -> str:
        """Fail the read of *stat* as the kernel does once its task is reaped."""
        if path == stat:
            raise ProcessLookupError(errno.ESRCH, os.strerror(errno.ESRCH))
        return real_read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", reaped_mid_read)
    try:
        assert await pid_dead(child.pid, deadline=0.2, proc=tmp_path / "proc")
    finally:
        child.kill()
        child.wait()
