"""A commit that marks a dataset for the round registry asks for one registry pass once
its outermost transaction commits, and the pass registers the round with no row."""

from __future__ import annotations

import asyncio
from contextlib import nullcontext
from uuid import uuid4

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_dataset_reads_api import (
    _complete_round,
    two_publications,  # noqa: F401  (fixture)
)
from test_round_registry_marks import FINISHED

from ge_api.db import background
from ge_api.db.tables import CompletedRound, RoundRegistryMark
from ge_api.services import round_registry_ask
from ge_api.services.completed_rounds import (
    mark_every_round_registry,
    mark_round_registry,
    register_completed_rounds,
)
from ge_api.services.round_registry_ask import set_round_registry_starter
from ge_api.testing import drain_score_queue


def _counting(asks: list[int], failures: int = 0):
    """A registry starter that records each ask and fails its first *failures*."""

    async def start() -> None:
        """Record the ask; fail while Temporal is still down."""
        asks.append(len(asks) + 1)
        if len(asks) <= failures:
            raise ConnectionError("temporal restarting")

    return start


async def test_a_committed_mark_registers_its_round_with_no_row_firing(
    session,
    two_publications,  # noqa: F811 (the imported fixture)
) -> None:
    """A projection marks the dataset, its commit asks, and the one pass the ask starts
    registers the round; the pass's own commits ask for no other pass."""
    dataset = two_publications["alpha"]
    await _complete_round(session, dataset, seed="wake", finished_at=FINISHED)
    passes: list[int] = []

    async def registry_pass() -> None:
        """Run the pass the registry workflow runs for an ask."""
        passes.append(await register_completed_rounds(session))

    set_round_registry_starter(registry_pass)
    try:
        await drain_score_queue(session)
        assert passes == []
        await session.commit()
        await background.drain_beside()
        await background.drain_beside()
    finally:
        set_round_registry_starter(None)

    assert len(passes) == 1
    registered = await session.scalar(
        sa.select(sa.func.count())
        .select_from(CompletedRound)
        .where(CompletedRound.dataset_id == dataset)
    )
    assert registered == 1


async def test_a_commit_asks_once_however_many_marks_it_wrote(
    session,
    two_publications,  # noqa: F811 (the imported fixture)
) -> None:
    """Two marking writes in one transaction ask once, and only after the commit."""
    asks: list[int] = []
    set_round_registry_starter(_counting(asks))
    try:
        await mark_every_round_registry(session)
        await mark_every_round_registry(session)
        await asyncio.sleep(0)
        assert asks == []
        await session.commit()
        await background.drain_beside()
    finally:
        set_round_registry_starter(None)
    assert asks == [1]


async def test_a_rolled_back_mark_asks_for_nothing(
    session,
    two_publications,  # noqa: F811 (the imported fixture)
) -> None:
    """A transaction that rolls back marked nothing, so it asks for nothing."""
    asks: list[int] = []
    set_round_registry_starter(_counting(asks))
    try:
        await mark_every_round_registry(session)
        await session.rollback()
        await session.commit()
        await background.drain_beside()
    finally:
        set_round_registry_starter(None)
    assert asks == []


async def test_a_released_savepoint_waits_for_the_outer_commit(
    session,
    two_publications,  # noqa: F811 (the imported fixture)
) -> None:
    """A family's savepoint release is not a commit: the ask goes out with the outer."""
    asks: list[int] = []
    set_round_registry_starter(_counting(asks))
    try:
        async with session.begin_nested():
            await mark_every_round_registry(session)
        await background.drain_beside()
        assert asks == []
        await session.commit()
        await background.drain_beside()
    finally:
        set_round_registry_starter(None)
    assert asks == [1]


