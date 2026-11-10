"""The shared isolation fixtures hand every test the Docker client its own env names."""

from __future__ import annotations

import pytest

from ge_core.harbor.provider_liveness import docker_client_environment


def test_a_first_test_freezes_the_fake_docker_host() -> None:
    """Take the process-wide snapshot while the isolation fixture's fake host is set."""
    assert docker_client_environment()["DOCKER_HOST"].startswith("unix:///nonexistent/")


def test_a_later_test_reads_its_own_docker_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A test that removes DOCKER_HOST is not handed the one an earlier test froze."""
    monkeypatch.delenv("DOCKER_HOST")

    assert "DOCKER_HOST" not in docker_client_environment()
