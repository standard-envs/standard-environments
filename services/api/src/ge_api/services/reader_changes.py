"""Each committed change that can move a custom benchmark's ordinary readers' answer,
routed as debt to every benchmark it can move and rebuilt by event (STA-878c)."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterable, Sequence
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import aliased

from ge_api.db.base import text_array, uuid_array
from ge_api.db.tables import (
    CustomBenchmark,
    LeaderboardTaskTotals,
    LeaderboardTotalsAudience,
    ReaderChangeAsk,
    ReaderChangeDebt,
    RunGroup,
    ScoreRefreshQueue,
)
from ge_api.services.analyze_rebuild import RebuildPass, request_rebuilds
from ge_api.services.analyze_stats import Family, _holdings, returned_parents
from ge_api.services.ask_consumer import AskQueue, serve_asks
from ge_api.services.benchmark_reader_totals import (
    ORDINARY_AUDIENCE,
    READER_WRITER_VERSION,
    covered,
    reader_states,
    store_reader_totals,
)
from ge_api.services.leaderboard_totals import WRITER_VERSION, family_key
from ge_api.services.lock_order import lock_owners

logger = logging.getLogger(__name__)

#: The worker wake each ask's capture sends (`capture_reader_change`).
READER_CHANGE_SUBJECT = "queue:reader-changes"

#: An ask as the router reads it, in this column order.
ASK_COLUMNS = (
    ReaderChangeAsk.ask_id,
    ReaderChangeAsk.benchmark_ids,
    ReaderChangeAsk.group_ids,
    ReaderChangeAsk.family_orgs,
    ReaderChangeAsk.family_names,
    ReaderChangeAsk.digests,
    ReaderChangeAsk.everything,
)

#: Each benchmark an ask reaches, with the families to rebuild; None rebuilds it whole.
Routed = dict[UUID, set[Family] | None]


def _families(orgs: Sequence[str] | None, names: Sequence[str] | None) -> set[Family]:
    """The (org, name) families of two parallel arrays."""
    return set(zip(orgs or (), names or (), strict=True))


def _reach(
    routed: Routed, benchmarks: Iterable[UUID], families: set[Family] | None
) -> None:
    """Add *benchmarks* to *routed*: whole wins over narrowed; narrowed sets join."""
    for benchmark_id in benchmarks:
        held = routed.get(benchmark_id, set())
        if held is None or families is None:
            routed[benchmark_id] = None
        else:
            routed[benchmark_id] = held | families


async def route_asks(session: AsyncSession, asks: Sequence[Any]) -> dict[int, Routed]:
    """Each ask's benchmarks, from current state and each stored answer's dependencies,
    so a change whose old side no longer joins still reaches the answer that read it."""
    groups = sorted({g for ask in asks for g in ask[2] or ()})
    changed = {f for ask in asks for f in _families(ask[3], ask[4])}
    parents = await returned_parents(session, changed) if changed else {}
    counted = changed | {p for found in parents.values() for p in found}
    keys = {family_key(*family): family for family in counted}
    group_owners: dict[UUID, set[UUID]] = {}
    if groups:
        current = sa.select(RunGroup.group_id, RunGroup.custom_benchmark_id).where(
            RunGroup.group_id == sa.any_(uuid_array(groups)),
            RunGroup.custom_benchmark_id.is_not(None),
        )
        for group_id, benchmark_id in await session.execute(current):
            group_owners.setdefault(group_id, set()).add(benchmark_id)
    family_holders: dict[Family, set[UUID]] = {}
    for benchmark_id, held in (await _holdings(session, counted)).items():
        for family in held:
            family_holders.setdefault(family, set()).add(benchmark_id)
    if groups or keys:
        manifest = LeaderboardTotalsAudience
        stored = sa.select(
            manifest.benchmark_id, manifest.group_ids, manifest.held_families
        ).where(
            manifest.audience == ORDINARY_AUDIENCE,
            sa.or_(
                manifest.group_ids.overlap(uuid_array(groups)),
                manifest.held_families.overlap(text_array(sorted(keys))),
            ),
        )
        for benchmark_id, read_groups, held_keys in await session.execute(stored):
            for group_id in set(read_groups or ()) & set(groups):
                group_owners.setdefault(group_id, set()).add(benchmark_id)
            for key in set(held_keys or ()) & keys.keys():
                family_holders.setdefault(keys[key], set()).add(benchmark_id)
    digests = sorted({d for ask in asks for d in ask[5] or ()})
    digest_holders: dict[str, set[UUID]] = {}
    if digests:
        totals = LeaderboardTaskTotals
        holding = (
            sa.select(totals.config_digest, totals.owner_id)
            .distinct()
            .where(
                totals.owner_kind == "benchmark",
                totals.config_digest == sa.any_(text_array(digests)),
            )
        )
        for digest, benchmark_id in await session.execute(holding):
            digest_holders.setdefault(digest, set()).add(benchmark_id)
    every: set[UUID] = set()
    if any(ask[6] for ask in asks):
        every = set(
            await session.scalars(
                sa.union(
                    sa.select(CustomBenchmark.benchmark_id),
                    sa.select(LeaderboardTotalsAudience.benchmark_id),
                )
            )
        )
    routed: dict[int, Routed] = {}
    for ask_id, benchmarks, ask_groups, orgs, names, ask_digests, everything in asks:
        reached: Routed = {}
        whole = set(benchmarks or ())
        whole |= {b for g in ask_groups or () for b in group_owners.get(g, ())}
        whole |= {b for d in ask_digests or () for b in digest_holders.get(d, ())}
        _reach(reached, every if everything else whole, None)
        for family in _families(orgs, names):
            counts = {family, *parents.get(family, ())}
            for under in counts:
                _reach(reached, family_holders.get(under, ()), counts)
        routed[ask_id] = reached
    return routed


async def drain_reader_asks(
    factory: async_sessionmaker[AsyncSession],
) -> tuple[bool, bool]:
    """Route every visible ask to debt and delete exactly the asks read, in one commit
    that also asks each debtor's rebuild; returns whether any was found."""
    async with factory() as session, session.begin():
        read = sa.select(*ASK_COLUMNS).order_by(ReaderChangeAsk.ask_id)
        asks = (await session.execute(read.with_for_update())).all()
        if not asks:
            return False, False
        routed = await route_asks(session, asks)
        debts = [
            {
                "benchmark_id": benchmark_id,
                "ask_id": ask_id,
                "family_orgs": None if held is None else [o for o, _ in sorted(held)],
                "family_names": None if held is None else [n for _, n in sorted(held)],
            }
            for ask_id, reached in sorted(routed.items())
            for benchmark_id, held in sorted(reached.items())
        ]
        if debts:
            await session.execute(
                pg_insert(ReaderChangeDebt).on_conflict_do_nothing(), debts
            )
        served = sa.literal([ask[0] for ask in asks], sa.ARRAY(sa.BigInteger))
        await session.execute(
            sa.delete(ReaderChangeAsk).where(ReaderChangeAsk.ask_id == sa.any_(served))
        )
        debtors = {("benchmark", b) for reached in routed.values() for b in reached}
        request_rebuilds(session, debtors, cause="reader change")
    logger.info(
        "reader change asks routed asks=%d debts=%d benchmarks=%d",
        len(asks),
        len(debts),
        len(debtors),
    )
    return True, False


