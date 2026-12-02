"""A commit that marks a dataset for the round registry asks for one registry pass once
its outermost transaction commits, and the pass registers the round with no row."""

from __future__ import annotations

import asyncio
from contextlib import nullcontext

import sqlalchemy as sa
from dataset_reads_api_support import (
    _complete_round,
    two_publications,  # noqa: F401  (fixture)
)
from sqlalchemy.ext.asyncio import async_sessionmaker
from round_registry_marks_support import FINISHED

from ge_api import cli
from ge_api.db import background
from ge_api.db.tables import CompletedRound, RoundRegistryMark
from ge_api.services import completed_rounds, round_registry_ask
from ge_api.services.analyze_rebuild import RebuildPass
from ge_api.services.completed_rounds import (
    mark_every_round_registry,
    mark_round_registry,
    register_completed_rounds,
)
from ge_api.services.round_registry_ask import set_round_registry_starter
from ge_api.testing import drain_score_queue, worker_sessions


def _counting(asks: list[int], failures: int = 0):
    """A registry starter that records each ask and fails its first *failures*."""

    async def start() -> None:
        """Record the ask; fail while Temporal is still down."""
        asks.append(len(asks) + 1)
        if len(asks) <= failures:
            raise ConnectionError("temporal restarting")

    return start


async def _settle(session) -> None:
    """Commit the fixture with no starter set. The commit's score drain skips its
    unscored families and marks their datasets before a test counts asks and marks."""
    await session.commit()




def _cli_marking_command(session, monkeypatch) -> None:
    """Make `controlled-taxonomy-status` a command that projects the round and commits,
    with the board passes skipped and `_main`'s sessions on the test's connection."""

    async def command(_args) -> int:
        """Project the round and commit, as a command's marking write does."""
        await drain_score_queue(session)
        await session.commit()
        return 0

    async def rebuild(_sessions, _kind, _owner_id) -> RebuildPass:
        """Skip the board passes the projection asked; these tests count rounds."""
        return RebuildPass()

    async def dispose() -> None:
        """The test's engine stays open."""

    monkeypatch.setattr(cli, "_run_controlled_taxonomy_status", command)
    monkeypatch.setattr(cli, "rebuild_owner", rebuild)
    monkeypatch.setattr(cli, "get_sessionmaker", lambda: worker_sessions(session))
    monkeypatch.setattr(cli, "dispose_engine", dispose)
    monkeypatch.setattr(cli, "_asked_passes", set())
    monkeypatch.setattr(cli, "_registry_asked", False)


async def _count(session, table, dataset) -> int:
    """Count *table*'s rows for *dataset*."""
    return await session.scalar(
        sa.select(sa.func.count()).select_from(table).where(table.dataset_id == dataset)
    )


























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
