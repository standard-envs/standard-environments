"""The shared local-runner test wait follows exit notifications."""

import asyncio
from collections.abc import Callable
from uuid import UUID, uuid4

import pytest

import ge_core.pytest_isolation as isolation
from ge_core.ports.runner import RunHandle, RunStatus


class FakeRunner:
    """Keep job state independent of the handle passed to status."""

    def __init__(self, job_id: UUID) -> None:
        self.job_id = job_id
        self.on_supervisor_exit: Callable[[UUID], None] | None = None
        self.current = RunHandle(job_id=job_id, status=RunStatus.RUNNING)
        self.arms: list[UUID] = []
        self.reads: list[RunHandle] = []

    def adopt_or_exited(self, job_id: UUID) -> bool:
        """Arm only the requested job."""
        assert job_id == self.job_id
        self.arms.append(job_id)
        return self.current.status in (RunStatus.SUCCEEDED, RunStatus.FAILED)

    async def status(self, handle: RunHandle) -> RunHandle:
        """Return the durable state for this handle's job."""
        assert handle.job_id == self.job_id
        self.reads.append(handle)
        return self.current

    def exit(self, status: RunStatus = RunStatus.SUCCEEDED) -> None:
        """Publish a terminal state and notify the runner's current subscriber."""
        self.current = RunHandle(job_id=self.job_id, status=status)
        if self.on_supervisor_exit is not None:
            self.on_supervisor_exit(self.job_id)


async def test_wait_follows_exit_notification_without_sleep(monkeypatch) -> None:
    """The exit event, not a periodic sleep, triggers the next status read."""
    job_id = uuid4()
    runner = FakeRunner(job_id)
    submitted = RunHandle(job_id=job_id)
    loop = asyncio.get_running_loop()
    loop.call_soon(runner.exit)

    async def forbidden_sleep(*args, **kwargs):
        """Reject polling in the helper."""
        raise AssertionError("status polling slept")

    monkeypatch.setattr(asyncio, "sleep", forbidden_sleep)
    result = await isolation.await_terminal(runner, submitted, timeout=0.2)
    assert result.status is RunStatus.SUCCEEDED
    assert runner.reads == [
        submitted,
        RunHandle(job_id=job_id, status=RunStatus.RUNNING),
    ]
    assert runner.arms == [job_id, job_id]
    assert runner.on_supervisor_exit is None


@pytest.mark.parametrize(
    "status", [RunStatus.SUCCEEDED, RunStatus.FAILED, RunStatus.CANCELLED]
)
async def test_already_terminal_is_read_once(status: RunStatus) -> None:
    """A job that exited before registration does not need another event."""
    job_id = uuid4()
    runner = FakeRunner(job_id)
    runner.exit(status)
    submitted = RunHandle(job_id=job_id)

    result = await isolation.await_terminal(runner, submitted, timeout=0.2)

    assert result.status is status
    assert runner.arms == [job_id]
    assert runner.reads == [submitted]


async def test_exit_during_status_observation_is_not_lost(monkeypatch) -> None:
    """A callback racing with the first status read wakes the next one."""
    job_id = uuid4()
    runner = FakeRunner(job_id)
    read_status = runner.status

    async def racing_status(handle: RunHandle) -> RunHandle:
        """Return the old status after another thread reports exit."""
        result = await read_status(handle)
        if len(runner.reads) == 1:
            await asyncio.to_thread(runner.exit)
        return result

    monkeypatch.setattr(runner, "status", racing_status)
    result = await isolation.await_terminal(
        runner, RunHandle(job_id=job_id), timeout=0.2
    )
    assert result.status is RunStatus.SUCCEEDED
    assert len(runner.reads) == 2
    assert runner.arms == [job_id, job_id]


async def test_surviving_runtime_needs_its_own_exit_event(monkeypatch) -> None:
    """A supervisor exit can precede the surviving runtime's exit."""
    job_id = uuid4()
    runner = FakeRunner(job_id)
    read_status = runner.status
    loop = asyncio.get_running_loop()

    async def status_with_events(handle: RunHandle) -> RunHandle:
        """Publish the supervisor event first and the runtime event second."""
        result = await read_status(handle)
        if len(runner.reads) == 1:
            assert runner.on_supervisor_exit is not None
            loop.call_soon(runner.on_supervisor_exit, job_id)
        elif len(runner.reads) == 2:
            loop.call_soon(runner.exit)
        return result

    monkeypatch.setattr(runner, "status", status_with_events)
    result = await isolation.await_terminal(
        runner, RunHandle(job_id=job_id), timeout=0.2
    )
    assert result.status is RunStatus.SUCCEEDED
    assert len(runner.reads) == 3
    assert runner.arms == [job_id, job_id, job_id]


