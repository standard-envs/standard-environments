"""The control worker wakes its deployment's dispatcher on each committed notice."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from sqlalchemy.orm import Session

from ge_api.services.worker_wakes import (
    DISPATCHER_SUBJECT,
    QUEUE_CHANNEL,
    WorkerWakes,
)
from ge_core.ports.runner import RunHandle, RunStatus
from ge_worker import dispatcher_wakes as module
from ge_worker.service import JobService
from ge_worker.workflows.payloads import JobLook

MINE = "local-djb"


@pytest.fixture
def wakes(monkeypatch: pytest.MonkeyPatch) -> WorkerWakes:
    """The consumer's own connected hub, with no pause before a retry."""
    hub = WorkerWakes()
    hub.resync()
    monkeypatch.setattr(module, "worker_wakes", hub)
    monkeypatch.setattr(module, "rest", AsyncMock())
    return hub


@asynccontextmanager
async def _serving(wake: Callable[[], Awaitable[None]]) -> AsyncIterator[None]:
    """The consumer running on *wake*, stopped with the block."""
    stop = asyncio.Event()
    task = asyncio.create_task(module.dispatcher_wakes(wake, MINE, stop))
    try:
        await _settle()
        yield
    finally:
        stop.set()
        await asyncio.wait_for(task, 1)


async def _settle() -> None:
    """Let the consumer finish every turn it can take without another event."""
    for _ in range(20):
        await asyncio.sleep(0)


def _notify(wakes: WorkerWakes, deployment: str) -> None:
    """Deliver one committed notice for *deployment*; empty is every deployment."""
    wakes.receive(None, 0, QUEUE_CHANNEL, f"{DISPATCHER_SUBJECT}{deployment}")


async def test_it_wakes_at_start_and_then_only_on_its_own_notices(
    wakes: WorkerWakes,
) -> None:
    """Start, its deployment's notice and the shared one each wake; another's never."""
    wake = AsyncMock()
    async with _serving(wake):
        assert wake.await_count == 1
        _notify(wakes, "prod")
        await _settle()
        assert wake.await_count == 1
        _notify(wakes, MINE)
        await _settle()
        assert wake.await_count == 2
        _notify(wakes, "")
        await _settle()
        assert wake.await_count == 3


async def test_a_reconnect_wakes_and_a_lost_listener_does_not(
    wakes: WorkerWakes,
) -> None:
    """A notice sent while LISTEN was down is lost; the reconnect stands in for it."""
    wake = AsyncMock()
    async with _serving(wake):
        wakes.disconnect()
        await _settle()
        assert wake.await_count == 1
        wakes.resync()
        await _settle()
        assert wake.await_count == 2


async def test_a_refused_wake_is_retried_without_another_notice(
    wakes: WorkerWakes,
) -> None:
    """Temporal refusing the signal does not lose the work the commit gave."""
    wake = AsyncMock(side_effect=[RuntimeError("down"), RuntimeError("down"), None])
    async with _serving(wake):
        assert wake.await_count == 3


async def test_a_notice_during_a_wake_gets_its_own(wakes: WorkerWakes) -> None:
    """A commit while the signal is in flight may postdate the pass it starts."""
    calls = 0

    async def wake() -> None:
        """Commit another change during the first signal."""
        nonlocal calls
        calls += 1
        if calls == 1:
            _notify(wakes, MINE)

    async with _serving(wake):
        assert calls == 2


@pytest.mark.parametrize(
    ("look", "notices"), [({"until_available": True}, 1), ({"after_seconds": 30.0}, 0)]
)
async def test_a_wait_for_a_retry_time_wakes_even_if_it_just_passed(
    look: dict[str, float], notices: int
) -> None:
    """A retry time that passes before it is armed is past, which its trigger ignores;
    a delay from now is always ahead, so the trigger alone covers it."""
    session, sent = _session()

    @asynccontextmanager
    async def owned(*_: object) -> AsyncIterator[SimpleNamespace]:
        """The step's own session."""
        yield session

    service = SimpleNamespace(_owned_session=owned)
    step = JobLook(job_id=str(uuid4()), run_id="run", **look)  # type: ignore[arg-type]

    await JobService.look_later(service, step)  # type: ignore[arg-type]

    assert sent() == [(QUEUE_CHANNEL, DISPATCHER_SUBJECT)] * notices


