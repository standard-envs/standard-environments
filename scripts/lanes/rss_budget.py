"""Pytest plugin that ends a process whose memory outgrew its share of a budget.

`bounded_suite.py` beside it loads it into every lane; it acts only when the budget
has no OS cap behind it (`GE_TEST_RSS_BUDGET_MB` set).
"""

from __future__ import annotations

import os
import resource
import sys
from collections.abc import Iterator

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
