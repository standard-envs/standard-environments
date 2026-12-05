"""Task API responses: taxonomy, run readiness and fork origin, attached in batches."""

from collections.abc import Collection, Iterable, Mapping, Sequence
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from ge_api.db.base import text_array, uuid_array
from ge_api.db.tables import (
    CanonicalDatasetPublication,
    CanonicalDatasetTask,
    ForkCatchup,
    Task,
    TaskTaxonomyAssignment,
    TaskTaxonomyRegistryTerm,
)
from ge_api.schemas import ForkOriginRead, TaskRead, TaskTaxonomyAssignmentRead
from ge_api.services.run_admission import run_readiness
from ge_api.services.task_access import runnable_to, visible_to
from ge_core.models.review import ReviewState
from ge_core.ports.identity import Principal
from ge_core.task_taxonomy import TAXONOMY_REGISTRY, TaxonomyAxis


async def attach_task_taxonomy[TaskReadT: TaskRead](
    session: AsyncSession,
    reads: Sequence[TaskReadT],
) -> Sequence[TaskReadT]:
    """Populate controlled assignments without ORM lazy loading."""
    if not reads:
        return reads
    by_task: dict[UUID, dict[str, list[TaskTaxonomyAssignmentRead]]] = {
        row.task_id: {axis.value: [] for axis in TaxonomyAxis} for row in reads
    }
    rows = await session.execute(
        sa.select(
            TaskTaxonomyAssignment.task_id,
            TaskTaxonomyAssignment.axis,
            TaskTaxonomyAssignment.term_key,
            TaskTaxonomyRegistryTerm.label,
            TaskTaxonomyAssignment.is_primary,
            TaskTaxonomyAssignment.confidence,
        )
        .join(
            TaskTaxonomyRegistryTerm,
            sa.and_(
                TaskTaxonomyRegistryTerm.taxonomy_version
                == TaskTaxonomyAssignment.taxonomy_version,
                TaskTaxonomyRegistryTerm.axis == TaskTaxonomyAssignment.axis,
                TaskTaxonomyRegistryTerm.term_key == TaskTaxonomyAssignment.term_key,
            ),
        )
        .where(
            TaskTaxonomyAssignment.task_id == sa.any_(uuid_array(by_task)),
            TaskTaxonomyAssignment.taxonomy_version == TAXONOMY_REGISTRY.version,
        )
        .order_by(
            TaskTaxonomyAssignment.task_id,
            TaskTaxonomyAssignment.axis,
            TaskTaxonomyAssignment.is_primary.desc(),
            TaskTaxonomyRegistryTerm.sort_order,
        )
    )
    for task_id, axis, key, label, primary, confidence in rows:
        by_task[task_id][axis].append(
            TaskTaxonomyAssignmentRead(
                key=key,
                label=label,
                primary=primary,
                confidence=confidence,
            )
        )
    for read in reads:
        projected = by_task[read.task_id]
        read.domains = projected[TaxonomyAxis.DOMAIN.value]
        read.capabilities = projected[TaxonomyAxis.CAPABILITY.value]
        read.environments = projected[TaxonomyAxis.ENVIRONMENT.value]
    return reads


async def attach_run_readiness(
    session: AsyncSession, tasks: Sequence[Task], reads: Sequence[TaskRead]
) -> None:
    """Fill each read's `run_readiness` from its task row, in one batch."""
    readiness = await run_readiness(session, tasks)
    for read in reads:
        read.run_readiness = readiness[read.task_id]


def _nearest_names(
    parent_of: Mapping[str, str | None], named: Mapping[str, str]
) -> dict[str, str | None]:
    """Each digest's nearest published name, each link read once; a loop gets none."""
    nearest: dict[str, str | None] = dict(named)
    for start in parent_of:
        walked: list[str] = []
        digest: str | None = start
        while digest is not None and digest in parent_of and digest not in nearest:
            nearest[digest] = None  # Met again on this walk, it is a loop.
            walked.append(digest)
            digest = parent_of[digest]
        answer = nearest.get(digest) if digest else None
        nearest.update(dict.fromkeys(walked, answer))
    return nearest


