"""Store Standard group partitions for a benchmark's ordinary audience (STA-879a)."""

from __future__ import annotations

import json
import logging
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import load_only

from ge_api.db.read_each import reading
from ge_api.db.tables import (
    AnalyzeReaderGroupStats,
    CustomBenchmark,
    LeaderboardGroup,
    LeaderboardTotalsAudience,
)
from ge_api.schemas import BenchmarkLeaderboardPage, LeaderboardComparisonGroup
from ge_api.services import analyze_stats as boards
from ge_api.services import leaderboard_totals
from ge_api.services.analyze_rebuild import RebuildPass
from ge_api.services.benchmark_reader_totals import ORDINARY_AUDIENCE
from ge_api.services.group_owners import benchmark_owner
from ge_api.services.leaderboard_groups import saved_groups
from ge_api.services.reader_changes import reader_fresh
from ge_api.services.reader_page_grants import store_reader_page_grants
from ge_api.services.run_groups import canonical_run_group_digest

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Stamp:
    """The answer and ordered definitions used to score the whole benchmark."""

    generation: int
    base_generation: int
    definition_digest: str


@dataclass(frozen=True)
class Partition:
    """One scored page and its coverage, or a blank for an unavailable group."""

    group_id: UUID
    position: int
    count: int
    default: bool
    page: BenchmarkLeaderboardPage | None
    trials: list[UUID]
    runs: list[UUID]
    named: list[UUID]
    tasks: list[UUID]


def unbuilt_reader_groups() -> sa.Select[tuple[UUID]]:
    """Recover missing and older Standard pages, including legacy groups."""
    manifest, pages = LeaderboardTotalsAudience, AnalyzeReaderGroupStats
    expected = (
        sa.select(sa.func.count())
        .select_from(LeaderboardGroup)
        .where(LeaderboardGroup.custom_benchmark_id == manifest.benchmark_id)
        .scalar_subquery()
    )
    complete = (
        sa.select(pages.group_id)
        .where(
            pages.benchmark_id == manifest.benchmark_id,
            pages.reader_generation == manifest.generation,
            pages.base_generation == manifest.base_generation,
            boards.enriched_reader_page(pages),
        )
        .group_by(pages.group_id)
        .having(sa.func.count() == sa.func.max(pages.partition_count))
        .correlate(manifest)
        .subquery()
    )
    built = sa.select(sa.func.count()).select_from(complete).scalar_subquery()
    # Review (PR 4132, same-count edits): a definition edit records a reader ask.
    # Startup drains asks and recovers debt independently of the owner's marks.
    # Settling debt advances the generation, so old pages drop out of this count.
    return sa.select(manifest.benchmark_id).where(
        manifest.audience == ORDINARY_AUDIENCE,
        built != sa.func.greatest(1, expected),
    )


async def _stamp(
    session: AsyncSession, benchmark_id: UUID
) -> tuple[Stamp, CustomBenchmark, list[LeaderboardComparisonGroup]] | None:
    """Read the fresh generation before reading any definitions or scoring inputs."""
    manifest = LeaderboardTotalsAudience
    generation = (
        await session.execute(
            sa.select(manifest.generation, manifest.base_generation).where(
                manifest.benchmark_id == benchmark_id,
                manifest.audience == ORDINARY_AUDIENCE,
                reader_fresh(benchmark_id),
            )
        )
    ).first()
    if generation is None:
        return None
    benchmark = await session.get(CustomBenchmark, benchmark_id)
    if benchmark is None:
        return None
    definitions = await benchmark_owner(benchmark).definitions(session)
    legacy = [getattr(benchmark, column) for column in boards._DEFINITION]
    digest = canonical_run_group_digest([definitions, json.dumps(legacy, default=str)])
    return (
        Stamp(generation[0], generation[1], digest),
        benchmark,
        saved_groups(definitions),
    )


async def _stored(
    session: AsyncSession, benchmark_id: UUID, *, enriched: bool = False
) -> list[AnalyzeReaderGroupStats]:
    """Read partitions without their deferred pages or evidence."""
    table = AnalyzeReaderGroupStats
    return list(
        await session.scalars(
            sa.select(table)
            .where(
                table.benchmark_id == benchmark_id,
                boards.enriched_reader_page(table) if enriched else sa.true(),
            )
            .options(
                load_only(
                    table.board_id,
                    table.partition_count,
                    table.reader_generation,
                    table.base_generation,
                    table.definition_digest,
                )
            )
        )
    )


