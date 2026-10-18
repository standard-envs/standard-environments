"""A worker whose event loop stops running exits so compose restarts it."""

from __future__ import annotations

import asyncio
import logging
import subprocess
import sys
import time
from pathlib import Path

from ge_worker import watchdog as watchdog_module
from ge_worker.watchdog import LoopWatchdog

LIMIT = 0.2


class Exits:
    """Stands in for `os._exit`, recording the code and the dump written before it."""

    def __init__(self, stacks: Path) -> None:
        self.stacks = stacks
        self.calls: list[tuple[int, str]] = []

    def __call__(self, code: int) -> None:
        self.calls.append((code, self.stacks.read_text()))


def _watchdog(tmp_path: Path) -> tuple[LoopWatchdog, Exits]:
    """A watchdog with a short limit, writing stacks to a file the test reads."""
    stacks = tmp_path / "stacks.txt"
    stream = stacks.open("w")
    exits = Exits(stacks)
    return LoopWatchdog(LIMIT, exit=exits, stream=stream), exits


async def test_a_running_loop_never_exits(tmp_path) -> None:
    watchdog, exits = _watchdog(tmp_path)
    watchdog.start()
    try:
        await asyncio.sleep(LIMIT * 4)
    finally:
        watchdog.stop()

    assert exits.calls == []


async def test_a_blocked_loop_dumps_stacks_logs_and_exits_once(
    tmp_path, caplog
) -> None:
    watchdog, exits = _watchdog(tmp_path)
    caplog.set_level(logging.CRITICAL, logger=watchdog_module.logger.name)
    watchdog_module.logger.disabled = False
    watchdog.start()
    try:
        await asyncio.sleep(0)
        time.sleep(LIMIT * 4)
    finally:
        watchdog.stop()

    [(code, stacks)] = exits.calls
    assert code == 70
    assert "test_a_blocked_loop_dumps_stacks_logs_and_exits_once" in stacks
    [record] = [r for r in caplog.records if r.name == watchdog_module.logger.name]
    assert record.levelno == logging.CRITICAL
    assert record.getMessage().startswith("worker stalled: event loop silent for ")


async def test_a_stopped_watchdog_never_exits(tmp_path) -> None:
    watchdog, exits = _watchdog(tmp_path)
    watchdog.start()
    await asyncio.sleep(0)
    watchdog.stop()

    time.sleep(LIMIT * 4)

    assert exits.calls == []


def test_a_real_blocked_process_exits_70_with_its_stack() -> None:
    """The production path: the real `os._exit` ends a process whose loop blocks."""
    code = (
        "import asyncio, time\n"
        "from ge_worker.watchdog import LoopWatchdog\n"
        "async def main():\n"
        f"    LoopWatchdog({LIMIT}).start()\n"
        "    await asyncio.sleep(0)\n"
        "    time.sleep(30)\n"
        "asyncio.run(main())\n"
    )
    completed = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, timeout=20
    )

    assert completed.returncode == 70
    assert 'File "<string>", line 6 in main' in completed.stderr
