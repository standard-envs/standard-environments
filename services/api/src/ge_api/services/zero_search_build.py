"""Build ranked Zero projections from a consistent catalog snapshot."""

import logging
import time
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import replace
from itertools import batched
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.base import uuid_array
from ge_api.db.tables import BenchmarkSearchDigest as Digest
from ge_api.db.tables import BenchmarkSearchFacet as Facet
from ge_api.db.tables import BenchmarkSearchStale as Stale
from ge_api.db.tables import BenchmarkSearchWord as Word
from ge_api.db.tables import TaskSearchKeyed as Keyed
from ge_api.services.search_metrics_rollup import (
    QUERY_TASK_BATCH_SIZE,
    ROLLUP_ADVISORY_LOCK_KEY,
    apply_search_metrics_rollup,
    plan_search_metrics_rollup,
    standalone_versions,
)
from ge_api.services.search_v2_projection import (
    TaskSearchDoc,
    build_benchmark_snapshot_query,
    current_membership_snapshot_query,
    load_benchmark_search_metrics_for_audience,
    load_task_search_metrics_for_audience,
    parse_assigned_taxonomy,
    project_benchmark_doc,
    project_task_doc,
    zero_task_snapshot_query,
)
from ge_api.services.zero_search_codec import (
    BenchmarkRows,
    build_benchmark_rows,
    keyed_task_row,
)

type Sharing = dict[UUID, set[UUID]]
type Sessions = async_sessionmaker[AsyncSession]

#: One benchmark's lock, which `benchmark_search_withdraw_narrow` takes too.
LOCK_PREFIX = "zero-search:"
logger = logging.getLogger(__name__)


def _targets(
    current: set[UUID], changed: set[UUID], shared: Sharing, prior: Sharing
) -> set[UUID]:
    """Include siblings and repair sharing changes even if a deletion cascaded."""
    affected = {
        task
        for group in (shared, prior)
        for key in changed
        for task in group.get(key, ())
    }
    return current & (
        changed
        | {
            key
            for key in shared.keys() | prior.keys()
            if shared.get(key) != prior.get(key)
            or affected.intersection(shared.get(key, ()))
        }
    )


async def _sharing(session: AsyncSession) -> tuple[Sharing, Sharing]:
    """Compare current visible multi-publication pins with stored shared facets."""
    pins = current_membership_snapshot_query().order_by(None).cte()
    repeated = (
        sa.select(pins.c.task_id)
        .group_by(pins.c.task_id)
        .having(sa.func.count(sa.distinct(pins.c.dataset_id)) > 1)
    )
    shared: Sharing = defaultdict(set)
    for dataset, task in await session.execute(
        sa.select(pins.c.dataset_id, pins.c.task_id).where(pins.c.task_id.in_(repeated))
    ):
        shared[dataset].add(task)
    prior = {
        dataset: {UUID(str(entry[0]).partition(":")[0]) for entry in values}
        for dataset, values in await session.execute(
            sa.select(Facet.dataset_id, Facet.vals).where(Facet.axis == "shared")
        )
    }
    return shared, prior


async def _tasks(
    session: AsyncSession, versions: dict[UUID, str]
) -> dict[UUID, TaskSearchDoc]:
    """Project exact versions with signed-in measurements and sparse MCP names."""
    metrics = await load_task_search_metrics_for_audience(
        session, versions.items(), audience="signed_in"
    )
    tasks = {}
    for batch in batched(versions, QUERY_TASK_BATCH_SIZE):
        for row in await session.execute(zero_task_snapshot_query(batch)):
            key = (row.task_id, row.digest)
            if versions[row.task_id] != row.digest:
                continue
            doc = project_task_doc(
                row,
                metadata_document=row.document,
                assigned_taxonomy=parse_assigned_taxonomy(row.assigned),
                empirical_metrics=metrics.get(key),
            )
            if row.names:
                doc = replace(doc, mcps=tuple(row.names))
            tasks[row.task_id] = doc
    return tasks