def _current(
    kept: Sequence[AnalyzeReaderGroupStats],
    stamp: Stamp,
    groups: Sequence[LeaderboardComparisonGroup],
) -> bool:
    """Every saved group has its whole partition set at this stamp, even a blank."""
    counts = Counter(row.group_id for row in kept)
    return counts.keys() == {group.group_id for group in groups} and all(
        row.reader_generation == stamp.generation
        and row.base_generation == stamp.base_generation
        and row.definition_digest == stamp.definition_digest
        and row.partition_count == counts[row.group_id]
        for row in kept
    )


async def _compute(
    session: AsyncSession,
    benchmark: CustomBenchmark,
    groups: Sequence[LeaderboardComparisonGroup],
    folded: sa.CTE,
) -> list[Partition]:
    """Score each partition with the reader fold and collect the page's own coverage."""
    built = []
    listed: list[UUID] | None = None
    for position, group in enumerate(groups):
        pages = await boards._group_pages(
            session, benchmark, None, group.group_id, folded
        )
        if not pages:
            built.append(
                Partition(group.group_id, position, 1, False, None, [], [], [], [])
            )
            continue
        named = await boards._named_runs(session, benchmark, None)
        for page in pages:
            trials, runs = boards._carried((), [*page.items, *page.incomplete])
            tasks = set(map(UUID, page.task_keys)) | await boards._trial_tasks(
                session, trials
            )
            if group.legacy:
                if listed is None:
                    listed = await boards._listed_task_ids(session, benchmark)
                tasks.update(listed)
                runs = boards._page_runs(
                    benchmark,
                    group,
                    runs,
                    include_source=benchmark.leaderboard_source_group_id in named,
                )
            built.append(
                Partition(
                    group.group_id,
                    position,
                    len(pages),
                    page is pages[0],
                    page,
                    trials,
                    runs,
                    sorted({*named, *runs}),
                    sorted(tasks),
                )
            )
    return built


async def _replace(
    session: AsyncSession,
    benchmark_id: UUID,
    stamp: Stamp,
    built: Sequence[Partition],
) -> None:
    """Keep surviving board IDs and remove obsolete partitions."""
    kept = {
        (row.group_id, row.partition_id): row
        for row in await _stored(session, benchmark_id)
    }
    for part in built:
        page = part.page
        partition = (page.partition_id if page else None) or ""
        row = kept.pop((part.group_id, partition), None)
        if row is None:
            row = AnalyzeReaderGroupStats(
                benchmark_id=benchmark_id,
                group_id=part.group_id,
                partition_id=partition,
            )
            session.add(row)
        row.group_position, row.is_default = part.position, part.default
        row.partition_count = part.count
        row.reader_generation, row.base_generation = (
            stamp.generation,
            stamp.base_generation,
        )
        row.definition_digest = stamp.definition_digest
        row.trial_ids, row.run_group_ids = part.trials, part.runs
        row.computed_at = sa.func.now()
        row.revision = page.revision if page else None
        if page is None:
            row.page = row.page_id = row.page_orders = row.evidence_parts = None
            row.task_ids, row.page_trial_ids, row.named_run_group_ids = [], [], []
            row.scores_updating = row.scores_stale = False
        else:
            await boards._keep_page(
                session,
                row,
                page,
                (benchmark_id, part.group_id, partition),
                part.trials,
                part.runs,
                part.named,
                part.tasks,
                audience=ORDINARY_AUDIENCE,
            )
    for obsolete_partition in kept.values():
        await session.delete(obsolete_partition)


async def store_reader_group_pages(
    sessions: async_sessionmaker[AsyncSession], benchmark_id: UUID
) -> RebuildPass:
    """Compute without holding locks and replace Standard pages in one short commit."""
    try:
        async with reading(sessions)() as read:
            start = await _stamp(read, benchmark_id)
            if start is None:
                return RebuildPass()
            stamp, benchmark, groups = start
            if _current(
                await _stored(read, benchmark_id, enriched=True), stamp, groups
            ):
                return RebuildPass()
            folded = await leaderboard_totals.reader_folded_evidence(read, benchmark_id)
            if folded is None:
                return RebuildPass()
            built = await _compute(read, benchmark, groups, folded)
        async with sessions() as writer, writer.begin():
            if not await boards._share_benchmark(writer, benchmark_id):
                return RebuildPass()
            await boards.lock_owners(writer, [benchmark_id])
            current = await _stamp(writer, benchmark_id)
            if current is None:
                return RebuildPass()
            if current[0] != stamp:
                return RebuildPass(again=True)
            await _replace(writer, benchmark_id, stamp, built)
            if any(part.page is not None for part in built):
                await store_reader_page_grants(
                    writer, benchmark_id, AnalyzeReaderGroupStats
                )
    except Exception as exc:
        logger.warning(
            "reader group pages failed benchmark=%s type=%s error=%s",
            benchmark_id,
            type(exc).__name__,
            exc,
        )
        return RebuildPass(failed=True)
    return RebuildPass()
