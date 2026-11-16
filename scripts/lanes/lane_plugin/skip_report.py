"""Pytest plugin naming each skipped test's file and reason in a lane's log, because
a skip exits 0 as a pass does."""

from __future__ import annotations

from collections import Counter

import pytest

# A bare name, as only this folder is on a lane's path for it (see `rss_budget`).
from lane_share import SKIP_MARK


def skip_reason(report: pytest.TestReport | pytest.CollectReport) -> str:
    """The reason a skipped *report* gives, on one line, as `-rs` words it."""
    assert isinstance(report.longrepr, tuple)
    return " ".join(report.longrepr[2].removeprefix("Skipped: ").split())


def pytest_terminal_summary(terminalreporter: pytest.TerminalReporter) -> None:
    """Print each skipped test file with its reason and how many tests skipped for it.
    The file is the test's own, where `-rs` names the helper that called `skip`."""
    skipped = Counter(
        (report.nodeid.partition("::")[0], skip_reason(report))
        for report in terminalreporter.stats.get("skipped", [])
    )
    for (file, reason), count in sorted(skipped.items()):
        terminalreporter.write_line(f"{SKIP_MARK} {count} in {file}: {reason}")
