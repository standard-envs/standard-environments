"""Pytest plugin ending a lane whose peak outgrew its share after a test; the runner
watches it mid-test. It acts only when no OS cap was found (`GE_TEST_RSS_BUDGET_MB`)."""

from __future__ import annotations

import os
import resource
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

# A bare name, as only this folder is on a lane's path for it: no tree this runs has a
# top-level `lane_share`, `rss_budget` or `skip_report` (`git ls-files` finds those).
from lane_share import OVER_BUDGET, SHARE


def own_peak() -> int:
    """This process's own peak resident memory in `ru_maxrss`'s unit, read as `VmHWM`
    where `/proc` has it: `ru_maxrss` starts at the peak of whatever launched it."""
    # proc(5) fixes the `VmHWM:` line, a status without one keeps `ru_maxrss`, and the
    # only name decoded here is this pytest process's interpreter, never a foreign comm.
    try:
        for line in Path("/proc/self/status").read_text().splitlines():
            if line.startswith("VmHWM:"):
                return int(line.split()[1])
    except OSError:
        pass
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss


def peak_mb() -> float:
    """This process's peak resident memory or its largest finished child's, whichever
    is larger: a child starts at its launcher's peak, so adding them counts it twice."""
    # A max, not a sum: a finished child's peak already holds its launcher's. Memory a
    # lane and a child hold at once is the runner's `guard`, which sums the live tree.
    peak = max(own_peak(), resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss)
    return peak / (1024 * 1024) if sys.platform == "darwin" else peak / 1024


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_protocol(item: pytest.Item) -> Iterator[None]:
    """After each test, stop the session once its peak passes the share."""
    yield
    share = os.environ.get(SHARE)
    if share and (peak := peak_mb()) > int(share):
        pytest.exit(
            f"rss-budget: {peak:.0f} MB after {item.nodeid}, over {share} MB",
            returncode=OVER_BUDGET,
        )
