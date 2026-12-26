"""A benchmark's ordinary readers' totals, the families where they differ from the
owner's (STA-878a), and their manifest with its routing inputs (STA-878b, 878c)."""

import logging
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping
from dataclasses import dataclass
from functools import partial
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.base import text_array, uuid_array
from ge_api.db.tables import (
    AnalyzeReaderGroupStats,
    AnalyzeReaderModelStats,
    CustomBenchmark,
    CustomBenchmarkTask,
    LeaderboardTaskTotals,
    LeaderboardTotalsAudience,
    RunGroup,
    RunGroupTask,
    Task,
)
from ge_api.services import leaderboard_totals
from ge_api.services.analyze_rebuild import request_rebuilds
from ge_api.services.analyze_stats import Family, returned_pairs
from ge_api.services.leaderboard_groups import reader_group_scope
from ge_api.services.leaderboard_totals import (
    TOTALS_COLUMNS,
    WRITER_VERSION,
    Owner,
    family_key,
    scope_totals,
)
from ge_api.services.lock_order import LockOrderError
from ge_api.services.pass_timing import pass_count, pass_lap

logger = logging.getLogger(__name__)

#: The `creator` of a benchmark's ordinary readers' rows; user ids are creators only
#: under `owner_kind = 'dataset'`, and the label grants no access (ADR-0056).
ORDINARY_AUDIENCE = "audience:ordinary"

#: Columns saying where a row is stored and by which writer, not what it holds.
STORAGE_COLUMNS = frozenset({"owner_kind", "owner_id", "creator", "writer_version"})

#: The manifest version this code stamps; an answer stamped below it covers nothing.
#: 2 adds the dependencies (`group_ids`, `held_families`) a change is routed by.
READER_WRITER_VERSION = 2

Row = Mapping[Any, Any]


@dataclass(frozen=True)
class Replacement:
    """Every family compared, those either side holds rows of, and the readers' rows of
    each family where they differ; an empty tuple replaces a family with no rows."""

    compared: frozenset[str]
    families: Mapping[str, tuple[Row, ...]]
    held: frozenset[str] = frozenset()


def _typed(value: Any) -> Any:
    """*value* with each scalar's type beside it, so 1, 1.0 and True differ, and each
    mapping's keys sorted, so key order does not."""
    if isinstance(value, Mapping):
        return tuple(sorted((key, _typed(item)) for key, item in value.items()))
    if isinstance(value, list | tuple):
        return tuple(_typed(item) for item in value)
    # Review (STA-878a local): float `==` holds because no NaN reaches a totals row.
    # Ingest refuses a non-finite reward (`collect_reward_dimensions`), and the timeout
    # and refusal backfills write only 0.
    return type(value).__name__, value


def _held(rows: Iterable[Row]) -> Counter[Any]:
    """*rows* as a multiset of what each holds, typed, with storage columns left out."""
    return Counter(
        tuple(
            (name, _typed(row[name]))
            for name in TOTALS_COLUMNS
            if name not in STORAGE_COLUMNS
        )
        for row in rows
    )


def family_replacement(
    base: Iterable[Row], reader: Iterable[Row], families: Collection[str] = ()
) -> Replacement:
    """Compare *base* and *reader* rows per `task_key` over *families* and every key
    either side holds; a family differing in any row, either way, is replaced whole."""
    sides: dict[str, tuple[list[Row], list[Row]]] = {key: ([], []) for key in families}
    for side, rows in enumerate((base, reader)):
        for row in rows:
            sides.setdefault(row["task_key"], ([], []))[side].append(row)
    return Replacement(
        compared=frozenset(sides),
        families={
            key: tuple(readers)
            for key, (owners, readers) in sorted(sides.items())
            if _held(owners) != _held(readers)
        },
        held=frozenset(
            key for key, (owners, readers) in sides.items() if owners or readers
        ),
    )


