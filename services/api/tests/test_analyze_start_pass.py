"""The start pass every process runs: it starts each owner still owing a pass, and a
failed start or scan arms one retry of the whole pass on a doubling wait."""

import asyncio
import logging
import re
from contextlib import nullcontext
from uuid import uuid4

from sqlalchemy.ext.asyncio import async_sessionmaker
from test_analyze_board_marks import _starter_down_for

from ge_api.db import background
from ge_api.services import (
    analyze_parts,
    analyze_rebuild,
    analyze_stats,
    public_benchmarks,
)
from ge_api.services.analyze_rebuild import request_rebuilds


def _start_pass_reads(monkeypatch, owing: set[tuple], failures: int = 0) -> list[int]:
    """Give the start pass a scan that finds *owing* after failing its first *failures*
    reads, as a database restart does; returns one entry per read."""
    reads: list[int] = []

    async def scan(_session, owed=False):
        """Count the read; fail while the database is still down."""
        reads.append(len(reads) + 1)
        if len(reads) <= failures:
            raise ConnectionError("database restarting")
        return set(owing)

    monkeypatch.setattr(analyze_stats, "marked_owners", scan)
    monkeypatch.setattr(public_benchmarks, "behind_listings", _no_listing_behind)
    monkeypatch.setattr(analyze_rebuild, "_sessions", nullcontext, raising=False)
    return reads


async def _no_listing_behind(_session) -> set[tuple]:
    """The start pass's listing read, finding every listing current."""
    return set()


async def test_a_failed_start_keeps_the_mark_and_the_start_pass_retries_it(
    isolated_engine, monkeypatch
):
    """The commit's start fails and the mark stays; the process's start pass runs again
    after its wait and starts the owner still owing a pass."""
    tried: list[tuple] = []
    monkeypatch.setattr(analyze_rebuild, "_starter", _starter_down_for(tried, 1))
    monkeypatch.setattr(background, "FIRST_RETRY_WAIT", 0.0)
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    board, owner, other = uuid4(), ("benchmark", uuid4()), ("dataset", uuid4())
    first, second = sorted([owner, other])
    _start_pass_reads(monkeypatch, {first})
    async with factory() as session:
        await analyze_parts.mark_boards(session, [board])
        request_rebuilds(session, [owner, other], run_finished=True)
        await session.commit()
    async with factory() as session:
        assert board in await analyze_parts.marks_of(session, [board])
    await background.drain_beside()
    await background.drain_beside()
    assert tried == [(*first, True), (*second, True), (*first, False)]


async def test_many_failed_starts_leave_one_retry_task(monkeypatch):
    """An outage fails every owner's start; the process waits on one retry of its start
    pass, not a task per owner, and the marks keep each owner's work."""
    tried: list[tuple] = []
    monkeypatch.setattr(analyze_rebuild, "_starter", _starter_down_for(tried, 10_000))
    monkeypatch.setattr(background, "FIRST_RETRY_WAIT", 3600.0)
    owners = [("benchmark", uuid4()) for _ in range(50)]
    _start_pass_reads(monkeypatch, set(owners))
    analyze_rebuild.start_rebuilds(owners)
    for _ in range(3):
        await asyncio.sleep(0)
    loop = asyncio.get_running_loop()
    waiting = [task for task in background._running if task.get_loop() is loop]
    await background.stop_beside()
    assert (len(tried), len(waiting)) == (50, 1)


async def test_a_failed_scan_of_the_start_pass_is_retried(monkeypatch):
    """The database is down as the process starts, so its start pass cannot read the
    marks; the pass runs again after its wait and starts the owner it finds."""
    tried: list[tuple] = []
    monkeypatch.setattr(analyze_rebuild, "_starter", _starter_down_for(tried, 0))
    monkeypatch.setattr(background, "FIRST_RETRY_WAIT", 0.0)
    owner = ("dataset", uuid4())
    reads = _start_pass_reads(monkeypatch, {owner}, failures=1)
    analyze_rebuild.ask_owed_beside(nullcontext)
    await background.drain_beside()
    await background.drain_beside()
    assert (reads, tried) == ([1, 2], [(*owner, False)])


async def test_a_start_failing_while_the_retry_runs_runs_the_pass_once_more(
    monkeypatch,
):
    """A writer's start fails while the retry's pass runs, after its read missed that
    writer's mark; the retry runs the pass once more and starts the writer's owner."""
    tried: list[tuple] = []
    monkeypatch.setattr(analyze_rebuild, "_starter", _starter_down_for(tried, 0))
    monkeypatch.setattr(background, "FIRST_RETRY_WAIT", 0.0)
    owner, reads = ("dataset", uuid4()), []

    async def scan(_session, owed=False):
        """The first read misses the writer's mark, whose start then fails."""
        reads.append(len(reads) + 1)
        if len(reads) == 1:
            analyze_rebuild._retry_start_pass()
            return set()
        return {owner}

    monkeypatch.setattr(analyze_stats, "marked_owners", scan)
    monkeypatch.setattr(public_benchmarks, "behind_listings", _no_listing_behind)
    monkeypatch.setattr(analyze_rebuild, "_sessions", nullcontext, raising=False)
    analyze_rebuild._retry_start_pass()
    await background.drain_beside()
    await background.drain_beside()
    assert (reads, tried) == ([1, 2], [(*owner, False)])


async def test_the_start_pass_retry_doubles_its_wait(monkeypatch, caplog):
    """Temporal stays down through three passes; each retry waits twice as long as the
    one before it, so a long outage costs fewer and fewer passes."""
    tried: list[tuple] = []
    monkeypatch.setattr(analyze_rebuild, "_starter", _starter_down_for(tried, 3))
    monkeypatch.setattr(background, "FIRST_RETRY_WAIT", 0.001)
    _start_pass_reads(monkeypatch, {("benchmark", uuid4())})
    caplog.set_level(logging.WARNING, logger=background.__name__)
    analyze_rebuild.ask_owed_beside(nullcontext)
    await background.drain_beside()
    await background.drain_beside()
    waits = re.findall(r"retry after ([0-9.]+) s failed", caplog.text)
    assert (len(tried), waits) == (4, ["0.001", "0.002"])


def test_the_rebuild_pass_result_is_defined_beside_the_rebuild_contract():
    """`RebuildPass` lives in `analyze_rebuild`, which starts and runs passes, and part
    storage (`analyze_parts`) no longer carries it."""
    # Review (PR 04b, a placement test checks no behavior) does not hold: the move is
    # the change, this was red before it, and a re-export from `analyze_parts` would
    # state the fact twice (Code rule 3).
    assert (
        analyze_rebuild.RebuildPass.__module__,
        hasattr(analyze_parts, "RebuildPass"),
    ) == (
        analyze_rebuild.__name__,
        False,
    )
