"""Wait for a killed process to be gone, for tests that assert a kill landed."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path


async def pid_dead(
    pid: int, *, deadline: float = 5.0, proc: Path = Path("/proc")
) -> bool:
    """True once `pid` is gone or a zombie: SIGKILL lands asynchronously and an orphan
    stays a zombie until init reaps it; without procfs only disappearance counts."""
    for _ in range(int(deadline / 0.05)):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        if proc.is_dir():
            try:
                stat = (proc / str(pid) / "stat").read_text()
            except (FileNotFoundError, ProcessLookupError):
                return True
            if stat.rsplit(")", 1)[1].split()[0] == "Z":
                return True
        await asyncio.sleep(0.05)
    return False
