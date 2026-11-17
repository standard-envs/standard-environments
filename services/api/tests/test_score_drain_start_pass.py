"""The drain's start pass: each process that can ask for the drain asks once at start
when a change waits, and a failed start or read arms one retry of that pass."""

import asyncio
from contextlib import nullcontext

from test_score_drain import _write_both, world  # noqa: F401 -- the shared fixture

from ge_api.db import background
from ge_api.services import score_drain, score_projection


def _starter_down_for(tried: list[int], failures: int):
    """A drain starter that fails its first *failures* calls, recording every call."""

    async def start() -> None:
        """Record the call; fail while Temporal is still down."""
        tried.append(len(tried) + 1)
        if len(tried) <= failures:
            raise ConnectionError("temporal restarting")

    return start


async def test_a_failed_start_is_retried_until_it_succeeds(world, monkeypatch):  # noqa: F811
    """A commit queues scores and its drain start fails; the process's start pass runs
    again after its wait, finds the change still waiting and starts the drain."""
    factory, tasks, group = world
    tried: list[int] = []
    monkeypatch.setattr(score_drain, "_starter", _starter_down_for(tried, 1))
    monkeypatch.setattr(score_drain, "_sessions", factory, raising=False)
    monkeypatch.setattr(background, "FIRST_RETRY_WAIT", 0.0)
    await _write_both(factory, tasks, group)
    await background.drain_beside()
    await background.drain_beside()
    assert tried == [1, 2]
    assert await score_projection.queue_waits(factory)


async def test_many_failed_starts_leave_one_retry_task(monkeypatch):
    """An outage fails every commit's start; the process waits on one retry of its start
    pass, since one drain takes everything that waits."""
    tried: list[int] = []
    monkeypatch.setattr(score_drain, "_starter", _starter_down_for(tried, 10_000))
    monkeypatch.setattr(score_drain, "_sessions", nullcontext, raising=False)
    monkeypatch.setattr(background, "FIRST_RETRY_WAIT", 3600.0)
    for _ in range(50):
        score_drain.start_score_drain()
    for _ in range(3):
        await asyncio.sleep(0)
    loop = asyncio.get_running_loop()
    waiting = [task for task in background._running if task.get_loop() is loop]
    await background.stop_beside()
    assert (len(tried), len(waiting)) == (50, 1)


async def test_a_process_starting_asks_once_while_a_change_waits(world, monkeypatch):  # noqa: F811
    """A process that died after its commit left a change queued with no drain asked;
    the next process to start asks for it once."""
    factory, tasks, group = world
    tried: list[int] = []
    monkeypatch.setattr(score_drain, "_starter", _starter_down_for(tried, 0))
    monkeypatch.setattr(score_drain, "_sessions", None, raising=False)
    await _write_both(factory, tasks, group)
    await background.drain_beside()
    tried.clear()
    score_drain.ask_waiting_beside(factory)
    await background.drain_beside()
    assert tried == [1]


async def test_a_failed_start_up_projection_still_runs_the_start_pass(
    world,  # noqa: F811
    monkeypatch,
):
    """The score worker's start-up projection fails and leaves a change queued; its
    start pass still runs once the projection ends, and starts the drain."""
    factory, tasks, group = world
    tried: list[int] = []
    monkeypatch.setattr(score_drain, "_starter", _starter_down_for(tried, 0))
    monkeypatch.setattr(score_drain, "_sessions", None, raising=False)
    await _write_both(factory, tasks, group)
    await background.drain_beside()
    tried.clear()

    async def projection() -> None:
        """Fail as the start-up projection does when the database drops mid-pass."""
        raise ConnectionError("database restarting")

    score_drain.ask_waiting_beside(factory, asyncio.ensure_future(projection()))
    await background.drain_beside()
    assert tried == [1]


async def test_a_process_starting_with_nothing_queued_asks_for_nothing(
    world,  # noqa: F811
    monkeypatch,
):
    """With no change waiting, the start pass reads the queue and starts no drain."""
    factory, _tasks, _group = world
    tried: list[int] = []
    monkeypatch.setattr(score_drain, "_starter", _starter_down_for(tried, 0))
    monkeypatch.setattr(score_drain, "_sessions", None, raising=False)
    score_drain.ask_waiting_beside(factory)
    await background.drain_beside()
    assert tried == []


async def test_a_failed_read_of_the_start_pass_is_retried(monkeypatch):
    """The database is down as the process starts, so its start pass cannot read the
    queue; the pass runs again after its wait and starts the drain."""
    tried: list[int] = []
    reads: list[int] = []

    async def waits(_sessions) -> bool:
        """Count the read; fail while the database is still down."""
        reads.append(len(reads) + 1)
        if len(reads) == 1:
            raise ConnectionError("database restarting")
        return True

    monkeypatch.setattr(score_drain, "_starter", _starter_down_for(tried, 0))
    monkeypatch.setattr(score_drain, "_sessions", None, raising=False)
    monkeypatch.setattr(score_projection, "queue_waits", waits)
    monkeypatch.setattr(background, "FIRST_RETRY_WAIT", 0.0)
    score_drain.ask_waiting_beside(nullcontext)
    await background.drain_beside()
    await background.drain_beside()
    assert (reads, tried) == ([1, 2], [1])
