"""Pytest plugin writing each skipped test's file and reason to the file the runner
names, because a skip exits 0 as a pass does."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

# A bare name, as only this folder is on a lane's path for it (see `rss_budget`).
from lane_share import SKIP_FILE


def skip_reason(report: pytest.TestReport | pytest.CollectReport) -> str:
    """The reason a skipped *report* gives, on one line, as `-rs` words it."""
    longrepr = report.longrepr
    reason = longrepr[2] if isinstance(longrepr, tuple) else str(longrepr)
    return " ".join(reason.removeprefix("Skipped: ").split())


class SkipRecord:
    """Appends a line for each skipped test as its report arrives, so a lane that is
    killed, ends over its share or silences the summary keeps what it reported."""

    def __init__(self, path: Path) -> None:
        """Start the record at *path*."""
        self.path = path

    def count(self, report: pytest.TestReport | pytest.CollectReport) -> None:
        """Append *report* when it skipped; an expected failure is not a skip.
        The file is the test's own, where `-rs` names the helper that called `skip`."""
        if report.skipped and not hasattr(report, "wasxfail"):
            row = [report.nodeid.partition("::")[0], skip_reason(report)]
            with self.path.open("a") as record:
                record.write(json.dumps(row) + "\n")

    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        """Count a test that skipped in its setup or its body."""
        self.count(report)

    def pytest_collectreport(self, report: pytest.CollectReport) -> None:
        """Count a file skipped whole, as `importorskip` skips it."""
        self.count(report)


def pytest_configure(config: pytest.Config) -> None:
    """Keep the record only where the runner names a file for it."""
    if path := os.environ.get(SKIP_FILE):
        config.pluginmanager.register(SkipRecord(Path(path)))
