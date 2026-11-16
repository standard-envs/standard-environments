"""The run group consumer: served by committed events, spaced after work, and silent
when idle."""

import asyncio
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker

from ge_api.db.tables import RunGroupSummaryAsk
from ge_api.services import ask_consumer
from ge_api.services import run_group_summaries as summaries
from ge_api.services.task_share_invalidation import TaskShareAuthorizationListener
from ge_api.services.worker_wakes import LIVE_CHANNEL, WorkerWakes

#: The deadline of every wait that only notices a consumer that never woke.
#: 2026-11-15 17:42 UTC, load 103: the pass ran after a 3 s wait expired.
WAKE_DEADLINE_SECONDS = 30.0
# Review: "remove the dated incident" was shown invalid: Code rule 12 keeps a limit's
# incident and date beside its constant.


class Queue:
    """A stand-in `drain_asks` that answers from what the test asked."""

    def __init__(self, *, failures: int = 0) -> None:
        """Start with nothing asked; fail the first *failures* passes that find work."""
        self.outstanding = 0
        self.failures = failures
        self.passes: list[float] = []
        self.ran = asyncio.Event()

    async def drain(self, _factory) -> tuple[bool, bool]:
        """Record a pass over what is asked, keeping it when the pass fails."""
        worked = self.outstanding > 0
        if worked:
            self.passes.append(asyncio.get_running_loop().time())
        failed = worked and self.failures > 0
        if failed:
            self.failures -= 1
        else:
            self.outstanding = 0
        self.ran.set()
        return worked, failed

    async def ran_once_more(self) -> None:
        """Wait for the next pass, failing at the wake deadline."""
        self.ran.clear()
        await asyncio.wait_for(self.ran.wait(), WAKE_DEADLINE_SECONDS)


@pytest.fixture
def wakes(monkeypatch) -> WorkerWakes:
    """A listener that is up, with worker start's own ask stubbed out."""
    wakes = WorkerWakes()
    wakes.resync()
    monkeypatch.setattr(ask_consumer, "worker_wakes", wakes)
    monkeypatch.setattr(summaries, "ask_for_stale_rows", AsyncMock())
    monkeypatch.setattr(summaries, "SPACING_SECONDS", 0.05)
    return wakes


def _notify(wakes: WorkerWakes) -> None:
    """Deliver one committed ask's notice."""
    wakes.receive(None, 0, LIVE_CHANNEL, summaries.SUMMARY_SUBJECT)


def _start(monkeypatch, queue: Queue, stop: asyncio.Event) -> asyncio.Task[None]:
    """Run the production loop over the stand-in queue."""
    monkeypatch.setattr(summaries, "drain_asks", queue.drain)
    return asyncio.create_task(summaries.run_group_summaries(object(), stop))


async def test_fifty_asks_cost_one_pass_now_and_one_after_the_gap(
    monkeypatch, wakes
) -> None:
    """The first ask is served at once; the rest share one pass after the gap."""
    queue, stop = Queue(), asyncio.Event()
    running = _start(monkeypatch, queue, stop)
    await queue.ran_once_more()
    try:
        queue.outstanding = 1
        _notify(wakes)
        await queue.ran_once_more()
        queue.outstanding = 50
        for _ in range(50):
            _notify(wakes)
        await asyncio.sleep(0)
        assert len(queue.passes) == 1
        await queue.ran_once_more()
        assert len(queue.passes) == 2
        assert queue.passes[1] - queue.passes[0] >= summaries.SPACING_SECONDS
    finally:
        stop.set()
        await asyncio.wait_for(running, 1)


async def test_asks_left_at_start_finish_with_no_new_event(monkeypatch, wakes) -> None:
    """A restart drains what the last process left."""
    queue, stop = Queue(), asyncio.Event()
    queue.outstanding = 3
    running = _start(monkeypatch, queue, stop)
    try:
        await queue.ran_once_more()
        assert queue.outstanding == 0
    finally:
        stop.set()
        await asyncio.wait_for(running, 1)


async def test_a_reconnect_drains_what_a_lost_notice_left(monkeypatch, wakes) -> None:
    """A drop stops the passes, and reconnecting reads the queue with no timer."""
    queue, stop = Queue(), asyncio.Event()
    running = _start(monkeypatch, queue, stop)
    await queue.ran_once_more()
    try:
        wakes.disconnect()
        await asyncio.sleep(0)
        queue.outstanding = 2
        await asyncio.sleep(0.01)
        assert queue.passes == []
        wakes.resync()
        await queue.ran_once_more()
        assert queue.outstanding == 0
    finally:
        stop.set()
        await asyncio.wait_for(running, 1)


