"""Fixtures shared by the ge-core tests; ge-core runs under its own pytest config, so
the root conftest's isolation is imported here."""

from __future__ import annotations

import os
from collections.abc import Callable, Iterator

import pytest

from ge_core.pytest_isolation import (  # noqa: F401
    LIVE_MARKERS,
    fresh_runner_snapshot,
    isolated_data_dir,
    isolated_docker,
)


@pytest.fixture
def script_env() -> Callable[[dict[str, str]], dict[str, str]]:
    """Build a script environment from basic system settings and explicit overrides."""

    def build(overrides: dict[str, str]) -> dict[str, str]:
        """Keep only the base settings the script tests need."""
        base = {
            key: os.environ[key]
            for key in ("PATH", "HOME", "TMPDIR", "LANG")
            if key in os.environ
        }
        return {**base, **overrides}

    return build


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


@pytest.fixture
def provenance_contract(monkeypatch: pytest.MonkeyPatch) -> None:
    """Freeze only the unrelated checkout scan for the CORE-1 launch tests."""
    labels = {
        "ge.harbor.commit": "2" * 40,
        "ge.requirements": "a" * 16,
        "ge.bootstrap": "b" * 16,
        "ge.recipe": "c" * 16,
    }
    monkeypatch.setattr(
        "ge_core.gcp_batch.testing.current_labels", lambda: dict(labels)
    )
    monkeypatch.setattr(
        "ge_core.adapters.gcp_batch_runner.worker_runner_contract_digest",
        lambda: "b7f4423fa649428e",
    )
    monkeypatch.setattr(
        "ge_core.runner_images.worker_runner_contract_digest",
        lambda: "b7f4423fa649428e",
    )
    monkeypatch.setenv("GE_SOURCE_COMMIT", "abc1234")
