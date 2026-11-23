"""An Analyze rebuild computes with no transaction open, so a migration's ALTER never
waits on it, and skips the store when a mark it saw is gone or a definition moved."""

from __future__ import annotations

import asyncio
import threading

import pytest
import sqlalchemy as sa
from sqlalchemy import event
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker
from test_analyze_board import _scored
from test_analyze_board_public import _dataset, _group, _round
from test_custom_benchmark_rounds_api import OWNER
from test_dataset_reads_api import CURATOR
from test_leaderboard_model_consistency import _save

from ge_api.db.tables import (
    AnalyzeDatasetStats,
    AnalyzeGroupStats,
    CanonicalDatasetTask,
    CustomBenchmark,
    User,
)
from ge_api.services import analyze_parts, analyze_stats
from ge_api.services import leaderboard_model_groups as groups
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
        assert release.wait(30), "the test never released the compute step"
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
    waits = []
    for table in READ:
        async with engine.connect() as probe:
            await probe.execute(sa.text("SET lock_timeout = '1s'"))
            try:
                await probe.execute(
                    sa.text(f"LOCK TABLE {table} IN ACCESS EXCLUSIVE MODE")
                )
            except DBAPIError:
                waits.append(table)
    return {"idle in transaction": idle, "tables a migration would wait on": waits}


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


async def _dataset_case(engine, monkeypatch) -> Case:
    """A published dataset with a saved group and no board; the pass pauses in the
    group's compute."""
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as seed:
        await _users(seed)
        dataset, members, _ = await _dataset(seed)
        await _group(seed, dataset, members)
        await _round(seed, members)
        # No app component is seeded, so no member may name an app at commit.
        await seed.execute(sa.update(CanonicalDatasetTask).values(app_identities=[]))
        await drain_score_queue(seed, rebuild=False)
        await seed.commit()
    pause = _pause_at(monkeypatch, analyze_stats, "group_statistics")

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
    try:
        assert await asyncio.to_thread(began.wait, 30), "the step never computed"
        found = await act()
    finally:
        release.set()
    return found, await asyncio.wait_for(rebuilding, 60)


@pytest.mark.parametrize("step", ["group", "judge", "dataset group", "setup"])
async def test_a_rebuild_computing_holds_no_transaction(
    isolated_engine, monkeypatch, step
):
    """A pass paused inside a step's compute leaves no session idle in a transaction and
    no table it reads locked, so the migration's lock request gets in at once."""
    case = await _case(step, isolated_engine, monkeypatch)
    found, _ = await _meanwhile(case, lambda: _held(isolated_engine))
    assert found == {"idle in transaction": 0, "tables a migration would wait on": []}


@pytest.mark.parametrize("step", ["group", "dataset group"])
async def test_a_pass_no_mark_moved_during_stores_and_clears_its_mark(
    isolated_engine, monkeypatch, step
):
    """With no save meanwhile the boards are stored and their marks gone."""
    case = await _case(step, isolated_engine, monkeypatch)
    boards = set(await case.boards())
    assert (await _state(case))[0] == boards

    async def nothing() -> None:
        """No writer runs."""

    _, passed = await _meanwhile(case, nothing)
    assert not passed.again
    assert await _state(case) == (set(), boards)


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


@pytest.mark.parametrize(
    ("step", "save"),
    [("group", _save_benchmark), ("dataset group", _save_dataset_group)],
)
async def test_a_save_during_the_compute_refuses_the_store_and_keeps_its_mark(
    isolated_engine, monkeypatch, step, save
):
    """What the pass computed predates the save, so it stores nothing and leaves the
    mark; the next pass builds the saved definition and clears it."""
    case = await _case(step, isolated_engine, monkeypatch)
    boards = set(await case.boards())
    _, first = await _meanwhile(case, lambda: save(case))
    assert first.again
    assert await _state(case) == (boards, set())
    again = await case.run()
    assert not again.again
    assert await _state(case) == (set(), boards)


async def _data_arrives(case: Case) -> None:
    """A change in the scores commits, as a drain's does: it marks the boards data."""
    async with case.factory() as session:
        await analyze_parts.mark_boards(
            session, await case.boards(), analyze_parts.DATA
        )
        await session.commit()


@pytest.mark.parametrize("step", ["group", "dataset group"])
async def test_a_data_mark_arriving_during_the_compute_stores_and_keeps_its_mark(
    isolated_engine, monkeypatch, step
):
    """New scores mark the board while it builds: the result is stored, as before, and
    the mark stays, so the next pass builds the scores the compute missed."""
    case = await _case(step, isolated_engine, monkeypatch)
    boards = set(await case.boards())
    _, first = await _meanwhile(case, lambda: _data_arrives(case))
    assert first.again
    assert await _state(case) == (boards, boards)
    again = await case.run()
    assert not again.again
    assert await _state(case) == (set(), boards)


async def test_a_group_save_waits_for_the_judge_lock_as_it_always_did(
    isolated_engine, monkeypatch
):
    """A save's renumbering takes the benchmark's judge lock, so a pairing stored by a
    pass that read the groups before the save committed is not left beside it."""
    case = await _benchmark_case(isolated_engine, monkeypatch)
    async with case.factory() as holder, holder.begin():
        await analyze_stats._lock_judge(holder, case.owner[1])
        with pytest.raises(DBAPIError):
            async with case.factory() as saver, saver.begin():
                await saver.execute(sa.text("SET LOCAL lock_timeout = '1s'"))
                benchmark = await saver.get(CustomBenchmark, case.owner[1])
                await analyze_stats._renumber_groups(saver, benchmark)


async def test_a_dataset_group_step_reads_a_stored_page_once(
    isolated_engine, monkeypatch
):
    """The compute needs the stored row's board id only, so its page columns are read
    once per step, by the store that compares them."""
    case = await _dataset_case(isolated_engine, monkeypatch)
    case.pause[1].set()
    await case.run()
    await _save_dataset_group(case)
    seen: list[str] = []

    def record(_conn, _cursor, statement, *_rest) -> None:  # noqa: ANN001
        """Keep the statement's text."""
        seen.append(statement)

    event.listen(isolated_engine.sync_engine, "before_cursor_execute", record)
    try:
        await case.run()
    finally:
        event.remove(isolated_engine.sync_engine, "before_cursor_execute", record)
    pages = [s for s in seen if "analyze_dataset_stats.page_orders" in s]
    assert len([s for s in pages if s.lstrip().startswith("SELECT")]) == 1


async def test_a_mark_another_pass_cleared_during_the_compute_refuses_the_store(
    isolated_engine, monkeypatch
):
    """Another process's pass stored this board and cleared its mark meanwhile, so this
    older result is dropped rather than written over it."""
    case = await _case("group", isolated_engine, monkeypatch)
    boards = set(await case.boards())

    async def cleared() -> None:
        """Clear every mark, as a pass that stored the board does."""
        async with case.factory() as session:
            seen = await analyze_parts.marks_of(session, list(boards))
            for board, (digest, _why) in seen.items():
                await analyze_parts.clear_mark(session, board, digest)
            await session.commit()

    _, first = await _meanwhile(case, cleared)
    assert not first.again
    assert await _state(case) == (set(), set())