async def test_unrelated_event_is_forwarded_without_waking_our_job(monkeypatch) -> None:
    """The old callback sees every event, but only this job triggers a read."""
    job_id, other_id = uuid4(), uuid4()
    runner = FakeRunner(job_id)
    forwarded: list[UUID] = []
    runner.on_supervisor_exit = forwarded.append
    read_status = runner.status
    loop = asyncio.get_running_loop()
    reads_after_other: list[int] = []

    def finish() -> None:
        """Record any spurious read before the real job exits."""
        reads_after_other.append(len(runner.reads))
        runner.exit()

    async def status_with_events(handle: RunHandle) -> RunHandle:
        """Notify another job, then publish this job's terminal status."""
        result = await read_status(handle)
        if len(runner.reads) == 1:
            assert runner.on_supervisor_exit is not None
            loop.call_soon(runner.on_supervisor_exit, other_id)
            loop.call_later(0.005, finish)
        return result

    monkeypatch.setattr(runner, "status", status_with_events)
    result = await isolation.await_terminal(
        runner, RunHandle(job_id=job_id), timeout=0.2
    )
    assert result.status is RunStatus.SUCCEEDED
    assert reads_after_other == [1]
    assert len(runner.reads) == 2
    assert forwarded == [other_id, job_id]
    assert runner.on_supervisor_exit == forwarded.append


async def test_launch_expiry_rechecks_once_then_waits_until_deadline() -> None:
    """The same expired launch intent cannot cause repeated status reads."""
    from datetime import UTC, datetime, timedelta

    job_id = uuid4()
    runner = FakeRunner(job_id)
    runner.current.next_look_at = datetime.now(UTC) + timedelta(milliseconds=5)
    previous = lambda _: None  # noqa: E731
    runner.on_supervisor_exit = previous

    with pytest.raises(AssertionError, match="job never finished; last status running"):
        await isolation.await_terminal(runner, RunHandle(job_id=job_id), timeout=0.04)

    assert len(runner.reads) == 2
    assert runner.arms == [job_id, job_id]
    assert runner.on_supervisor_exit is previous


async def test_adopted_job_arms_before_observing_exit(monkeypatch) -> None:
    """A restarted runner can discover an exit during waiter registration."""
    job_id = uuid4()
    runner = FakeRunner(job_id)
    arm = runner.adopt_or_exited

    def adopt(job: UUID) -> bool:
        """Publish exit as the restarted runner arms the exact job."""
        result = arm(job)
        runner.exit()
        return result

    monkeypatch.setattr(runner, "adopt_or_exited", adopt)
    result = await isolation.await_terminal(
        runner, RunHandle(job_id=job_id), timeout=0.2
    )
    assert result.status is RunStatus.SUCCEEDED
    assert runner.arms == [job_id]
    assert len(runner.reads) == 1


@pytest.mark.parametrize("finish_first_wait_first", [True, False])
async def test_concurrent_waits_keep_each_exit_subscriber(
    finish_first_wait_first: bool,
) -> None:
    """Finishing the first wait must leave the second job's subscriber armed."""
    first_id, second_id = uuid4(), uuid4()
    registered = asyncio.Event()
    forwarded: list[UUID] = []

    class MultiRunner:
        """Model two independently published job states on one runner."""

        def __init__(self) -> None:
            self.on_supervisor_exit: Callable[[UUID], None] | None = forwarded.append
            self.current = {
                job_id: RunHandle(job_id=job_id, status=RunStatus.RUNNING)
                for job_id in (first_id, second_id)
            }
            self.reads: list[UUID] = []

        def adopt_or_exited(self, job_id: UUID) -> bool:
            """Arm a known job and report whether it has ended."""
            return self.current[job_id].status is RunStatus.SUCCEEDED

        async def status(self, handle: RunHandle) -> RunHandle:
            """Read the requested job rather than a shared canned answer."""
            self.reads.append(handle.job_id)
            if len(self.reads) == 2:
                registered.set()
            return self.current[handle.job_id]

        def exit(self, job_id: UUID) -> None:
            """Publish one job's exit and wake the current subscriber."""
            self.current[job_id] = RunHandle(job_id=job_id, status=RunStatus.SUCCEEDED)
            assert self.on_supervisor_exit is not None
            self.on_supervisor_exit(job_id)

    runner = MultiRunner()
    first = asyncio.create_task(
        isolation.await_terminal(runner, RunHandle(job_id=first_id), timeout=0.1)
    )
    second = asyncio.create_task(
        isolation.await_terminal(runner, RunHandle(job_id=second_id), timeout=0.1)
    )
    await asyncio.wait_for(registered.wait(), 0.05)
    order = [(first_id, first), (second_id, second)]
    if not finish_first_wait_first:
        order.reverse()
    for job_id, task in order:
        runner.exit(job_id)
        assert (await task).status is RunStatus.SUCCEEDED
    assert forwarded == [job_id for job_id, _ in order]
    assert runner.on_supervisor_exit == forwarded.append
