"""Builds one version of the catalog search index from one snapshot and stores it."""

from __future__ import annotations

import asyncio
import logging
import re
import shutil
from collections.abc import AsyncIterator, Mapping, Sequence
from itertools import groupby
from operator import attrgetter
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.tables import (
    BenchmarkSearchChunk,
    BenchmarkSearchDocument,
    CatalogSearchIndexVersion,
    Dataset,
    Task,
    TaskMetadataDocument,
    TaskTaxonomyAssignment,
)
from ge_api.db.tables import CanonicalDatasetPublication as Publication
from ge_api.db.tables import CanonicalDatasetTask as Membership
from ge_api.db.tables.custom_benchmarks import CustomBenchmark, CustomBenchmarkTask
from ge_api.services.catalog_search import (
    ADMITTED,
    BENCH,
    BODY,
    COMMUNITY,
    CURRENT,
    META,
    NAMES,
    NO_KEYS,
    PUBLISHED,
    READY_CHANNEL,
    CatalogIndexWriter,
    facet_term,
)
from ge_api.services.dataset_filters import (
    BENCHMARK_FACET,
    LEGACY_COLUMNS,
    current_publication_ids,
)
from ge_api.services.publication_search import chunks, chunks_digest, word_set
from ge_api.services.run_admission import admitted_by_columns
from ge_api.services.task_access import (
    public_benchmark,
    public_member,
    unapproved_origin,
)
from ge_api.services.task_catalog_search import COMMUNITY_SUFFIX, LIMIT_COLUMNS
from ge_core.models.task import TaskVisibility
from ge_core.ports.storage import ObjectStorage
from ge_core.task_taxonomy import TAXONOMY_REGISTRY, TaxonomyAxis

logger = logging.getLogger(__name__)

#: Rows handed to the writer at a time, so the event loop keeps heartbeating.
_BATCH_ROWS = 1_000
#: Versions kept: the newest, and the one a slow replica may still be fetching.
_VERSIONS_KEPT = 2
#: A metadata line's name, which `search_text` carries and a search must not match.
_LINE_NAME = re.compile(r"^[a-z_]+: ", re.MULTILINE)


def task_rows() -> sa.Select[Any]:
    """One row per public task or published Community member with everything the
    index holds about it."""
    members = (
        sa.select(
            Membership.task_id,
            sa.func.array_agg(Membership.dataset_id).label("dataset_ids"),
        )
        .join(
            Task,
            sa.and_(
                Task.task_id == Membership.task_id,
                Task.digest == Membership.task_digest,
            ),
        )
        .where(
            Membership.dataset_id.in_(current_publication_ids()),
            Task.visibility == TaskVisibility.BENCHMARK,
        )
        .group_by(Membership.task_id)
        .subquery()
    )
    community = (
        sa.select(
            CustomBenchmarkTask.task_id,
            sa.func.array_agg(CustomBenchmarkTask.benchmark_id).label("community_ids"),
        )
        .join(
            Task,
            sa.and_(
                Task.task_id == CustomBenchmarkTask.task_id,
                Task.digest == CustomBenchmarkTask.task_digest,
            ),
        )
        .join(
            CustomBenchmark,
            CustomBenchmark.benchmark_id == CustomBenchmarkTask.benchmark_id,
        )
        .where(public_benchmark(), ~unapproved_origin(CustomBenchmarkTask.task_id))
        .group_by(CustomBenchmarkTask.task_id)
        .subquery()
    )
    assignments = (
        sa.select(
            TaskTaxonomyAssignment.task_id,
            sa.func.array_agg(
                sa.func.concat(
                    TaskTaxonomyAssignment.axis, ":", TaskTaxonomyAssignment.term_key
                )
            ).label("assigned"),
        )
        .where(TaskTaxonomyAssignment.taxonomy_version == TAXONOMY_REGISTRY.version)
        .group_by(TaskTaxonomyAssignment.task_id)
        .subquery()
    )
    return (
        sa.select(
            Task.task_id,
            Task.name,
            Task.title,
            Task.summary,
            Task.domain,
            Task.category,
            Task.tags,
            Task.superseded_by_task_id.is_(None).label("current"),
            admitted_by_columns().label("admitted"),
            (sa.func.cardinality(Task.declared_env_names) == 0).label("no_keys"),
            *[column.label(name) for name, column in LIMIT_COLUMNS.items()],
            TaskMetadataDocument.search_text,
            members.c.dataset_ids,
            community.c.community_ids,
            assignments.c.assigned,
        )
        .outerjoin(TaskMetadataDocument, TaskMetadataDocument.task_id == Task.task_id)
        .outerjoin(members, members.c.task_id == Task.task_id)
        .outerjoin(community, community.c.task_id == Task.task_id)
        .outerjoin(assignments, assignments.c.task_id == Task.task_id)
        .where(sa.or_(Task.visibility == TaskVisibility.BENCHMARK, public_member()))
    )


