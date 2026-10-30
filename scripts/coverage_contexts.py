"""Pytest plugin that records which test ran each line, one coverage context per test.

`scripts/coverage_map.py record` loads it with `-p scripts.coverage_contexts`. It does
nothing unless `GE_COVERAGE_MAP_DATA` names a data file; each process writes its own.
With `GE_COVERAGE_MAP_FAILURES` naming a folder, each process also lists its failures.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import coverage
import pytest

_measurement: coverage.Coverage | None = None


def _start() -> None:
    """Start measuring in this process when `GE_COVERAGE_MAP_DATA` names a data file."""
    global _measurement
    data_file = os.environ.get("GE_COVERAGE_MAP_DATA")
    if not data_file or _measurement is not None:
        return
    # SQLAlchemy's async engine runs ORM code in greenlets, which coverage misses
    # unless told about them.
    _measurement = coverage.Coverage(
        data_file=data_file,
        data_suffix=True,
        concurrency=["greenlet", "thread"],
        config_file=False,
        omit=[__file__],
    )
    _measurement.start()


def pytest_sessionstart(session: pytest.Session) -> None:
    """Trace collection in one process, so the map can tell code run at import."""
    # Tracing collection on every worker stretched the services suites' collection to
    # about six minutes each; the xdist controller collects nothing.
    workerinput = getattr(session.config, "workerinput", None)
    if workerinput is not None:
        if workerinput.get("workerid") == "gw0":
            _start()
    elif not session.config.pluginmanager.has_plugin("dsession"):
        _start()


def pytest_collection_finish(session: pytest.Session) -> None:
    """Start measuring in the other processes once their tests are collected."""
    _start()


@pytest.hookimpl(hookwrapper=True)
def pytest_make_collect_report(collector: pytest.Collector) -> Iterator[None]:
    """Label a test module's or class's collection with its file, which has no `::`
    as a test's node id does."""
    measurement = _measurement
    if isinstance(collector, pytest.Module | pytest.Class) and measurement is not None:
        measurement.switch_context(collector.nodeid.split("::", 1)[0])
        yield
        measurement.switch_context("")
    else:
        yield


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_protocol(item: pytest.Item) -> Iterator[None]:
    """Attribute a test's setup, call and teardown to its node id."""
    if _measurement is not None:
        _measurement.switch_context(item.nodeid)
    yield
    if _measurement is not None:
        _measurement.switch_context("")


def pytest_runtest_logreport(report: Any) -> None:
    """Append a failed test's node id to this process's list of failures."""
    folder = os.environ.get("GE_COVERAGE_MAP_FAILURES")
    if folder and report.failed:
        with Path(folder, f"failed.{os.getpid()}").open("a", encoding="utf-8") as out:
            out.write(f"{report.nodeid}\n")


def pytest_unconfigure(config: pytest.Config) -> None:
    """Write this process's data file."""
    global _measurement
    if _measurement is not None:
        _measurement.stop()
        _measurement.save()
        _measurement = None