async def reader_totals(
    session: AsyncSession, benchmark_id: UUID, families: Collection[Family] | None
) -> list[Row]:
    """The benchmark's totals of *families* (every family when None) as its ordinary
    readers read them, in its grant or publication context with no account."""
    owner = ("benchmark", benchmark_id, ORDINARY_AUDIENCE)
    rows: list[Row] = []
    for totals in scope_totals(reader_group_scope(benchmark_id), owner, families):
        pass_count("reader_query_count")
        with pass_lap("reader_query"):
            found = list((await session.execute(totals)).mappings())
        pass_count("reader_query_rows", len(found))
        rows.extend(found)
    return rows


async def reader_replacement(
    session: AsyncSession,
    benchmark_id: UUID,
    families: Collection[Family] | None = None,
    *,
    skip_query: bool = False,
) -> Replacement:
    """Compare the readers' totals of *families* with the owner's stored rows, which a
    caller has just rewritten in this transaction; every family when None."""
    stored = LeaderboardTaskTotals
    base = sa.select(*(stored.__table__.c[name] for name in TOTALS_COLUMNS)).where(
        stored.owner_kind == "benchmark",
        stored.owner_id == benchmark_id,
        stored.creator == "",
    )
    keys = [family_key(*family) for family in sorted(families or ())]
    if families is not None:
        base = base.where(stored.task_key == sa.any_(text_array(keys)))
    owners = list((await session.execute(base)).mappings())
    readers = [] if skip_query else await reader_totals(session, benchmark_id, families)
    return family_replacement(owners, readers, keys)


@dataclass(frozen=True)
class ReaderState:
    """What `covered` judges of a benchmark's ordinary readers: their manifest, the
    owner's generation, their rows per family, and whether an owner row is older."""

    manifest: Row | None
    owner_generation: int
    rows: Mapping[str, int]
    stale_owner: bool


def covered(state: ReaderState) -> bool:
    """Whether the stored answer covers the owner rows it stands on: stamped by this
    writer on the owner's current generation, holding exactly the rows it expects."""
    manifest = state.manifest
    if manifest is None or state.stale_owner:
        return False
    if manifest["writer_version"] < READER_WRITER_VERSION:
        return False
    if manifest["base_generation"] != state.owner_generation:
        return False
    keys, rows = manifest["replaced_keys"], manifest["replaced_rows"]
    if len(keys) != len(rows):
        return False
    expected = zip(keys, rows, strict=True)
    return {key: count for key, count in expected if count} == dict(state.rows)


async def reader_states(
    session: AsyncSession, benchmark_ids: Iterable[UUID]
) -> dict[UUID, ReaderState]:
    """Each benchmark's `ReaderState`, from one read of the audience rows and one count
    of its owner's and readers' totals rows per family."""
    ids = sorted(set(benchmark_ids))
    if not ids:
        return {}
    audiences, totals = LeaderboardTotalsAudience, LeaderboardTaskTotals
    manifests: dict[UUID, Row] = {}
    generations: dict[UUID, int] = {}
    stamped = sa.select(*audiences.__table__.c).where(
        audiences.benchmark_id == sa.any_(uuid_array(ids)),
        audiences.audience.in_(["", ORDINARY_AUDIENCE]),
    )
    for row in (await session.execute(stamped)).mappings():
        if row["audience"]:
            manifests[row["benchmark_id"]] = dict(row)
        else:
            generations[row["benchmark_id"]] = row["generation"]
    rows: dict[UUID, dict[str, int]] = {benchmark_id: {} for benchmark_id in ids}
    stale: set[UUID] = set()
    counted = (
        sa.select(
            totals.owner_id,
            totals.creator,
            totals.task_key,
            sa.func.count().label("rows"),
            sa.func.min(totals.writer_version).label("oldest"),
        )
        .where(
            totals.owner_kind == "benchmark",
            totals.owner_id == sa.any_(uuid_array(ids)),
            totals.creator.in_(["", ORDINARY_AUDIENCE]),
        )
        .group_by(totals.owner_id, totals.creator, totals.task_key)
    )
    for row in (await session.execute(counted)).mappings():
        if row["creator"]:
            rows[row["owner_id"]][row["task_key"]] = row["rows"]
        elif row["oldest"] < WRITER_VERSION:
            stale.add(row["owner_id"])
    return {
        benchmark_id: ReaderState(
            manifests.get(benchmark_id),
            generations.get(benchmark_id, 0),
            rows[benchmark_id],
            stale_owner=benchmark_id in stale,
        )
        for benchmark_id in ids
    }