def current_publications() -> sa.Select[Any]:
    """Each current benchmark and its text, then each published Community benchmark
    under its label with none, in name order: Postgres orders both search paths."""
    datasets = (
        sa.select(
            Publication.dataset_id,
            Publication.name,
            Dataset.org,
            Dataset.description,
        )
        .join(Dataset, Dataset.dataset_id == Publication.dataset_id)
        .where(Publication.dataset_id.in_(current_publication_ids()))
    )
    community = sa.select(
        CustomBenchmark.benchmark_id,
        sa.func.concat(CustomBenchmark.name, COMMUNITY_SUFFIX),
        sa.null(),
        sa.null(),
    ).where(public_benchmark())
    both = sa.union_all(datasets, community).subquery()
    return sa.select(both).order_by(both.c.name)


def _facets(
    row: Any, assigned: Mapping[str, list[str]], benchmarks: Sequence[str]
) -> list[str]:
    """The filter terms of one task; an axis it has no assignment on falls back to its
    legacy column, as `taxonomy_match` does."""
    flags = (
        (row.current, CURRENT),
        (bool(row.dataset_ids), PUBLISHED),
        (bool(row.community_ids), COMMUNITY),
        (row.admitted, ADMITTED),
        (row.no_keys, NO_KEYS),
    )
    terms = [term for held, term in flags if held]
    terms += [facet_term(BENCHMARK_FACET, name) for name in benchmarks]
    terms += [facet_term(axis, key) for axis, keys in assigned.items() for key in keys]
    for axis, column in LEGACY_COLUMNS.items():
        value = getattr(row, column.key)
        if value and axis.value not in assigned:
            terms.append(facet_term(axis.value, value))
    return terms


def _assigned(row: Any) -> dict[str, list[str]]:
    """Each axis's assigned term keys of one task row."""
    assigned: dict[str, list[str]] = {}
    for pair in row.assigned or ():
        axis, _, key = pair.partition(":")
        assigned.setdefault(axis, []).append(key)
    return assigned


def _task_texts(row: Any, assigned: Mapping[str, list[str]]) -> dict[str, str]:
    """One task's text in every field but `bench`, which its benchmarks add."""
    labels = [
        term.label
        for axis, keys in assigned.items()
        for key in keys
        if (term := TAXONOMY_REGISTRY.term(TaxonomyAxis(axis), key)) is not None
    ]
    body = (row.summary, row.domain, row.category, " ".join(row.tags or ()), *labels)
    return {
        NAMES: "\n".join(part for part in (row.name, row.title) if part),
        BODY: "\n".join(part for part in body if part),
        META: _LINE_NAME.sub("", row.search_text or ""),
    }


def _add_rows(
    writer: CatalogIndexWriter,
    rows: Sequence[Any],
    positions: Mapping[UUID, int],
    names: Sequence[str],
    descriptions: Sequence[str],
) -> None:
    """Hand *rows* to the writer; each field holds what its search path reads today."""
    # Review: a task in two datasets would carry both texts and count under either; a
    # Community membership adds its label and count, never text. Production had 170,969
    # dataset memberships across 170,969 distinct tasks (2026-11-09).
    for row in rows:
        published = [positions[key] for key in row.dataset_ids or ()]
        members = sorted(
            [*published, *(positions[key] for key in row.community_ids or ())]
        )
        assigned = _assigned(row)
        writer.add(
            row.task_id,
            {
                **_task_texts(row, assigned),
                BENCH: "\n".join(
                    descriptions[position] for position in sorted(published)
                ),
            },
            _facets(row, assigned, [names[position] for position in members]),
            {name: getattr(row, name) for name in LIMIT_COLUMNS},
            members,
        )


