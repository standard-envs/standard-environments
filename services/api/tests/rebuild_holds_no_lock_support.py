"""Helpers other tests import, kept after STA-107 deleted this file's tests."""

from __future__ import annotations

import asyncio
import threading
from uuid import uuid4

import sqlalchemy as sa
from analyze_board_support import _scored
from custom_benchmark_rounds_api_support import OWNER
from dataset_reads_api_support import CURATOR
from leaderboard_model_consistency_support import _save
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker
from test_analyze_board_public import _dataset, _group, _round

from ge_api.db.tables import (
    AnalyzeDatasetJudgeStats,
    AnalyzeDatasetStats,
    AnalyzeGroupStats,
    AnalyzeJudgeStats,
    CanonicalDatasetTask,
    CustomBenchmark,
    LeaderboardGroup,
    User,
)
from ge_api.services import analyze_parts, analyze_stats
from ge_api.services import leaderboard_model_groups as groups
from ge_api.services.group_owners import benchmark_owner
from ge_api.services.leaderboard_model_refresh import rebuild_model_group_settings
from ge_api.testing import drain_score_queue
from ge_core.ports.identity import Principal, Role

#: What a migration's ALTER needs on the table the build reads most (`5e7a1c9d2b4f`).
MIGRATED = "trial_outcomes"
#: The build's own tables it must not leave locked either: the ones it reads and stores.
READ = (MIGRATED, "trials", "run_groups", "analyze_group_stats", "analyze_board_parts")


