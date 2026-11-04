"""Pytest plugin that records which source files each test file's tests called.

A recording loads it into every chunk, writing each process's calls under
`GE_COVERAGE_MAP_DATA` and its failed tests under `GE_COVERAGE_MAP_FAILURES`.
"""

from __future__ import annotations

import inspect
import json
import os
import sys
from collections.abc import Iterator
from pathlib import Path
from types import CodeType
from typing import Any

import pytest

#: sys.monitoring's tool ids 3 and 4 are unassigned; coverage.py takes 1.
TOOL = 3
_events = sys.monitoring.events
#: The test file whose tests (or collection) run now, empty between tests.
_label = ""
#: The label the disabled events were last re-armed for.
_armed = ""
_calls: dict[str, set[str]] = {}
#: This process's name for its files: a PID alone repeats once the OS reuses it.
PROCESS = f"{os.getpid()}.{os.urandom(4).hex()}"


def _started(code: CodeType, offset: int) -> object:
    """Credit the running test file with a function's file, once per function and
    file: a module's or class's top level runs at import, so it says nothing."""
    if not _label:
        return None
    named = not code.co_name.startswith("<") or "<locals>" in code.co_qualname
    if code.co_flags & inspect.CO_OPTIMIZED and named:
        _calls.setdefault(_label, set()).add(code.co_filename)
    return sys.monitoring.DISABLE


def _switch(label: str) -> None:
    """Credit what runs next to *label*, hearing again every function it calls."""
    global _label, _armed
    _label = label
    if label and label != _armed and sys.monitoring.get_tool(TOOL):
        _armed = label
        sys.monitoring.restart_events()


def pytest_sessionstart(session: pytest.Session) -> None:
    """Start listening for function starts when a recording asked for them."""
    if not os.environ.get("GE_COVERAGE_MAP_DATA"):
        return
    sys.monitoring.use_tool_id(TOOL, "ge-coverage-map")
    sys.monitoring.register_callback(TOOL, _events.PY_START, _started)
    sys.monitoring.set_events(TOOL, _events.PY_START)


@pytest.hookimpl(hookwrapper=True)
def pytest_make_collect_report(collector: pytest.Collector) -> Iterator[None]:
    """Credit a test module's collection to its file, so a function run at import
    counts the collecting file as a reader."""
    if isinstance(collector, pytest.Module | pytest.Class):
        _switch(collector.nodeid.split("::", 1)[0])
        yield
        _switch("")
    else:
        yield


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_protocol(item: pytest.Item) -> Iterator[None]:
    """Credit a test's setup, call and teardown to its file."""
    _switch(item.nodeid.split("::", 1)[0])
    yield
    _switch("")


def pytest_runtest_logreport(report: Any) -> None:
    """Append a failed test's node id to this process's list of failures."""
    folder = os.environ.get("GE_COVERAGE_MAP_FAILURES")
    if folder and report.failed:
        with Path(folder, f"failed.{PROCESS}").open("a", encoding="utf-8") as out:
            out.write(f"{report.nodeid}\n")


def pytest_unconfigure(config: pytest.Config) -> None:
    """Stop listening and write this process's calls."""
    folder = os.environ.get("GE_COVERAGE_MAP_DATA")
    if not folder or not sys.monitoring.get_tool(TOOL):
        return
    sys.monitoring.set_events(TOOL, 0)
    sys.monitoring.free_tool_id(TOOL)
    calls = {test: sorted(files) for test, files in _calls.items()}
    Path(folder, f"calls.{PROCESS}.json").write_text(json.dumps(calls))