async def test_a_family_no_dataset_pins_marks_nothing_and_asks_nothing(
    session,
    two_publications,  # noqa: F811 (the imported fixture)
) -> None:
    """A projection of a family outside every dataset writes no mark, so its commit
    starts no pass that would find nothing to register."""
    count = sa.select(sa.func.count()).select_from(RoundRegistryMark)
    before = await session.scalar(count)
    asks: list[int] = []
    set_round_registry_starter(_counting(asks))
    try:
        await mark_round_registry(session, "no-such-org", "no-such-family")
        await session.commit()
        await background.drain_beside()
    finally:
        set_round_registry_starter(None)
    assert (asks, await session.scalar(count)) == ([], before)


async def test_a_family_a_dataset_pins_asks_at_commit(
    session,
    two_publications,  # noqa: F811 (the imported fixture)
) -> None:
    """The projection's per-family writer asks as the start pass's writer does."""
    from ge_api.db.tables import CanonicalDatasetTask, Task

    task = await session.scalar(
        sa.select(Task)
        .join(CanonicalDatasetTask, CanonicalDatasetTask.task_id == Task.task_id)
        .where(CanonicalDatasetTask.dataset_id == two_publications["alpha"])
        .limit(1)
    )
    assert task is not None
    asks: list[int] = []
    set_round_registry_starter(_counting(asks))
    try:
        await mark_round_registry(session, task.org, task.name)
        await session.commit()
        await background.drain_beside()
    finally:
        set_round_registry_starter(None)
    assert asks == [1]


async def test_a_failed_ask_is_retried_until_it_succeeds(
    session,
    two_publications,  # noqa: F811 (the imported fixture)
    monkeypatch,
) -> None:
    """Temporal is down for a commit's ask; the retry asks again after its wait, and
    the commit itself never fails."""
    asks: list[int] = []
    set_round_registry_starter(_counting(asks, failures=1))
    monkeypatch.setattr(background, "FIRST_RETRY_WAIT", 0.0)
    try:
        await mark_every_round_registry(session)
        await session.commit()
        await background.drain_beside()
        await background.drain_beside()
    finally:
        set_round_registry_starter(None)
    assert asks == [1, 2]


async def test_a_process_starting_asks_once_while_a_mark_waits(isolated_engine) -> None:
    """A process died after its marking commit and before its ask went out; the next
    process to start finds the mark and asks for the pass that registers it."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as writer:
        writer.add(RoundRegistryMark(dataset_id=uuid4()))
        await writer.commit()
    asks: list[int] = []
    set_round_registry_starter(_counting(asks))
    try:
        round_registry_ask.ask_marked_beside(factory)
        await background.drain_beside()
    finally:
        set_round_registry_starter(None)
    assert asks == [1]


async def test_a_process_starting_with_no_mark_asks_for_nothing(
    isolated_engine,
) -> None:
    """With no mark waiting, the start pass reads the marks and starts no workflow."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    asks: list[int] = []
    set_round_registry_starter(_counting(asks))
    try:
        round_registry_ask.ask_marked_beside(factory)
        await background.drain_beside()
    finally:
        set_round_registry_starter(None)
    assert asks == []


async def test_a_failed_read_of_the_start_pass_is_retried(monkeypatch) -> None:
    """The database is down as the process starts, so its start pass cannot read the
    marks; the pass runs again after its wait and asks."""
    reads: list[int] = []

    async def marks_wait(_sessions) -> bool:
        """Count the read; fail while the database is still down."""
        reads.append(len(reads) + 1)
        if len(reads) == 1:
            raise ConnectionError("database restarting")
        return True

    asks: list[int] = []
    set_round_registry_starter(_counting(asks))
    monkeypatch.setattr(round_registry_ask, "marks_wait", marks_wait)
    monkeypatch.setattr(background, "FIRST_RETRY_WAIT", 0.0)
    try:
        round_registry_ask.ask_marked_beside(nullcontext)
        await background.drain_beside()
        await background.drain_beside()
    finally:
        set_round_registry_starter(None)
    assert (reads, asks) == ([1, 2], [1])