def _pause_at(monkeypatch, module, name):
    """Make the plain function *module.name* wait for the test inside its thread;
    returns the event that says it began and the one that lets it go on."""
    began, release = threading.Event(), threading.Event()
    real = getattr(module, name)

    def paused(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
        """Say it began, wait to be released, then run the real function."""
        began.set()
        assert release.wait(120), "the test never released the compute step"
        return real(*args, **kwargs)

    monkeypatch.setattr(module, name, paused)
    return began, release


async def _held(engine: AsyncEngine) -> dict[str, object]:
    """What a second connection finds while a rebuild computes: the sessions left idle
    in a transaction, and the tables it could not lock exclusively within a second."""
    async with engine.connect() as probe:
        idle = await probe.scalar(
            sa.text(
                "SELECT count(*) FROM pg_stat_activity WHERE pid <> pg_backend_pid()"
                " AND datname = current_database() AND state = 'idle in transaction'"
            )
        )
    waits = [table for table in READ if await _locked(engine, table)]
    return {"idle in transaction": idle, "tables a migration would wait on": waits}


async def _locked(engine: AsyncEngine, table: str) -> bool:
    """Whether a second connection cannot lock *table* exclusively within a second."""
    async with engine.connect() as probe:
        await probe.execute(sa.text("SET lock_timeout = '1s'"))
        try:
            await probe.execute(sa.text(f"LOCK TABLE {table} IN ACCESS EXCLUSIVE MODE"))
        except DBAPIError:
            return True
    return False


async def _users(seed) -> None:
    """The users the fixtures write rows as, committed, since no fixture rolls back."""
    for user_id, role in ((OWNER, Role.CONTRIBUTOR), (CURATOR, Role.ADMIN)):
        seed.add(User(user_id=user_id, role=role, display_name=user_id))
    await seed.flush()


class Case:
    """One kind of step: what it runs, the plain function whose compute it pauses, and
    the boards whose marks it settles."""

    def __init__(self, factory, run, pause, boards, owner):  # noqa: ANN001
        """Keep the pieces a test drives the pass with."""
        self.factory, self.run, self.pause = factory, run, pause
        self.boards, self.owner = boards, owner


async def _benchmark_case(engine, monkeypatch, compute="group_statistics") -> Case:
    """A committed benchmark whose scored launch has a placeholder board and no stored
    document, as a first pass finds it; the pass pauses in *compute*."""
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as seed:
        await _users(seed)
        benchmark, _, _ = await _scored(seed)
        await drain_score_queue(seed, rebuild=False)
        await seed.commit()
    benchmark_id = benchmark.benchmark_id
    if compute == "judge_agreement":
        monkeypatch.setattr(analyze_stats, "_judge_values", lambda _: ([1], set()))
        monkeypatch.setattr(analyze_stats, "judge_agreement", lambda *_: {"n": 1})
    pause = _pause_at(monkeypatch, analyze_stats, compute)

    async def boards() -> list:
        """The benchmark's group boards."""
        async with factory() as session:
            return list(
                await session.scalars(
                    sa.select(AnalyzeGroupStats.board_id).where(
                        AnalyzeGroupStats.benchmark_id == benchmark_id
                    )
                )
            )

    return Case(
        factory,
        lambda: analyze_stats.rebuild_benchmark(factory, benchmark_id),
        pause,
        boards,
        ("benchmark", benchmark_id),
    )


async def _dataset_case(engine, monkeypatch, rounds: bool = False) -> Case:
    """A published dataset with a saved group and no board; the pass pauses in the
    group's compute, or once it has scored the marked rounds header when *rounds*."""
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as seed:
        await _users(seed)
        dataset, members, _ = await _dataset(seed)
        await _group(seed, dataset, members)
        await _round(seed, members)
        # No app component is seeded, so no member may name an app at commit.
        await seed.execute(sa.update(CanonicalDatasetTask).values(app_identities=[]))
        if rounds:
            await analyze_stats.backfill_dataset_headers(factory)
        await drain_score_queue(seed, rebuild=False)
        await seed.commit()
    pause = (
        _pause_async(monkeypatch, analyze_stats, "dataset_rounds_for_store", after=True)
        if rounds
        else _pause_at(monkeypatch, analyze_stats, "group_statistics")
    )

    async def boards() -> list:
        """The dataset's group boards."""
        async with factory() as session:
            return list(
                await session.scalars(
                    sa.select(AnalyzeDatasetStats.board_id).where(
                        AnalyzeDatasetStats.dataset_id == dataset
                    )
                )
            )

    return Case(
        factory,
        lambda: analyze_stats.rebuild_dataset(factory, dataset),
        pause,
        boards,
        ("dataset", dataset),
    )


async def _setup_case(engine, monkeypatch) -> Case:
    """A benchmark's model setup saved and committed, so its build is owed; the pass
    pauses in the build's compute."""
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as seed:
        await _users(seed)
        benchmark, tasks, _ = await _scored(seed)
        await drain_score_queue(seed, rebuild=False)
        principal = Principal(user_id=OWNER, role=Role.CONTRIBUTOR)
        owner = groups.ModelGroupOwner(benchmark.benchmark_id, principal, benchmark)
        await _save(seed, owner, tasks)
        await seed.commit()
    owner_id = benchmark.benchmark_id
    pause = _pause_at(monkeypatch, analyze_stats, "group_statistics")

    async def boards() -> list:
        """A setup's boards are not read here."""
        return []

    return Case(
        factory,
        lambda: rebuild_model_group_settings(factory, "benchmark", owner_id),
        pause,
        boards,
        ("benchmark", owner_id),
    )


async def _case(step, engine, monkeypatch) -> Case:
    """The case that pauses the compute of *step*."""
    if step == "dataset group":
        return await _dataset_case(engine, monkeypatch)
    if step == "setup":
        return await _setup_case(engine, monkeypatch)
    compute = "judge_agreement" if step == "judge" else "group_statistics"
    return await _benchmark_case(engine, monkeypatch, compute)


async def _state(case: Case) -> tuple[set, set]:
    """The boards still marked and the boards holding a stored document."""
    ids = await case.boards()
    async with case.factory() as session:
        marked = await analyze_parts.marks_of(session, ids)
        stored = await analyze_parts.read_documents(session, ids)
    return set(marked), set(stored)


async def _meanwhile(case: Case, act):
    """Run the pass and, while it is paused in its compute, *act*; the pass's result."""
    began, release = case.pause
    rebuilding = asyncio.create_task(case.run())
    waiting = asyncio.create_task(asyncio.to_thread(began.wait, 120))
    try:
        await asyncio.wait({rebuilding, waiting}, return_when=asyncio.FIRST_COMPLETED)
        if rebuilding.done():
            rebuilding.result()
        assert began.is_set(), "the step never computed"
        found = await act()
    finally:
        began.set()
        release.set()
    return found, await asyncio.wait_for(rebuilding, 60)


async def _save_benchmark(case: Case) -> None:
    """A member change commits, as the route's save does: it marks every board's
    definition."""
    async with case.factory() as session:
        benchmark = await session.get(CustomBenchmark, case.owner[1])
        await analyze_stats.mark_member_boards(session, benchmark)
        await session.commit()


async def _save_dataset_group(case: Case) -> None:
    """A group save commits, as the route's does: it marks the group's definition."""
    async with case.factory() as session:
        await analyze_stats.mark_dataset_boards(session, case.owner[1])
        await session.commit()


async def _data_arrives(case: Case) -> None:
    """A change in the scores commits, as a drain's does: it marks the boards data."""
    async with case.factory() as session:
        await analyze_parts.mark_boards(
            session, await case.boards(), analyze_parts.DATA
        )
        await session.commit()


def _pair_by_board(monkeypatch) -> None:
    """Pair one value per board the judge reads, so a pairing counts its boards."""
    monkeypatch.setattr(
        analyze_stats,
        "_judge_values",
        lambda docs: ([1] * len(docs), set(range(len(docs)))),
    )
    monkeypatch.setattr(analyze_stats, "judge_agreement", lambda v: {"n": len(v)})


async def _removal_benchmark(engine, monkeypatch) -> tuple[Case, object, object]:
    """A benchmark with two saved groups and no judge row, its pass paused in the
    pairing; returns the case, the removal of the second group, and the judge's read."""
    _pair_by_board(monkeypatch)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as seed:
        await _users(seed)
        benchmark, _, _ = await _scored(seed)
        await drain_score_queue(seed, rebuild=False)
        saved = [uuid4(), uuid4()]
        for position, group_id in enumerate(saved):
            # As the untouched benchmark's own group: it compares every scored trial.
            definition = {
                "group_id": str(group_id),
                "name": f"g{position}",
                "legacy": True,
            }
            row = benchmark_owner(benchmark).row(group_id, position, definition)
            seed.add(row)
        await seed.flush()
        await analyze_stats.mark_saved_groups(seed, benchmark, set(saved))
        await seed.commit()
    benchmark_id = benchmark.benchmark_id
    pause = _pause_at(monkeypatch, analyze_stats, "judge_agreement")

    async def remove() -> None:
        """Remove the second group as a save does, with no surviving group changed."""
        async with factory() as session:
            await session.execute(
                sa.delete(LeaderboardGroup).where(LeaderboardGroup.group_id == saved[1])
            )
            held = await session.get(CustomBenchmark, benchmark_id)
            assert held is not None
            await analyze_stats.mark_saved_groups(session, held, set())
            await session.commit()

    async def judged() -> int | None:
        """The boards the stored pairing counted, None while there is no judge row."""
        async with factory() as session:
            row = await session.get(AnalyzeJudgeStats, benchmark_id)
            if row is None:
                return None
            documents = await analyze_parts.read_documents(session, [row.board_id])
            return documents[row.board_id]["n"]

    case = Case(
        factory,
        lambda: analyze_stats.rebuild_benchmark(factory, benchmark_id),
        pause,
        lambda: _no_boards(),
        ("benchmark", benchmark_id),
    )
    return case, remove, judged


async def _removal_dataset(engine, monkeypatch) -> tuple[Case, object, object]:
    """As `_removal_benchmark` for a published dataset with two public groups."""
    _pair_by_board(monkeypatch)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as seed:
        await _users(seed)
        dataset, members, _ = await _dataset(seed)
        saved = [await _group(seed, dataset, members) for _ in range(2)]
        await _round(seed, members)
        await seed.execute(sa.update(CanonicalDatasetTask).values(app_identities=[]))
        await drain_score_queue(seed, rebuild=False)
        await seed.commit()
    pause = _pause_at(monkeypatch, analyze_stats, "judge_agreement")

    async def remove() -> None:
        """Remove the second group as a save does, with no surviving group changed."""
        async with factory() as session:
            await session.execute(
                sa.delete(LeaderboardGroup).where(LeaderboardGroup.group_id == saved[1])
            )
            await analyze_stats.mark_dataset_boards(session, dataset, set())
            await session.commit()

    async def judged() -> int | None:
        """The boards the stored pairing counted, None while there is no judge row."""
        async with factory() as session:
            row = await session.get(AnalyzeDatasetJudgeStats, dataset)
            if row is None:
                return None
            documents = await analyze_parts.read_documents(session, [row.board_id])
            return documents[row.board_id]["n"]

    case = Case(
        factory,
        lambda: analyze_stats.rebuild_dataset(factory, dataset),
        pause,
        lambda: _no_boards(),
        ("dataset", dataset),
    )
    return case, remove, judged


async def _no_boards() -> list:
    """The removal cases read no group boards."""
    return []


async def _move_group_boards(case: Case, section: str) -> None:
    """Rewrite *section* of each group board, as its group's rebuild meanwhile does."""
    kind, owner = case.owner
    table, key = (
        (AnalyzeGroupStats, AnalyzeGroupStats.benchmark_id)
        if kind == "benchmark"
        else (AnalyzeDatasetStats, AnalyzeDatasetStats.dataset_id)
    )
    async with case.factory() as session:
        for stats in await session.scalars(sa.select(table).where(key == owner)):
            if section in ("trial_ids", "run_group_ids"):
                # The row's own list gains an id, its parts unmoved.
                setattr(stats, section, [*getattr(stats, section), uuid4()])
                continue
            document = await analyze_parts.read_document(session, stats.board_id)
            # A list gains a copy of its first entry, so its part's content moves.
            if section == "moved":
                document[section] = 1
            else:
                document[section] = [*document[section], document[section][0]]
            await analyze_parts.store_parts(session, stats.board_id, document)
        await session.commit()


def _pause_async(
    monkeypatch, module, name, after: bool = False
) -> tuple[threading.Event, threading.Event]:
    """Make the coroutine function *module.name* wait for the test, before it runs or,
    when *after*, once it returns; returns the began event and the release event."""
    began, release = threading.Event(), threading.Event()
    real = getattr(module, name)

    async def paused(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
        """Say it began and wait to be released; the real function runs first
        when *after*."""
        built = await real(*args, **kwargs) if after else None
        began.set()
        assert await asyncio.to_thread(release.wait, 120), "the test never released"
        return built if after else await real(*args, **kwargs)

    monkeypatch.setattr(module, name, paused)
    return began, release
