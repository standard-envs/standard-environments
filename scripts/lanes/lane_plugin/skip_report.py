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


def pytest_terminal_summary(terminalreporter: pytest.TerminalReporter) -> None:
    """Write each skipped test file with its reason and how many tests skipped for it.
    The file is the test's own, where `-rs` names the helper that called `skip`."""
    skipped = Counter(
        (report.nodeid.partition("::")[0], skip_reason(report))
        for report in terminalreporter.stats.get("skipped", [])
    )
    if path := os.environ.get(SKIP_FILE):
        rows = [[file, reason, n] for (file, reason), n in sorted(skipped.items())]
        Path(path).write_text(json.dumps(rows))
