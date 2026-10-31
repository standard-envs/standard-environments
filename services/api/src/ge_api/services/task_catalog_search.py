"""Search the public catalog: tasks in current publications, across every benchmark."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import CanonicalDatasetPublication as Publication
from ge_api.db.tables import CanonicalDatasetTask as Membership
from ge_api.db.tables import Task, TaskTaxonomyAssignment
from ge_api.schemas import RunReadinessRead
from ge_api.services.dataset_filters import (
    current_publication_ids,
    task_text_match,
    taxonomy_match,
)
from ge_api.services.run_admission import admitted_by_columns, run_readiness
from ge_api.services.run_visibility import task_graded_trial_count
from ge_core.models.task import TaskVisibility
from ge_core.task_taxonomy import TAXONOMY_REGISTRY, TaxonomyAxis

#: Each bound a search may set, on the fact it bounds. An undeclared limit is unknown,
#: so a bound leaves it out; a task declaring no GPUs asks for none.
LIMIT_COLUMNS: Mapping[str, Any] = {
    "max_agent_timeout_sec": Task.declared_agent_timeout_sec,
    "max_cpus": Task.declared_cpus,
    "max_memory_mb": Task.declared_memory_mb,
    "max_gpus": sa.func.coalesce(Task.declared_gpus, 0),
    "max_mcp_servers": Task.declared_mcp_servers,
    "max_instruction_bytes": Task.declared_instruction_bytes,
}


@dataclass(frozen=True, slots=True)
class CatalogFilters:
    """What a catalog search narrows by; each field is its own condition."""

    q: str = ""
    domains: tuple[str, ...] = ()
    capabilities: tuple[str, ...] = ()
    environments: tuple[str, ...] = ()
    benchmarks: tuple[str, ...] = ()
    limits: Mapping[str, float] = field(default_factory=dict)
    no_required_keys: bool = False
    include_not_runnable: bool = False
    task_ids: tuple[UUID, ...] = ()


@dataclass(frozen=True, slots=True)
class CatalogRow:
    """One task: its benchmark, labels by axis, graded trials and admission."""

    task: Task
    benchmark: str
    labels: Mapping[str, tuple[str, ...]]
    graded_trial_count: int
    readiness: RunReadinessRead


@dataclass(frozen=True, slots=True)
class CatalogPage:
    """One page, the total across pages, and that total per benchmark."""

    rows: tuple[CatalogRow, ...]
    total: int
    by_benchmark: Mapping[str, int]


def public_catalog_task() -> tuple[sa.ColumnElement[bool], ...]:
    """A public, unsuperseded task; a caller's own access never widens this."""
    return (
        Task.visibility == TaskVisibility.BENCHMARK,
        Task.superseded_by_task_id.is_(None),
    )


def _members(filters: CatalogFilters) -> sa.Select[tuple[UUID, str]]:
    """Each match once, under the first of its current benchmarks by name."""
    conditions = list(public_catalog_task())
    if filters.domains:
        conditions.append(
            taxonomy_match(TaxonomyAxis.DOMAIN, filters.domains, Task.domain)
        )
    if filters.capabilities:
        conditions.append(
            taxonomy_match(TaxonomyAxis.CAPABILITY, filters.capabilities, Task.category)
        )
    if filters.environments:
        conditions.append(
            taxonomy_match(TaxonomyAxis.ENVIRONMENT, filters.environments)
        )
    if filters.benchmarks:
        conditions.append(Publication.name.in_(filters.benchmarks))
    if filters.q:
        conditions.append(task_text_match(filters.q))
    conditions.extend(
        LIMIT_COLUMNS[name] <= bound for name, bound in filters.limits.items()
    )
    if filters.no_required_keys:
        conditions.append(sa.func.cardinality(Task.declared_env_names) == 0)
    if not filters.include_not_runnable:
        conditions.append(admitted_by_columns())
    if filters.task_ids:
        # One array parameter: a list past 32,767 ids would break one bind per id.
        ids = sa.bindparam("ids", list(filters.task_ids), type_=ARRAY(sa.Uuid))
        conditions.append(Task.task_id == sa.any_(ids))
    return (
        sa.select(Task.task_id, Publication.name.label("benchmark"))
        .join(
            Membership,
            sa.and_(
                Membership.task_id == Task.task_id,
                Membership.task_digest == Task.digest,
            ),
        )
        .join(Publication, Publication.dataset_id == Membership.dataset_id)
        .where(Publication.dataset_id.in_(current_publication_ids()), *conditions)
        .distinct(Task.task_id)
        .order_by(Task.task_id, Publication.name)
    )


async def catalog_tasks(
    session: AsyncSession, task_ids: Sequence[UUID]
) -> dict[UUID, tuple[Task, str]]:
    """Of *task_ids*, those a search could return now, each with its benchmark."""
    if not task_ids:
        return {}
    hits = _members(CatalogFilters(task_ids=tuple(task_ids))).subquery()
    rows = await session.execute(
        sa.select(Task, hits.c.benchmark).join(hits, hits.c.task_id == Task.task_id)
    )
    return {task.task_id: (task, name) for task, name in rows.tuples()}


async def _labels(
    session: AsyncSession, task_ids: list[UUID]
) -> dict[UUID, dict[str, tuple[str, ...]]]:
    """Each task's controlled labels by axis."""
    found: dict[UUID, dict[str, list[str]]] = defaultdict(lambda: defaultdict(list))
    assignments = await session.execute(
        sa.select(
            TaskTaxonomyAssignment.task_id,
            TaskTaxonomyAssignment.axis,
            TaskTaxonomyAssignment.term_key,
        )
        .where(
            TaskTaxonomyAssignment.task_id.in_(task_ids),
            TaskTaxonomyAssignment.taxonomy_version == TAXONOMY_REGISTRY.version,
        )
        .order_by(TaskTaxonomyAssignment.term_key)
    )
    for task_id, axis, key in assignments.tuples():
        term = TAXONOMY_REGISTRY.term(TaxonomyAxis(axis), key)
        found[task_id][axis].append(term.label if term else key)
    return {
        task_id: {axis: tuple(labels) for axis, labels in axes.items()}
        for task_id, axes in found.items()
    }


async def search_catalog(
    session: AsyncSession,
    filters: CatalogFilters,
    *,
    seed: str,
    limit: int,
    offset: int,
) -> CatalogPage:
    """A page in the order *seed* gives, so one page is a fair sample of its matches."""
    hits = _members(filters).cte("catalog_hits")
    counts = await session.execute(
        sa.select(hits.c.benchmark, sa.func.count()).group_by(hits.c.benchmark)
    )
    by_benchmark = dict(counts.tuples().all())
    page = await session.execute(
        sa.select(Task, hits.c.benchmark, task_graded_trial_count(None))
        .join(hits, hits.c.task_id == Task.task_id)
        .order_by(sa.func.md5(sa.func.concat(sa.cast(Task.task_id, sa.Text), seed)))
        .limit(limit)
        .offset(offset)
    )
    matched = page.tuples().all()
    tasks = [task for task, _, _ in matched]
    labels = await _labels(session, [task.task_id for task in tasks])
    readiness = await run_readiness(session, tasks)
    return CatalogPage(
        rows=tuple(
            CatalogRow(
                task=task,
                benchmark=benchmark,
                labels=labels.get(task.task_id, {}),
                graded_trial_count=graded,
                readiness=readiness[task.task_id],
            )
            for task, benchmark, graded in matched
        ),
        total=sum(by_benchmark.values()),
        by_benchmark=by_benchmark,
    )