async def reader_dependencies(
    session: AsyncSession, benchmark_id: UUID
) -> tuple[list[UUID], list[str]]:
    """The benchmark's run groups and every family it holds by member or slot, with each
    family a fork return ties to one: a change routes by them once its join is gone."""
    groups = await session.scalars(
        sa.select(RunGroup.group_id).where(RunGroup.custom_benchmark_id == benchmark_id)
    )
    held = sa.union(
        sa.select(Task.org, Task.name)
        .join(CustomBenchmarkTask, CustomBenchmarkTask.task_id == Task.task_id)
        .where(CustomBenchmarkTask.benchmark_id == benchmark_id),
        sa.select(Task.org, Task.name)
        .join(RunGroupTask, RunGroupTask.task_id == Task.task_id)
        .join(RunGroup, RunGroup.group_id == RunGroupTask.group_id)
        .where(RunGroup.custom_benchmark_id == benchmark_id),
    ).cte("held")
    pairs = returned_pairs(
        lambda org, name: sa.tuple_(org, name).in_(sa.select(held.c.org, held.c.name))
    )
    families = await session.execute(
        sa.union(
            sa.select(held.c.org, held.c.name),
            sa.select(pairs.c.related_org, pairs.c.related_name),
        )
    )
    return sorted(set(groups)), sorted({family_key(*f) for f in families})


async def _reader_write(session: AsyncSession, statement: Any, *args: Any) -> None:
    """Time one reader totals or manifest write."""
    with pass_lap("reader_writes"):
        await session.execute(statement, *args)


async def store_reader_totals(
    session: AsyncSession,
    benchmark_id: UUID,
    families: Collection[Family] | None,
    *,
    skip_query: bool = False,
) -> bool:
    """Rewrite the ordinary readers' rows of *families* (every family when None) where
    they differ from the owner's, returning False when the benchmark is gone."""
    totals, audiences = LeaderboardTaskTotals, LeaderboardTotalsAudience
    mine = [
        totals.owner_kind == "benchmark",
        totals.owner_id == benchmark_id,
        totals.creator == ORDINARY_AUDIENCE,
    ]
    if await session.get(CustomBenchmark, benchmark_id) is None:
        await _reader_write(session, sa.delete(totals).where(*mine))
        await _reader_write(
            session, sa.delete(audiences).where(audiences.benchmark_id == benchmark_id)
        )
        return False
    stamps = {
        row["audience"]: row
        for row in (
            await session.execute(
                sa.select(*audiences.__table__.c).where(
                    audiences.benchmark_id == benchmark_id,
                    audiences.audience.in_(["", ORDINARY_AUDIENCE]),
                )
            )
        ).mappings()
    }
    found = (
        await reader_replacement(session, benchmark_id, families, skip_query=True)
        if skip_query
        else await reader_replacement(session, benchmark_id, families)
    )
    if families is not None:
        mine.append(totals.task_key == sa.any_(text_array(sorted(found.compared))))
    await _reader_write(session, sa.delete(totals).where(*mine))
    if rows := [
        dict(row) for _, held in sorted(found.families.items()) for row in held
    ]:
        await _reader_write(session, sa.insert(totals), rows)
    old = stamps.get(ORDINARY_AUDIENCE)
    kept: dict[str, int] = {}
    inventory = set(found.held)
    if old is not None and families is not None:
        kept = dict(zip(old["replaced_keys"], old["replaced_rows"], strict=True))
        inventory |= set(old["families"]) - found.compared
    replaced = {key: rows for key, rows in kept.items() if key not in found.compared}
    replaced |= {key: len(held) for key, held in found.families.items()}
    group_ids, held_families = await reader_dependencies(session, benchmark_id)
    values = {
        "benchmark_id": benchmark_id,
        "audience": ORDINARY_AUDIENCE,
        "generation": (old["generation"] if old is not None else 0) + 1,
        "base_generation": stamps[""]["generation"] if "" in stamps else 0,
        "families": sorted(inventory),
        "replaced_keys": sorted(replaced),
        "replaced_rows": [replaced[key] for key in sorted(replaced)],
        "writer_version": READER_WRITER_VERSION,
        "group_ids": group_ids,
        "held_families": sorted({*held_families, *inventory}),
    }
    statement = pg_insert(audiences).values(values)
    await _reader_write(
        session,
        statement.on_conflict_do_update(
            index_elements=["benchmark_id", "audience"],
            set_={
                **{name: statement.excluded[name] for name in list(values)[2:]},
                "updated_at": sa.func.now(),
            },
        ),
    )
    return True