async def _narrowed(
    session: AsyncSession, benchmark_id: UUID, owed: Sequence[Any]
) -> set[Family] | None:
    """The families every observed debt names, when the stored answer is covered so
    only they can have moved; otherwise None, a whole rebuild."""
    if any(orgs is None for _, orgs, _ in owed):
        return None
    if not covered((await reader_states(session, [benchmark_id]))[benchmark_id]):
        return None
    return {family for _, orgs, names in owed for family in _families(orgs, names)}


async def store_reader_debt(
    sessions: async_sessionmaker[AsyncSession], benchmark_id: UUID
) -> RebuildPass:
    """Rebuild the benchmark's ordinary readers' answer for the debt it owes now, under
    its owner lock, and delete exactly that debt in the same commit."""
    debt = ReaderChangeDebt
    try:
        async with sessions() as session, session.begin():
            await lock_owners(session, [benchmark_id])
            owed = (
                await session.execute(
                    sa.select(debt.ask_id, debt.family_orgs, debt.family_names).where(
                        debt.benchmark_id == benchmark_id
                    )
                )
            ).all()
            if not owed:
                return RebuildPass()
            families = await _narrowed(session, benchmark_id, owed)
            # A gone benchmark's rows and manifest are deleted, never built again.
            await store_reader_totals(session, benchmark_id, families)
            observed = sa.literal(
                sorted(row[0] for row in owed), sa.ARRAY(sa.BigInteger)
            )
            await session.execute(
                sa.delete(debt).where(
                    debt.benchmark_id == benchmark_id, debt.ask_id == sa.any_(observed)
                )
            )
    except Exception as exc:
        # The debt stays; the workflow's failed pass retries it.
        logger.warning(
            "reader change debt failed benchmark=%s type=%s error=%s",
            benchmark_id,
            type(exc).__name__,
            exc,
        )
        return RebuildPass(failed=True)
    return RebuildPass()