@pytest.mark.parametrize(
    ("handle", "notices"),
    [
        ({"external_ref": "new", "parked_for_pause": True}, 1),
        ({"external_ref": "new", "placement_held": True}, 1),
        ({"external_ref": "new"}, 0),
        ({"external_ref": "old", "placement_held": True}, 0),
    ],
)
async def test_a_look_wakes_when_the_run_moved_to_holding_no_vm(
    handle: dict[str, object], notices: int
) -> None:
    """The VM limit counts the handle, so a run's move off its VM is work no column
    shows; a run on its VM, or one whose handle stayed, gave up nothing."""
    session, sent = _session()
    service = object.__new__(JobService)
    service._record_provider_metadata = AsyncMock()  # type: ignore[method-assign]
    service._schedule_live_preview = Mock()  # type: ignore[method-assign]
    job = _job("old")
    current = RunHandle(job_id=job.job_id, status=RunStatus.RUNNING, **handle)  # type: ignore[arg-type]
    service._runner_status = AsyncMock(return_value=current)  # type: ignore[method-assign]

    await service.poll(session, job)  # type: ignore[arg-type]
    await session.commit()

    assert sent() == [(QUEUE_CHANNEL, DISPATCHER_SUBJECT)] * notices


@pytest.mark.parametrize(
    ("ref", "preparing", "notices"),
    [("new", True, 1), ("new", False, 0), ("old", True, 0)],
)
async def test_a_preparation_checkpoint_wakes_when_it_gives_up_the_slot(
    ref: str, preparing: bool, notices: int
) -> None:
    """A run that starts to wait for its image leaves the VM limit in that commit, and
    the look that follows finds the handle already stored."""
    session, sent = _session()
    job = _job("old")
    session.scalar = AsyncMock(return_value=job)
    service = object.__new__(JobService)
    service._relock_owned = AsyncMock(return_value=job)  # type: ignore[method-assign]
    service._record_provider_metadata = AsyncMock()  # type: ignore[method-assign]

    await service._checkpoint_runner_preparation(session, job, ref, preparing)  # type: ignore[arg-type]

    assert sent() == [(QUEUE_CHANNEL, DISPATCHER_SUBJECT)] * notices


@pytest.mark.parametrize(("parked", "notices"), [(True, 1), (False, 0)])
async def test_a_recovered_launch_wakes_when_it_had_already_parked(
    parked: bool, notices: int
) -> None:
    """A launch whose group paused first holds no VM from its first stored handle."""
    session, sent = _session()
    job = _job(None)
    durable = RunHandle(
        job_id=job.job_id,
        status=RunStatus.RUNNING,
        external_ref="ref",
        parked_for_pause=parked,
    )
    service = object.__new__(JobService)
    service._read_valid_durable_handle = AsyncMock(return_value=(durable, False))  # type: ignore[method-assign]
    service.poll = AsyncMock()  # type: ignore[method-assign]

    await service._recover_uncommitted_local_handle(session, job)  # type: ignore[arg-type]
    await session.commit()

    assert sent() == [(QUEUE_CHANNEL, DISPATCHER_SUBJECT)] * notices


def _session() -> tuple[SimpleNamespace, Callable[[], list[tuple[object, ...]]]]:
    """A step's session, whose real commit hooks send the notices, and a read of those;
    its row writes are recorded apart from them."""
    sync = Session()
    sync.execute = Mock()  # type: ignore[method-assign]

    async def commit() -> None:
        """Commit the real session."""
        sync.begin()
        sync.commit()

    def sent() -> list[tuple[object, ...]]:
        """The channel and payload of each notice sent."""
        calls = sync.execute.call_args_list  # type: ignore[attr-defined]
        return [tuple(call.args[0].compile().params.values()) for call in calls]

    session = SimpleNamespace(
        sync_session=sync, execute=AsyncMock(), flush=AsyncMock(), commit=commit
    )
    return session, sent


def _job(external_ref: str | None) -> SimpleNamespace:
    """A running Batch run whose stored handle is *external_ref*."""
    return SimpleNamespace(
        job_id=uuid4(),
        workflow_run_id="run",
        status=RunStatus.RUNNING,
        terminal_status=None,
        cancel_requested_at=None,
        external_ref=external_ref,
        output_dir=None,
        last_error=None,
        runner_image_error=None,
        runner_image_started_at=None,
    )
