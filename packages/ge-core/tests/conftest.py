"""Fixtures shared by the ge-core tests; ge-core runs under its own pytest config, so
the root conftest's isolation is imported here."""

from __future__ import annotations

import os
from collections.abc import Iterator

import pytest

from ge_core.pytest_isolation import (  # noqa: F401
    LIVE_MARKERS,
    fresh_runner_snapshot,
    isolated_data_dir,
    isolated_docker,
)


@pytest.fixture
def private_umask() -> Iterator[None]:
    """Build fixture trees the way production does: no group-write bit."""
    previous = os.umask(0o022)
    yield
    os.umask(previous)


@pytest.fixture(autouse=True)
def _local_dev_header_opt_in(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Core tests run the explicit local stack unless they are live-marked."""
    if any(request.node.get_closest_marker(marker) for marker in LIVE_MARKERS):
        return
    if not any(key.casefold() == "ge_environment_name" for key in os.environ):
        monkeypatch.setenv("GE_ENVIRONMENT_NAME", "local")