async def _pack(
    session: AsyncSession, publication: Any, shared: set[UUID]
) -> tuple[BenchmarkRows, set[UUID]]:
    """Pack visible pins at their original ordinals, and name the tasks packed."""
    dataset = publication.dataset_id
    pins = (
        await session.execute(
            current_membership_snapshot_query(principal=None, dataset_ids=[dataset])
        )
    ).all()
    metrics = await load_benchmark_search_metrics_for_audience(
        session, [dataset], audience="signed_in"
    )
    benchmark = project_benchmark_doc(
        publication, empirical_metrics=metrics.get(dataset)
    )
    tasks = await _tasks(session, {pin.task_id: pin.task_digest for pin in pins})
    rows = build_benchmark_rows(
        benchmark, ((pin.ordinal, tasks[pin.task_id]) for pin in pins), shared
    )
    return rows, set(tasks)


async def _write_diff(
    session: AsyncSession,
    model: type[Any],
    key: Any,
    scope: sa.ColumnElement[bool],
    rows: Iterable[dict[str, Any]],
) -> int:
    """Apply exact primary-key mutations, avoiding even row locks on identical data."""
    existing = {
        getattr(row, key.key): row
        for row in await session.scalars(sa.select(model).where(scope))
    }
    inserts, updates = [], []
    for values in rows:
        old = existing.pop(values[key.key], None)
        if old is None:
            inserts.append(values)
        elif any(getattr(old, field) != value for field, value in values.items()):
            updates.append(values)
    if existing:
        removed = sa.literal(list(existing), sa.ARRAY(key.type))
        await session.execute(
            sa.delete(model)
            .where(scope, key == sa.any_(removed))
            .execution_options(synchronize_session=False)
        )
    if inserts:
        await session.execute(sa.insert(model), inserts)
    if updates:
        await session.execute(sa.update(model), updates)
    return len(existing) + len(inserts) + len(updates)


async def _lock_benchmark(session: AsyncSession, dataset: UUID) -> None:
    """Take turns with a withdrawal of this benchmark until the transaction ends."""
    key = sa.func.hashtextextended(f"{LOCK_PREFIX}{dataset}", 0)
    await session.execute(sa.select(sa.func.pg_advisory_xact_lock(key)))


async def _write_benchmark(
    session: AsyncSession, dataset: UUID, rows: BenchmarkRows, packed: set[UUID]
) -> tuple[int, int]:
    """Save a changed publication and its digest, unless a *packed* task is now hidden:
    the withdrawal's mark is newer than this build and asks for the next one."""
    await _lock_benchmark(session, dataset)
    pins = await session.execute(
        current_membership_snapshot_query(principal=None, dataset_ids=[dataset])
    )
    if not packed <= {pin.task_id for pin in pins}:
        return 0, 0
    words = await _write_diff(
        session,
        Word,
        Word.word,
        Word.dataset_id == dataset,
        (
            dict(
                dataset_id=dataset,
                word=word,
                direct_score=direct,
                task_count=count,
                best_score=best,
                hits=hits,
            )
            for word, direct, count, best, hits in rows.word_rows
        ),
    )
    facets = await _write_diff(
        session,
        Facet,
        Facet.axis,
        Facet.dataset_id == dataset,
        (
            dict(dataset_id=dataset, axis=axis, vals=vals)
            for axis, vals in rows.facet_rows
        ),
    )
    # A withdrawal since the snapshot may have deleted the digest this build read.
    digest = insert(Digest).values(dataset_id=dataset, digest=rows.content_digest)
    await session.execute(
        digest.on_conflict_do_update(
            index_elements=[Digest.dataset_id],
            set_={"digest": digest.excluded.digest, "updated_at": sa.func.now()},
        )
    )
    return words, facets


async def _refresh_keyed(snapshot: AsyncSession, sessions: Sessions) -> int:
    """Reconcile standalone rows, including removals, in bounded transactions."""
    versions = dict((await snapshot.execute(standalone_versions())).tuples().all())
    stored = set(await snapshot.scalars(sa.select(Keyed.task_id)))
    writes = 0
    for batch in batched(sorted(stored | versions.keys()), QUERY_TASK_BATCH_SIZE):
        tasks = await _tasks(
            snapshot, {key: versions[key] for key in batch if key in versions}
        )
        async with sessions.begin() as writer:
            writes += await _write_diff(
                writer,
                Keyed,
                Keyed.task_id,
                Keyed.task_id == sa.any_(uuid_array(batch)),
                (keyed_task_row(doc) for doc in tasks.values()),
            )
    return writes


