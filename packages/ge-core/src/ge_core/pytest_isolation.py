"""Test isolation and helpers every suite imports, so each body is written once."""

from __future__ import annotations

import asyncio
import contextlib
import os
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Protocol
from uuid import UUID

import pytest

if TYPE_CHECKING:
    from ge_core.ports.runner import RunHandle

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


class _TerminalRunner(Protocol):
    """Runner operations needed to wait for an exit in tests."""

    on_supervisor_exit: Callable[[UUID], None] | None

    def adopt_or_exited(self, job_id: UUID) -> bool:
        """Arm the exit waiter for a launched or adopted job."""
        ...

    async def status(self, handle: RunHandle) -> RunHandle:
        """Read the job's current durable status."""
        ...


class _ExitSubscriber:
    """Chain one wait with the runner's other exit subscribers."""

    def __init__(
        self,
        job_id: UUID,
        loop: asyncio.AbstractEventLoop,
        changed: asyncio.Event,
        previous: Callable[[UUID], None] | None,
    ) -> None:
        """Capture this wait and the callback already installed."""
        self.job_id = job_id
        self.loop = loop
        self.changed = changed
        self.previous = previous
        self.active = True

    def __call__(self, job_id: UUID) -> None:
        """Wake this job's active wait and forward the event."""
        if self.active and job_id == self.job_id:
            with contextlib.suppress(RuntimeError):
                self.loop.call_soon_threadsafe(self.changed.set)
        if self.previous is not None:
            self.previous(job_id)


# polling-allowed: blocking await_terminal waits for an exit or one-shot intent expiry
async def await_terminal(
    runner: _TerminalRunner, handle: RunHandle, *, timeout: float = 10.0
) -> RunHandle:
    """Wait for runner exit notifications and return a terminal status."""
    from ge_core.ports.runner import RunStatus

    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    changed = asyncio.Event()
    expired: set[datetime] = set()
    notify = _ExitSubscriber(handle.job_id, loop, changed, runner.on_supervisor_exit)
    runner.on_supervisor_exit = notify
    try:
        while loop.time() < deadline:
            changed.clear()
            runner.adopt_or_exited(handle.job_id)
            handle = await runner.status(handle)
            if handle.status not in (RunStatus.PENDING, RunStatus.RUNNING):
                return handle
            remaining = deadline - loop.time()
            expiry = handle.next_look_at
            expiry_wait = None
            if expiry is not None and expiry not in expired:
                expiry_wait = max(0.0, (expiry - datetime.now(UTC)).total_seconds())
            waiting_for_expiry = expiry_wait is not None and expiry_wait < remaining
            wait = remaining
            if expiry_wait is not None and waiting_for_expiry:
                wait = expiry_wait
            try:
                await asyncio.wait_for(changed.wait(), max(0.0, wait))
            except TimeoutError:
                if waiting_for_expiry and expiry is not None:
                    expired.add(expiry)
                    continue
                break
        raise AssertionError(f"job never finished; last status {handle.status}")
    finally:
        notify.active = False
        if runner.on_supervisor_exit is notify:
            previous = notify.previous
            while isinstance(previous, _ExitSubscriber) and not previous.active:
                previous = previous.previous
            runner.on_supervisor_exit = previous


__all__ = [
    "LIVE_MARKERS",
    "await_terminal",
    "fresh_runner_snapshot",
    "isolated_data_dir",
    "isolated_docker",
    "read_fifo_line",
]