async def _isolated(
    session: AsyncSession, label: str, work: Callable[[], Awaitable[Any]]
) -> Any:
    """*work*'s result from its own savepoint; a failure is logged and gives None, so
    the drain's owner writes commit and the next drain or start pass repairs it."""
    try:
        async with session.begin_nested():
            return await work()
    except LockOrderError:
        raise
    except Exception as exc:
        logger.warning(
            "leaderboard reader totals failed %s type=%s error=%s",
            label,
            type(exc).__name__,
            exc,
        )
        return None


async def states_before(
    session: AsyncSession, benchmark_ids: Collection[UUID]
) -> dict[UUID, ReaderState]:
    """`reader_states` read before a drain's owner writes; one that fails leaves every
    reader uncovered, so none is narrowed."""
    if not benchmark_ids:
        return {}
    found = await _isolated(
        session, "states", partial(reader_states, session, benchmark_ids)
    )
    return found or {}


def reader_writes(
    before: Mapping[UUID, ReaderState],
    holders: Mapping[UUID, Collection[Family]],
    rewritten: Mapping[UUID, bool],
) -> dict[UUID, set[Family] | None]:
    """Each holder's reader write: whole (None) when its owner was rewritten whole or it
    was uncovered under a rewritten owner, else its families when it was covered."""
    writes: dict[UUID, set[Family] | None] = {}
    for benchmark_id, families in sorted(holders.items()):
        state = before.get(benchmark_id)
        if rewritten.get(benchmark_id):
            writes[benchmark_id] = None
        elif state is not None and covered(state):
            writes[benchmark_id] = set(families)
        elif benchmark_id in rewritten:
            writes[benchmark_id] = None
    return writes


def first_coverage_writes(
    before: Mapping[UUID, ReaderState],
    writes: Mapping[UUID, Collection[Family] | None],
) -> set[UUID]:
    """Whole writes known uncovered before, or unread after `states_before` failed;
    known-covered empty owners are excluded so they never emit redundant asks."""
    return {
        benchmark_id
        for benchmark_id, families in writes.items()
        if families is None
        and (benchmark_id not in before or not covered(before[benchmark_id]))
    }


async def _reader_page_benchmarks(
    session: AsyncSession, benchmark_ids: Collection[UUID]
) -> set[UUID]:
    """Those of *benchmark_ids* holding a stored Model or Standard reader row."""
    ids = sorted(set(benchmark_ids))
    if not ids:
        return set()
    named = sa.any_(uuid_array(ids))
    stored = sa.union(
        sa.select(AnalyzeReaderModelStats.benchmark_id).where(
            AnalyzeReaderModelStats.benchmark_id == named
        ),
        sa.select(AnalyzeReaderGroupStats.benchmark_id).where(
            AnalyzeReaderGroupStats.benchmark_id == named
        ),
    )
    return set(await session.scalars(stored))


async def _written(
    session: AsyncSession,
    benchmark_id: UUID,
    families: Collection[Family] | None,
    *,
    skip_query: bool = False,
) -> bool:
    """`store_reader_totals` result; None from `_isolated` signals a failure."""
    if skip_query:
        return await store_reader_totals(
            session, benchmark_id, families, skip_query=True
        )
    return await store_reader_totals(session, benchmark_id, families)