async def _publish(
    snapshot: AsyncSession, sessions: Sessions, changed: set[UUID], *, full: bool
) -> dict[str, int]:
    """Compute one publication at a time and commit only its changed rows."""
    publications = {
        row.dataset_id: row
        for row in await snapshot.execute(build_benchmark_snapshot_query())
    }
    stored = dict(
        (await snapshot.execute(sa.select(Digest.dataset_id, Digest.digest)))
        .tuples()
        .all()
    )
    current = set(publications)
    shared, prior = await _sharing(snapshot)
    targets = (
        current
        if full
        else _targets(current, changed | (current - stored.keys()), shared, prior)
    )
    counts = {
        "words": 0,
        "facets": 0,
        "keyed": await _refresh_keyed(snapshot, sessions),
    }
    for dataset in stored.keys() - current:
        async with sessions.begin() as writer:
            await _lock_benchmark(writer, dataset)
            counts["words"] += await _write_diff(
                writer, Word, Word.word, Word.dataset_id == dataset, ()
            )
            counts["facets"] += await _write_diff(
                writer, Facet, Facet.axis, Facet.dataset_id == dataset, ()
            )
            await writer.execute(sa.delete(Digest).where(Digest.dataset_id == dataset))
    for dataset in sorted(targets):
        rows, packed = await _pack(
            snapshot, publications[dataset], shared.get(dataset, set())
        )
        if stored.get(dataset) == rows.content_digest:
            continue
        async with sessions.begin() as writer:
            words, facets = await _write_benchmark(writer, dataset, rows, packed)
        counts["words"] += words
        counts["facets"] += facets
    return counts


async def _build(sessions: Sessions, *, full: bool) -> dict[str, int]:
    """Plan metrics read-only, apply diffs read-committed, then publish projections."""
    t0 = time.monotonic()
    async with sessions() as rollup_read:
        await rollup_read.execute(
            sa.text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        )
        plan = await plan_search_metrics_rollup(rollup_read)
        covered = set(await rollup_read.scalars(sa.select(Stale.mark_id)))
    rollup_read_s = time.monotonic() - t0

    t1 = time.monotonic()
    if plan.has_changes:
        async with sessions.begin() as rollup_write:
            await apply_search_metrics_rollup(rollup_write, plan)
    rollup_write_s = time.monotonic() - t1

    t2 = time.monotonic()
    async with sessions() as snapshot:
        await snapshot.execute(
            sa.text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        )
        marks = dict(
            (await snapshot.execute(sa.select(Stale.mark_id, Stale.dataset_id)))
            .tuples()
            .all()
        )
        # UUID zero asks for keyed tasks, which are refreshed on every build.
        changed = set(marks.values()) - {UUID(int=0)}
        counts = await _publish(snapshot, sessions, changed, full=full)
    publish_s = time.monotonic() - t2

    # IDs can commit out of order. A late lower ID still needs its own pass.
    t3 = time.monotonic()
    processed = covered.intersection(marks)
    if processed:
        async with sessions.begin() as writer:
            ids = sa.literal(list(processed), sa.ARRAY(sa.BigInteger))
            await writer.execute(sa.delete(Stale).where(Stale.mark_id == sa.any_(ids)))
    ack_s = time.monotonic() - t3
    logger.info(
        "Zero search build complete: rollup_read=%.3fs rollup_write=%.3fs "
        "(applied=%s) publish=%.3fs ack=%.3fs marks=%d/%d counts=%s",
        rollup_read_s,
        rollup_write_s,
        plan.has_changes,
        publish_s,
        ack_s,
        len(processed),
        len(marks),
        counts,
    )
    return counts


async def build_zero_search(
    sessions: Sessions, *, full: bool = False
) -> dict[str, int]:
    """Serialize CLI and Cloud Run writers without locking catalog inputs."""
    lock = sa.func.hashtext(ROLLUP_ADVISORY_LOCK_KEY)
    async with sessions.kw["bind"].connect() as connection:
        await connection.execute(sa.select(sa.func.pg_advisory_lock(lock)))
        try:
            await connection.commit()
            return await _build(sessions, full=full)
        finally:
            await connection.execute(sa.select(sa.func.pg_advisory_unlock(lock)))
