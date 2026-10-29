"""Pytest plugin that records which test ran each line, one coverage context per test.

`scripts/coverage_map.py record` loads it with `-p scripts.coverage_contexts`. It does
nothing unless `GE_COVERAGE_MAP_DATA` names a data file; each process writes its own.
"""

from __future__ import annotations

import os
from collections.abc import Iterator

import coverage
import pytest

_measurement: coverage.Coverage | None = None


def pytest_collection_finish(session: pytest.Session) -> None:
    """Start measuring in this process once its tests are collected."""
    global _measurement
    data_file = os.environ.get("GE_COVERAGE_MAP_DATA")
    # Lines run at import name no test, and tracing collection stretched the services
    # suites' collection to about six minutes on every worker.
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


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_protocol(item: pytest.Item) -> Iterator[None]:
    """Attribute a test's setup, call and teardown to its node id."""
    if _measurement is not None:
        _measurement.switch_context(item.nodeid)
    yield
    if _measurement is not None:
        _measurement.switch_context("")


def pytest_unconfigure(config: pytest.Config) -> None:
    """Write this process's data file."""
    global _measurement
    if _measurement is not None:
        _measurement.stop()
        _measurement.save()
        _measurement = None