def owed_benchmarks() -> sa.Select[tuple[UUID]]:
    """Every benchmark holding debt, which a start pass asks to rebuild."""
    return sa.select(ReaderChangeDebt.benchmark_id).distinct()


def reader_fresh(benchmark_id: Any) -> sa.ColumnElement[bool]:
    """Whether the benchmark's stored ordinary answer is current, in the reading
    statement's snapshot: covered, owing nothing, and no change waits to reach it."""
    # Review finding shown invalid ("never run on PostgreSQL"): the STA-878c scratch run
    # made each clause false alone, with controls, on PostgreSQL 18 (ADR-0056); it found
    # the count's lost correlation, which the compile test now pins.
    manifest = aliased(LeaderboardTotalsAudience, name="fresh_manifest")
    owner = aliased(LeaderboardTotalsAudience, name="fresh_owner")
    totals = aliased(LeaderboardTaskTotals, name="fresh_totals")
    ask = aliased(ReaderChangeAsk, name="fresh_ask")
    generation = sa.func.coalesce(
        sa.select(owner.generation)
        .where(owner.benchmark_id == manifest.benchmark_id, owner.audience == "")
        .scalar_subquery(),
        0,
    )
    replaced = sa.func.unnest(manifest.replaced_keys, manifest.replaced_rows)
    expected = replaced.table_valued("key", "rows").render_derived("fresh_expected")
    reader_rows = sa.and_(
        totals.owner_kind == "benchmark",
        totals.owner_id == manifest.benchmark_id,
        totals.creator == ORDINARY_AUDIENCE,
    )
    # Two levels down, so only an explicit correlate keeps the outer manifest.
    counted = (
        sa.select(sa.func.count())
        .select_from(totals)
        .where(reader_rows, totals.task_key == expected.c.key)
        .correlate(manifest, expected)
        .scalar_subquery()
    )
    wanted = (
        sa.select(expected.c.rows)
        .where(expected.c.key == totals.task_key)
        .scalar_subquery()
    )
    pairs = (
        sa.func.unnest(ask.family_orgs, ask.family_names)
        .table_valued("org", "name")
        .render_derived("fresh_pairs")
    )
    joined = sa.func.array_agg(pairs.c.org.concat("/").concat(pairs.c.name))
    ask_keys = sa.type_coerce(sa.select(joined).scalar_subquery(), ARRAY(sa.Text))
    queued_key = ScoreRefreshQueue.task_org.concat("/").concat(
        ScoreRefreshQueue.task_name
    )
    return (
        sa.select(1)
        .where(
            manifest.benchmark_id == benchmark_id,
            manifest.audience == ORDINARY_AUDIENCE,
            manifest.writer_version >= READER_WRITER_VERSION,
            manifest.group_ids.is_not(None),
            manifest.base_generation == generation,
            sa.func.cardinality(manifest.replaced_keys)
            == sa.func.cardinality(manifest.replaced_rows),
            ~sa.exists().where(
                totals.owner_kind == "benchmark",
                totals.owner_id == manifest.benchmark_id,
                totals.creator == "",
                totals.writer_version < WRITER_VERSION,
            ),
            ~sa.exists()
            .select_from(expected)
            .where(expected.c.rows > 0, expected.c.rows != counted),
            ~sa.exists().where(reader_rows, sa.func.coalesce(wanted, 0) == 0),
            ~sa.exists().where(ReaderChangeDebt.benchmark_id == manifest.benchmark_id),
            ~sa.exists().where(
                sa.or_(
                    ask.everything,
                    manifest.benchmark_id == sa.any_(ask.benchmark_ids),
                    ask.group_ids.overlap(manifest.group_ids),
                    ask_keys.overlap(manifest.held_families),
                    sa.func.cardinality(ask.digests) > 0,
                )
            ),
            ~sa.exists().where(queued_key == sa.any_(manifest.held_families)),
        )
        .exists()
    )


async def _nothing_stale() -> None:
    """Write no asks at worker start: each outstanding ask and debt is already a row."""


async def reader_change_asks(
    factory: async_sessionmaker[AsyncSession], stop: asyncio.Event
) -> None:
    """Route each reader change ask as it commits (`serve_asks`), with no gap after."""

    async def drain() -> tuple[bool, bool]:
        """One pass over the asks waiting now."""
        return await drain_reader_asks(factory)

    queue = AskQueue("reader change ask", READER_CHANGE_SUBJECT, _nothing_stale, drain)
    await serve_asks(queue, stop)
