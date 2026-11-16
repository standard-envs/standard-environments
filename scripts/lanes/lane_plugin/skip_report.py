"""Pytest plugin writing each skipped test's file and reason to the file the runner
names, because a skip exits 0 as a pass does."""

from __future__ import annotations

import json
import os
from collections import Counter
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
    """Counts each skipped test's file and reason as its report arrives and writes them
    when the session ends, which `--no-summary` and an `rss_budget` exit do not stop."""

    def __init__(self, path: Path) -> None:
        """Start an empty record for the file at *path*."""
        self.path = path
        self.skipped: Counter[tuple[str, str]] = Counter()

    def count(self, report: pytest.TestReport | pytest.CollectReport) -> None:
        """Count *report* when it skipped; an expected failure is not a skip.
        The file is the test's own, where `-rs` names the helper that called `skip`."""
        if report.skipped and not hasattr(report, "wasxfail"):
            self.skipped[(report.nodeid.partition("::")[0], skip_reason(report))] += 1

    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        """Count a test that skipped in its setup or its body."""
        self.count(report)

    def pytest_collectreport(self, report: pytest.CollectReport) -> None:
        """Count a file skipped whole, as `importorskip` skips it."""
        self.count(report)

    def pytest_sessionfinish(self) -> None:
        """Write the rows in one rename, so a lane killed here leaves no half record."""
        rows = [[file, reason, n] for (file, reason), n in sorted(self.skipped.items())]
        partial = self.path.with_suffix(".partial")
        partial.write_text(json.dumps(rows))
        partial.replace(self.path)


def pytest_configure(config: pytest.Config) -> None:
    """Keep the record only where the runner names a file for it."""
    if path := os.environ.get(SKIP_FILE):
        config.pluginmanager.register(SkipRecord(Path(path)))
