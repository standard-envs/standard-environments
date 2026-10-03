"""`pid_dead`: a live process is never reported dead, a zombie or a gone one is."""

from __future__ import annotations

import subprocess
from pathlib import Path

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