async def read_catalog_into(session: AsyncSession, target: Path) -> int:
    """Write a complete index of what *session* sees to *target*; the task count."""
    publications = (await session.execute(current_publications())).all()
    positions = {row.dataset_id: place for place, row in enumerate(publications)}
    names = [row.name for row in publications]
    descriptions = [
        "\n".join(part for part in (row.name, row.org, row.description) if part)
        for row in publications
    ]
    writer = await asyncio.to_thread(
        CatalogIndexWriter,
        target,
        [(row.dataset_id, row.name) for row in publications],
        list(LIMIT_COLUMNS),
    )
    stream = await session.stream(task_rows())
    async for rows in stream.partitions(_BATCH_ROWS):
        await asyncio.to_thread(_add_rows, writer, rows, positions, names, descriptions)
    await asyncio.to_thread(writer.close)
    return writer.count


def member_texts() -> sa.Select[Any]:
    """Member text for current benchmarks, ordered by publication ID."""
    assigned = (
        sa.select(
            sa.func.array_agg(
                sa.func.concat(
                    TaskTaxonomyAssignment.axis, ":", TaskTaxonomyAssignment.term_key
                )
            )
        )
        .where(
            TaskTaxonomyAssignment.task_id == Task.task_id,
            TaskTaxonomyAssignment.taxonomy_version == TAXONOMY_REGISTRY.version,
        )
        .correlate(Task)
        .scalar_subquery()
    )
    return (
        sa.select(
            Membership.dataset_id,
            Task.name,
            Task.title,
            Task.summary,
            Task.domain,
            Task.category,
            Task.tags,
            TaskMetadataDocument.search_text,
            assigned.label("assigned"),
        )
        .select_from(Membership)
        .join(
            Task,
            sa.and_(
                Task.task_id == Membership.task_id,
                Task.digest == Membership.task_digest,
            ),
        )
        .outerjoin(TaskMetadataDocument, TaskMetadataDocument.task_id == Task.task_id)
        .where(
            Membership.dataset_id.in_(current_publication_ids()),
            Task.visibility == TaskVisibility.BENCHMARK,
        )
        .order_by(Membership.dataset_id)
    )


async def _publication_members(
    session: AsyncSession, publications: Sequence[Any]
) -> AsyncIterator[tuple[Any, list[Any]]]:
    """Group one member stream by publication, yielding empty publications as well."""
    if not publications:
        return
    pending = iter(publications)
    publication = next(pending)
    members: list[Any] = []
    stream = await session.stream(member_texts())
    async for batch in stream.partitions(_BATCH_ROWS):
        for dataset_id, rows in groupby(batch, key=attrgetter("dataset_id")):
            while publication.dataset_id != dataset_id:
                yield publication, members
                publication = next(pending)
                members = []
            members.extend(rows)
    yield publication, members
    for publication in pending:
        yield publication, []


def _publication_chunks(publication: Any, rows: Sequence[Any]) -> list[str]:
    """The stored chunks of one benchmark: its own text and every member's."""
    texts = [publication.name, publication.org or "", publication.description or ""]
    texts += [
        text for row in rows for text in _task_texts(row, _assigned(row)).values()
    ]
    return chunks(word_set(texts))