async def attach_source_benchmark(
    session: AsyncSession, reads: Sequence[TaskRead]
) -> None:
    """Set each fork's `source_benchmark` to the nearest publication up its lineage, in
    one query. A task in several takes the newest, as `current_publication_ids` does."""
    parents = {read.forked_from_digest for read in reads if read.forked_from_digest}
    if not parents:
        return
    ancestor = aliased(Task)
    # A deleted middle fork ends the walk, so its descendants show no benchmark. That
    # takes a fork of a fork and a delete; keeping the name would mean storing it.
    lineage = (
        sa.select(Task.digest, Task.task_id, Task.forked_from_digest)
        .where(Task.digest == sa.any_(text_array(parents)))
        .cte("fork_lineage", recursive=True)
    )
    # `union` reads each ancestor once: forks on one chain share the walk, and a chain
    # that loops still ends, which a fork landing on a deleted fork's bytes can cause.
    lineage = lineage.union(
        sa.select(ancestor.digest, ancestor.task_id, ancestor.forked_from_digest).where(
            ancestor.digest == lineage.c.forked_from_digest
        )
    )
    # Every publication counts, not only the current one: a re-publish that drops a
    # task leaves its forks' origin alone (11 forks held such a parent, 2026-10-31).
    rows = await session.execute(
        sa.select(
            lineage.c.digest,
            lineage.c.forked_from_digest,
            CanonicalDatasetPublication.name,
        )
        .select_from(lineage)
        .outerjoin(
            CanonicalDatasetTask, CanonicalDatasetTask.task_id == lineage.c.task_id
        )
        .outerjoin(
            CanonicalDatasetPublication,
            CanonicalDatasetPublication.dataset_id == CanonicalDatasetTask.dataset_id,
        )
        .distinct(lineage.c.digest)
        .order_by(
            lineage.c.digest,
            CanonicalDatasetPublication.created_at.desc().nulls_last(),
            CanonicalDatasetPublication.dataset_id.desc(),
        )
    )
    parent_of: dict[str, str | None] = {}
    named: dict[str, str] = {}
    for digest, parent, name in rows.tuples():
        parent_of[digest] = parent
        if name is not None:
            named[digest] = name
    nearest = _nearest_names(parent_of, named)
    for read in reads:
        if read.forked_from_digest is not None:
            read.source_benchmark = nearest.get(read.forked_from_digest)


def followed_origin() -> sa.ColumnElement[str | None]:
    """The origin digest a fork version follows: its line's newest catch-up on the same
    lineage at or below its version, else its own fixed `forked_from_digest`."""
    # Postgres reads max() over the key range as one backward index probe, with no LIMIT
    # added to the page query that embeds this.
    line = aliased(ForkCatchup)
    # No caller reads another model, so the query names `Task` directly.
    newest = (
        sa.select(sa.func.max(line.from_version))
        .where(
            line.org == Task.org,
            line.name == Task.name,
            line.forked_from_digest == Task.forked_from_digest,
            line.from_version <= Task.version,
        )
        .correlate(Task)
        .scalar_subquery()
    )
    caught = (
        sa.select(ForkCatchup.origin_digest)
        .where(
            ForkCatchup.org == Task.org,
            ForkCatchup.name == Task.name,
            ForkCatchup.forked_from_digest == Task.forked_from_digest,
            ForkCatchup.from_version == newest,
        )
        .scalar_subquery()
    )
    return sa.func.coalesce(caught, Task.forked_from_digest)