def _uncovered(benchmark_ids: Collection[UUID]) -> sa.Update:
    """Stamp these readers' manifests on no owner generation, which covers nothing, so
    the start pass stores them whole."""
    audiences = LeaderboardTotalsAudience
    return (
        sa.update(audiences)
        .where(
            audiences.benchmark_id == sa.any_(uuid_array(sorted(benchmark_ids))),
            audiences.audience == ORDINARY_AUDIENCE,
        )
        .values(base_generation=-1, updated_at=sa.func.now())
    )


async def store_readers(
    session: AsyncSession,
    writes: Mapping[UUID, Collection[Family] | None],
    unread: Collection[UUID] = (),
    *,
    first_coverage: Collection[UUID] = (),
    empty_benchmarks: Collection[UUID] = (),
) -> None:
    """Write each benchmark's readers in its own savepoint, mark failed/unread ones
    uncovered, and ask rebuilds for live stored or first-covered stamp moves."""
    stale = set(unread) - set(writes)
    empty = set(empty_benchmarks)
    written: set[UUID] = set()
    for benchmark_id, families in sorted(writes.items()):
        outcome = await _isolated(
            session,
            f"benchmark={benchmark_id}",
            partial(
                _written,
                session,
                benchmark_id,
                families,
                skip_query=benchmark_id in empty,
            ),
        )
        if outcome is None:
            stale.add(benchmark_id)
        elif outcome:
            written.add(benchmark_id)
    if stale:
        # A failed mark propagates, so no commit keeps a manifest that still covers.
        await session.execute(_uncovered(stale))
    if written:
        ask = written & set(first_coverage)
        if remaining := written - ask:
            # Isolated so a lookup failure never aborts the drain; fallback asks all.
            found = await _isolated(
                session,
                "reader_pages",
                partial(_reader_page_benchmarks, session, remaining),
            )
            ask |= remaining if found is None else found
        if ask:
            request_rebuilds(
                session,
                [("benchmark", benchmark_id) for benchmark_id in sorted(ask)],
                cause="reader_totals",
            )


async def _store_reader_gap(session: AsyncSession, owner: Owner) -> bool:
    """Under the caller's owner lock, store the readers' answer whole unless it is
    covered; asks a benchmark rebuild on each live backfill."""
    benchmark_id = owner[1]
    if covered((await reader_states(session, [benchmark_id]))[benchmark_id]):
        return False
    if await store_reader_totals(session, benchmark_id, None):
        request_rebuilds(
            session, [("benchmark", benchmark_id)], cause="reader_backfill"
        )
    return True


async def backfill_reader_totals(sessions: async_sessionmaker[AsyncSession]) -> int:
    """Store whole each uncovered reader answer, of every benchmark and every one with
    an audience row, each in its own commit under its owner lock."""
    started = time.monotonic()
    async with sessions() as session:
        ids = {
            *await session.scalars(sa.select(CustomBenchmark.benchmark_id)),
            *await session.scalars(
                sa.select(LeaderboardTotalsAudience.benchmark_id).distinct()
            ),
        }
        states = await reader_states(session, ids)
        pending: list[Owner] = [
            ("benchmark", benchmark_id, ORDINARY_AUDIENCE)
            for benchmark_id in sorted(ids)
            if not covered(states[benchmark_id])
        ]
    # Review finding (local review, a private cross-module call) does not hold: mypy
    # checks this attribute, and the start-pass test runs the real `_sync_pending`.
    done, failed = await leaderboard_totals._sync_pending(
        sessions, pending, "reader_backfill", store=_store_reader_gap
    )
    logger.info(
        "leaderboard reader totals backfill benchmarks=%d stored=%d ms=%d",
        len(pending),
        done,
        (time.monotonic() - started) * 1000,
    )
    # A failure fails the pass once the rest are stored, so `project_queued` retries.
    if failed is not None:
        raise failed
    return done