# Review finding (bound the word-set build's memory) stands down: a budget is a cap,
# which Code rule 12 admits only with a dated incident, and none exists; the merge hold
# measures it (production word_set_bytes <= 100 MB, STA-469-SZ). The read holds one
# publication's member rows plus the current fetch partition.
async def read_word_sets(
    session: AsyncSession,
) -> tuple[set[UUID], dict[UUID, tuple[str, list[str]]]]:
    """Each current benchmark's id, and the digest and chunks of each whose set changed;
    reads one benchmark's task text at a time and keeps changed chunks to write."""
    stored = dict(
        (
            await session.execute(
                sa.select(
                    BenchmarkSearchDocument.dataset_id, BenchmarkSearchDocument.digest
                )
            )
        )
        .tuples()
        .all()
    )
    publications = (
        await session.execute(
            sa.select(
                Publication.dataset_id,
                Publication.name,
                Dataset.org,
                Dataset.description,
            )
            .join(Dataset, Dataset.dataset_id == Publication.dataset_id)
            .where(Publication.dataset_id.in_(current_publication_ids()))
            .order_by(Publication.dataset_id)
        )
    ).all()
    changed: dict[UUID, tuple[str, list[str]]] = {}
    total = 0
    async for publication, rows in _publication_members(session, publications):
        found = await asyncio.to_thread(_publication_chunks, publication, rows)
        # Release this group before the stream assembles the next one.
        del rows
        total += sum(len(chunk.encode()) + 1 for chunk in found)
        if stored.get(publication.dataset_id) != (key := chunks_digest(found)):
            changed[publication.dataset_id] = (key, found)
    logger.info(
        "search word sets: %d benchmarks, %d bytes, %d changed",
        len(publications),
        total,
        len(changed),
    )
    return {publication.dataset_id for publication in publications}, changed


async def write_word_sets(
    session: AsyncSession,
    current: set[UUID],
    changed: Mapping[UUID, tuple[str, list[str]]],
) -> None:
    """Rewrite each changed word set's chunks and drop the sets no longer current; a
    publication deleted since the snapshot is skipped, the rest locked until commit."""
    await session.execute(
        sa.delete(BenchmarkSearchDocument).where(
            BenchmarkSearchDocument.dataset_id.not_in(current)
        )
    )
    present = set(
        (
            await session.execute(
                sa.select(Publication.dataset_id)
                .where(Publication.dataset_id.in_(list(changed)))
                .with_for_update(read=True, key_share=True)
            )
        ).scalars()
    )
    for dataset_id, (key, found) in changed.items():
        if dataset_id not in present:
            continue
        await session.execute(
            insert(BenchmarkSearchDocument)
            .values(dataset_id=dataset_id, digest=key)
            .on_conflict_do_update(
                index_elements=[BenchmarkSearchDocument.dataset_id],
                set_={"digest": key},
            )
        )
        await session.execute(
            sa.delete(BenchmarkSearchChunk).where(
                BenchmarkSearchChunk.dataset_id == dataset_id
            )
        )
        if found:
            await session.execute(
                insert(BenchmarkSearchChunk),
                [
                    {"dataset_id": dataset_id, "chunk": place, "words": words}
                    for place, words in enumerate(found)
                ],
            )


async def publish_catalog_index(
    sessionmaker: async_sessionmaker[AsyncSession],
    storage: ObjectStorage,
    workspace: Path,
) -> str:
    """Build, store and announce one version with the Library's word sets from the same
    snapshot, then drop versions past the newest two."""
    target = workspace / uuid4().hex
    try:
        async with sessionmaker() as session, session.begin():
            await session.execute(
                sa.text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            )
            count = await read_catalog_into(session, target)
            current, changed = await read_word_sets(session)
        stored = await storage.put_dir(target)
    finally:
        await asyncio.to_thread(shutil.rmtree, target, True)
    async with sessionmaker() as session, session.begin():
        # An empty catalog builds identical files, so its digest can come back.
        await session.execute(
            insert(CatalogSearchIndexVersion)
            .values(digest=stored.digest, task_count=count)
            .on_conflict_do_update(
                index_elements=[CatalogSearchIndexVersion.digest],
                set_={"task_count": count, "built_at": sa.func.now()},
            )
        )
        await session.execute(
            sa.select(sa.func.pg_notify(READY_CHANNEL, stored.digest))
        )
        await write_word_sets(session, current, changed)
        stale = list(
            await session.scalars(
                sa.select(CatalogSearchIndexVersion.digest)
                .order_by(CatalogSearchIndexVersion.built_at.desc())
                .offset(_VERSIONS_KEPT)
            )
        )
        await session.execute(
            sa.delete(CatalogSearchIndexVersion).where(
                CatalogSearchIndexVersion.digest.in_(stale)
            )
        )
    for digest in stale:
        try:
            await storage.delete(digest)
        except Exception:
            # The new version is live, so a retry here would only build another one.
            logger.warning("could not delete old index %s", digest, exc_info=True)
    logger.info("catalog search index %s holds %d tasks", stored.digest, count)
    return stored.digest