def fork_origins_query(
    principal: Principal, parents: sa.Select, *, retain_ids: bool = False
) -> sa.Select:
    """Project visible origins with their newest accepted and runnable versions."""
    # Origin visibility depends on the reader; a line's immutable identity is
    # (org, name), and the fork-parent digest remains fixed for each version.
    origin = (
        sa.select(Task.task_id, Task.digest, Task.org, Task.name, Task.version)
        .where(Task.digest.in_(parents), visible_to(principal))
        .cte("fork_origin")
    )
    newer = (
        sa.select(
            origin.c.digest,
            sa.func.max(Task.version).label("latest"),
            sa.func.max(Task.version).filter(runnable_to(principal)).label("runnable"),
        )
        .select_from(origin)
        .join(
            Task,
            sa.and_(
                Task.org == origin.c.org,
                Task.name == origin.c.name,
                Task.version > origin.c.version,
            ),
        )
        .where(Task.state == ReviewState.ACCEPTED, visible_to(principal))
        .group_by(origin.c.digest)
        .subquery()
    )
    result = sa.select(
        origin.c.digest, origin.c.version, newer.c.latest, newer.c.runnable
    ).outerjoin(newer, newer.c.digest == origin.c.digest)
    if not retain_ids:
        return result
    latest = aliased(Task)
    # Family/version is unique: these are the exact rows of the visible maxima.
    return result.add_columns(
        origin.c.task_id.label("origin_task_id"),
        latest.task_id.label("latest_task_id"),
    ).outerjoin(
        latest,
        sa.and_(
            latest.org == origin.c.org,
            latest.name == origin.c.name,
            latest.version == newer.c.latest,
        ),
    )


async def fork_origins(
    session: AsyncSession, principal: Principal, parents: Collection[str]
) -> dict[str, tuple[int, int | None, bool]]:
    """Visible origins and whether the newest accepted version is runnable; one query,
    none for no parents."""
    if not parents:
        return {}
    rows = await session.execute(
        fork_origins_query(principal, sa.select(sa.func.unnest(text_array(parents))))
    )
    return {
        digest: (version, latest, latest is not None and runnable == latest)
        for digest, version, latest, runnable in rows.tuples()
    }


async def attach_fork_origin(
    session: AsyncSession,
    principal: Principal,
    reads: Sequence[TaskRead],
    *,
    retain_ids: bool = False,
) -> dict[UUID, tuple[UUID, UUID | None]]:
    """Attach visible origin facts; optionally return the two visible task ids."""
    forks = [read.task_id for read in reads if read.forked_from_digest]
    if not forks:
        return {}
    followed = (
        sa.select(Task.task_id, followed_origin().label("parent"))
        .where(Task.task_id == sa.any_(uuid_array(forks)))
        .cte("followed_origin")
    )
    origins = fork_origins_query(
        principal, sa.select(followed.c.parent), retain_ids=retain_ids
    ).subquery()
    query = (
        sa.select(
            followed.c.task_id, origins.c.version, origins.c.latest, origins.c.runnable
        )
        .select_from(followed)
        .join(origins, origins.c.digest == followed.c.parent)
    )
    if retain_ids:
        query = query.add_columns(origins.c.origin_task_id, origins.c.latest_task_id)
    rows = await session.execute(query)
    found = {}
    identities = {}
    for task_id, version, latest, runnable, *ids in rows.tuples():
        found[task_id] = (version, latest, latest is not None and runnable == latest)
        if retain_ids:
            identities[task_id] = (ids[0], ids[1])
    for read in reads:
        if read.task_id not in found:
            continue
        version, latest, copyable = found[read.task_id]
        read.fork_origin = ForkOriginRead(
            version=version,
            latest_version=latest,
            can_update=copyable
            and read.contributor_id == principal.user_id
            and read.superseded_by_task_id is None,
        )
    return identities


async def task_reads(
    session: AsyncSession,
    tasks: Iterable[Task],
    *,
    principal: Principal | None,
) -> list[TaskRead]:
    """Serialize task rows with their taxonomy, run readiness, source benchmark and the
    fork origin *principal* may open; None, a page with no viewer, names no origin."""
    rows = list(tasks)
    reads = [TaskRead.model_validate(task) for task in rows]
    await attach_task_taxonomy(session, reads)
    await attach_run_readiness(session, rows, reads)
    await attach_source_benchmark(session, reads)
    if principal is not None:
        await attach_fork_origin(session, principal, reads)
    return reads


async def task_read(
    session: AsyncSession, task: Task, *, principal: Principal | None
) -> TaskRead:
    """Serialize one task with controlled taxonomy assignments."""
    return (await task_reads(session, (task,), principal=principal))[0]


__all__ = [
    "attach_fork_origin",
    "attach_run_readiness",
    "attach_source_benchmark",
    "attach_task_taxonomy",
    "followed_origin",
    "fork_origins",
    "fork_origins_query",
    "task_read",
    "task_reads",
]
