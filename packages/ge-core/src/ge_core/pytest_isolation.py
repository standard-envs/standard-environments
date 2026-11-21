"""Test isolation and helpers every suite imports, so each body is written once."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

import pytest

# litellm's DEV-mode import runs load_dotenv(), which from a worktree reaches the
# parent checkout's .env; only Settings may read .env (see ge_worker.live_cost).
os.environ.setdefault("LITELLM_MODE", "PRODUCTION")
os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "true")

#: Markers whose tests keep operator configuration (`.env`, the real data dir).
LIVE_MARKERS = frozenset(("docker", "harbor", "apex", "gcs", "live"))


@pytest.fixture(autouse=True)
def isolated_data_dir(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    """`data_dir` defaults to `cwd/.ge-data`; each test writes under its own tmp."""
    if any(request.node.get_closest_marker(marker) for marker in LIVE_MARKERS):
        return
    monkeypatch.setenv("GE_DATA_DIR", str(tmp_path_factory.mktemp("ge-data")))


@pytest.fixture(autouse=True)
def isolated_docker(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A test not marked `docker` reaches no daemon: a leaked call fails at once
    rather than waiting on this machine's engine (62 s each when it hung)."""
    from ge_core.harbor.provider_liveness import (
        _reset_docker_client_environment_for_testing,
    )

    # The Docker client snapshot is taken once per process; each test takes its own,
    # live tests included, so none inherits the fake daemon an earlier test froze.
    _reset_docker_client_environment_for_testing()
    if any(request.node.get_closest_marker(marker) for marker in LIVE_MARKERS):
        return
    monkeypatch.setenv("DOCKER_HOST", "unix:///nonexistent/ge-test-docker.sock")


@pytest.fixture(autouse=True)
def fresh_runner_snapshot() -> None:
    """Each test reads the runner commit and contract it set up itself."""
    from ge_core.runner_contract import _checkout_snapshot

    _checkout_snapshot.cache_clear()


async def read_fifo_line(fifo: Path, timeout: float = 30.0) -> str:
    """Read a writer's line from *fifo* on the loop, failing after *timeout* s; it opens
    the FIFO read-write, so a writer that exits first blocks no thread."""
    loop = asyncio.get_running_loop()
    fd = os.open(fifo, os.O_RDWR | os.O_NONBLOCK)
    line: asyncio.Future[str] = loop.create_future()
    chunks: list[bytes] = []

    def readable() -> None:
        """Collect what arrived; the writer's newline completes the line."""
        chunks.append(os.read(fd, 4096))
        if b"\n" in chunks[-1] and not line.done():
            line.set_result(b"".join(chunks).decode())

    try:
        loop.add_reader(fd, readable)
        return await asyncio.wait_for(line, timeout)
    finally:
        loop.remove_reader(fd)
        os.close(fd)


__all__ = [
    "LIVE_MARKERS",
    "fresh_runner_snapshot",
    "isolated_data_dir",
    "isolated_docker",
    "read_fifo_line",
]
