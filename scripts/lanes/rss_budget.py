"""Pytest plugin ending a lane whose process tree outgrew its share, mid-test too; it
acts only when `bounded_suite.py` found no OS cap (`GE_TEST_RSS_BUDGET_MB` set)."""

from __future__ import annotations

import contextlib
import os
import resource
import signal
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator

import pytest
from bounded_suite import OVER_BUDGET, SHARE


def peak_mb() -> float:
    """This process's peak resident memory plus its largest finished child's, as
    `ru_maxrss` reports them: kilobytes on Linux, bytes on macOS."""
    peak = sum(
        resource.getrusage(who).ru_maxrss
        for who in (resource.RUSAGE_SELF, resource.RUSAGE_CHILDREN)
    )
    return peak / (1024 * 1024) if sys.platform == "darwin" else peak / 1024


#: Seconds between samples of the process tree while a test runs.
INTERVAL = 1.0


def tree_pids(ps: str, root: int) -> dict[int, int]:
    """The resident KB of *root* and its descendants in `ps -A -o pid=,ppid=,rss=`."""
    rows = [tuple(map(int, line.split())) for line in ps.splitlines() if line.strip()]
    family, grew = {root}, True
    while grew:
        found = {pid for pid, parent, _ in rows if parent in family} - family
        family, grew = family | found, bool(found)
    return {pid: kb for pid, _, kb in rows if pid in family}


def sample() -> dict[int, int]:
    """The resident KB of this process and its descendants, by pid."""
    ps = subprocess.run(
        ["ps", "-A", "-o", "pid=,ppid=,rss="], capture_output=True, text=True
    ).stdout
    return tree_pids(ps, os.getpid())


def watch(
    share: int,
    read: Callable[[], dict[int, int]] = sample,
    stop: threading.Event | None = None,
    end: Callable[[int], None] = os._exit,
) -> None:
    """Every interval, end the lane loudly when its process tree passes *share* MB."""
    stop = stop or threading.Event()
    while not stop.wait(INTERVAL):
        tree = read()
        if sum(tree.values()) / 1024 > share:
            print(
                f"rss-budget: process tree at {sum(tree.values()) / 1024:.0f} MB "
                f"mid-test, over {share} MB",
                file=sys.stderr,
                flush=True,
            )
            for pid in tree:
                if pid != os.getpid():
                    with contextlib.suppress(OSError):
                        os.kill(pid, signal.SIGKILL)
            end(OVER_BUDGET)
            return


def pytest_configure(config: pytest.Config) -> None:
    """Start the watchdog when this lane has a share and no OS cap."""
    if share := os.environ.get(SHARE):
        threading.Thread(target=watch, args=(int(share),), daemon=True).start()


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_protocol(item: pytest.Item) -> Iterator[None]:
    """After each test, stop the session once its peak passes the share."""
    yield
    share = os.environ.get(SHARE)
    if share and peak_mb() > int(share):
        pytest.exit(
            f"rss-budget: {peak_mb():.0f} MB after {item.nodeid}, over {share} MB",
            returncode=OVER_BUDGET,
        )
