"""The shared test module hands every test its own Docker env names and a bounded FIFO
read."""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

import pytest

from ge_core.harbor.provider_liveness import docker_client_environment
from ge_core.pytest_isolation import read_fifo_line


def test_a_first_test_freezes_the_fake_docker_host() -> None:
    """Take the process-wide snapshot while the isolation fixture's fake host is set."""
    assert docker_client_environment()["DOCKER_HOST"].startswith("unix:///nonexistent/")


def test_a_later_test_reads_its_own_docker_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A test that removes DOCKER_HOST is not handed the one an earlier test froze."""
    monkeypatch.delenv("DOCKER_HOST")

    assert "DOCKER_HOST" not in docker_client_environment()


async def test_read_fifo_line_fails_when_the_writer_exits_without_a_line(
    tmp_path: Path,
) -> None:
    """A FIFO whose writer exits before opening it ends the read in TimeoutError, and a
    writer's newline-terminated line is returned whole."""
    fifo = tmp_path / "ready.fifo"
    os.mkfifo(fifo)
    gone = await asyncio.create_subprocess_exec(
        sys.executable, "-c", "raise SystemExit(3)"
    )
    assert await gone.wait() == 3

    with pytest.raises(TimeoutError):
        await read_fifo_line(fifo, timeout=0.2)

    writer = await asyncio.create_subprocess_exec(
        sys.executable, "-c", f"open({str(fifo)!r}, 'w').write('ready\\n')"
    )
    assert await read_fifo_line(fifo, timeout=5.0) == "ready\n"
    assert await writer.wait() == 0