async def test_an_idle_queue_waits_with_no_timer(monkeypatch, wakes) -> None:
    """With nothing asked the only wait is for an event."""
    queue, stop = Queue(), asyncio.Event()
    delays: list[float | None] = []
    wait = ask_consumer.wait_for_change

    async def waiting(changed, stopped, delay):
        """Record the deadline the consumer sets."""
        delays.append(delay)
        await wait(changed, stopped, delay)

    monkeypatch.setattr(ask_consumer, "wait_for_change", waiting)
    running = _start(monkeypatch, queue, stop)
    await queue.ran_once_more()
    await asyncio.sleep(0)
    stop.set()
    await asyncio.wait_for(running, 1)

    assert delays == [None]


async def test_a_failed_pass_retries_on_a_backoff_that_grows(
    monkeypatch, wakes
) -> None:
    """A failure is the one case with a deadline, and it waits rather than spins."""
    queue, stop = Queue(failures=2), asyncio.Event()
    queue.outstanding = 1
    rests: list[float] = []

    async def resting(_stopped, seconds):
        """Record the backoff and retry at once."""
        rests.append(seconds)
        await asyncio.sleep(0)

    monkeypatch.setattr(ask_consumer, "rest", resting)
    running = _start(monkeypatch, queue, stop)
    await queue.ran_once_more()
    await queue.ran_once_more()
    await queue.ran_once_more()
    stop.set()
    await asyncio.wait_for(running, 1)

    assert rests[:2] == [1.0, 2.0]
    assert queue.outstanding == 0


async def test_asks_during_a_backoff_wait_for_it(monkeypatch, wakes) -> None:
    """A failing group is never retried at wake speed, however busy the queue is."""
    monkeypatch.setattr(ask_consumer, "FIRST_BACKOFF_SECONDS", 0.3)
    queue, stop = Queue(failures=1), asyncio.Event()
    queue.outstanding = 1
    running = _start(monkeypatch, queue, stop)
    try:
        await queue.ran_once_more()
        queue.ran.clear()
        for _ in range(5):
            _notify(wakes)
            await asyncio.sleep(0.02)
        await asyncio.wait_for(queue.ran.wait(), WAKE_DEADLINE_SECONDS)
        assert queue.passes[1] - queue.passes[0] >= 0.3
    finally:
        stop.set()
        await asyncio.wait_for(running, 1)


async def test_a_committed_ask_wakes_the_consumer_and_clears(
    isolated_engine, monkeypatch
) -> None:
    """The trigger's notice reaches the consumer through a real listener and commit."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    wakes = WorkerWakes()
    monkeypatch.setattr(ask_consumer, "worker_wakes", wakes)
    listener = TaskShareAuthorizationListener(
        isolated_engine.url.render_as_string(hide_password=False),
        channels={LIVE_CHANNEL: wakes.receive},
        on_reconnect=(wakes.resync,),
        on_disconnect=(wakes.disconnect,),
    )
    await listener.start()
    assert listener.connected
    wakes.resync()
    stop = asyncio.Event()
    drained = asyncio.Event()
    drain = summaries.drain_asks

    async def draining(factory_):
        """Report each pass that found an ask."""
        result = await drain(factory_)
        if result[0]:
            drained.set()
        return result

    monkeypatch.setattr(summaries, "drain_asks", draining)
    running = asyncio.create_task(summaries.run_group_summaries(factory, stop))
    try:
        async with factory() as session, session.begin():
            session.add(RunGroupSummaryAsk(group_id=uuid4()))
        await asyncio.wait_for(drained.wait(), WAKE_DEADLINE_SECONDS)
        async with factory() as session:
            left = await session.scalar(
                sa.select(sa.func.count()).select_from(RunGroupSummaryAsk)
            )
        assert left == 0
    finally:
        stop.set()
        await asyncio.wait_for(running, 3)
        await listener.close()


async def test_concurrent_commits_in_one_group_never_wait_on_each_other(
    isolated_engine,
) -> None:
    """Eight open transactions all append for one group before any of them commits."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    group_id = uuid4()
    all_in = asyncio.Barrier(8)

    async def job_end() -> None:
        """Append, then hold the transaction open until every other has appended."""
        async with factory() as session, session.begin():
            session.add(RunGroupSummaryAsk(group_id=group_id))
            await session.flush()
            await all_in.wait()

    await asyncio.wait_for(asyncio.gather(*(job_end() for _ in range(8))), 5)

    async with factory() as session, session.begin():
        await session.execute(
            sa.delete(RunGroupSummaryAsk).where(RunGroupSummaryAsk.group_id == group_id)
        )
