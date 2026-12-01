"""Helpers other tests import, kept after STA-107 deleted this file's tests."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import replace
from typing import Any
from uuid import UUID

import pytest
import sqlalchemy as sa
from dataset_reads_api_support import (
    CURATOR,
    READER,
    STRANGER,
    _classify,
    _digest,
    _member,
    _publication,
)
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.tables import BenchmarkFacetPair as Pair
from ge_api.db.tables import BenchmarkFacetStale as Stale
from ge_api.db.tables import (
    CanonicalDatasetPublication,
    CanonicalDatasetTask,
    Dataset,
    Task,
    TaskTaxonomyAssignment,
    TaskTaxonomyRegistryTerm,
    User,
)
from ge_api.schemas import DatasetFacets, DatasetFacetValue
from ge_api.services.dataset_facets import (
    benchmark_facets,
    rebuild_benchmark_facets,
)
from ge_api.services.dataset_filters import (
    PublicationFilters,
    controlled_filter_keys,
    matching_members,
    publication_conditions,
    with_text_task_ids,
)
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskProvenance, TaskVisibility
from ge_core.ports.identity import Principal, Role
from ge_core.task_taxonomy import TAXONOMY_REGISTRY, TaxonomyAxis

PRINCIPALS = {
    "signed-out": None,
    "stranger": Principal(user_id=STRANGER, role=Role.CONTRIBUTOR),
    "author": Principal(user_id=READER, role=Role.CONTRIBUTOR),
    "admin": Principal(user_id=CURATOR, role=Role.ADMIN),
}
FILTERS = (
    PublicationFilters(),
    PublicationFilters(domains=("finance_accounting",)),
    PublicationFilters(domains=("Finance & Accounting",)),
    PublicationFilters(domains=("office",)),
    PublicationFilters(capabilities=("research_information_retrieval",)),
    PublicationFilters(capabilities=("coding_software_maintenance",)),
    PublicationFilters(
        domains=("health_medicine",), capabilities=("research_information_retrieval",)
    ),
    PublicationFilters(domains=("mathematics",)),
    PublicationFilters(q="alpha"),
    PublicationFilters(q="beta corpus", domains=("health_medicine",)),
)


async def _live_statement(
    principal: Principal | None,
    session: AsyncSession,
    filters: PublicationFilters,
) -> DatasetFacets:
    """The facets route's statement before stored pairs, kept as the parity oracle."""
    filters = await with_text_task_ids(filters)
    queries = []
    members_by_filter: dict[PublicationFilters, sa.CTE] = {}
    for axis in (TaxonomyAxis.DOMAIN, TaxonomyAxis.CAPABILITY):
        scoped = replace(
            filters,
            domains=() if axis is TaxonomyAxis.DOMAIN else filters.domains,
            capabilities=()
            if axis is TaxonomyAxis.CAPABILITY
            else filters.capabilities,
        )
        if scoped not in members_by_filter:
            members_by_filter[scoped] = (
                matching_members(principal, scoped)
                .add_columns(Task.domain, Task.category)
                .join(
                    CanonicalDatasetPublication,
                    CanonicalDatasetPublication.dataset_id
                    == CanonicalDatasetTask.dataset_id,
                )
                .join(
                    Dataset,
                    Dataset.dataset_id == CanonicalDatasetPublication.dataset_id,
                )
                .where(
                    *publication_conditions(principal, scoped, membership_joined=True)
                )
                .cte(f"visible_{axis.value}_benchmark_members")
            )
        members = members_by_filter[scoped]
        controlled_rows = (
            sa.select(
                sa.literal(axis.value).label("axis"),
                TaskTaxonomyRegistryTerm.term_key,
                TaskTaxonomyRegistryTerm.label,
                members.c.dataset_id,
            )
            .select_from(members)
            .join(
                TaskTaxonomyAssignment,
                TaskTaxonomyAssignment.task_id == members.c.task_id,
            )
            .join(
                TaskTaxonomyRegistryTerm,
                sa.and_(
                    TaskTaxonomyRegistryTerm.taxonomy_version
                    == TaskTaxonomyAssignment.taxonomy_version,
                    TaskTaxonomyRegistryTerm.axis == TaskTaxonomyAssignment.axis,
                    TaskTaxonomyRegistryTerm.term_key
                    == TaskTaxonomyAssignment.term_key,
                ),
            )
            .where(
                TaskTaxonomyAssignment.taxonomy_version == TAXONOMY_REGISTRY.version,
                TaskTaxonomyAssignment.axis == axis.value,
            )
        )
        terms = TAXONOMY_REGISTRY.terms_for(axis)
        legacy_value = (
            members.c.domain if axis is TaxonomyAxis.DOMAIN else members.c.category
        )
        legacy_key = sa.case(
            *(
                (sa.or_(legacy_value == term.key, legacy_value == term.label), term.key)
                for term in terms
            ),
            else_=sa.cast(legacy_value, sa.String),
        )
        legacy_label = sa.case(
            *(
                (
                    sa.or_(legacy_value == term.key, legacy_value == term.label),
                    term.label,
                )
                for term in terms
            ),
            else_=sa.cast(legacy_value, sa.String),
        )
        legacy_rows = (
            sa.select(
                sa.literal(axis.value).label("axis"),
                legacy_key.label("term_key"),
                legacy_label.label("label"),
                members.c.dataset_id,
            )
            .select_from(members)
            .where(
                legacy_value.is_not(None),
                sa.func.btrim(legacy_value) != "",
                ~sa.exists().where(
                    TaskTaxonomyAssignment.task_id == members.c.task_id,
                    TaskTaxonomyAssignment.taxonomy_version
                    == TAXONOMY_REGISTRY.version,
                    TaskTaxonomyAssignment.axis == axis.value,
                ),
            )
        )
        facet_rows = sa.union_all(
            controlled_rows.distinct(), legacy_rows.distinct()
        ).subquery(f"{axis.value}_facet_rows")
        queries.append(
            sa.select(
                facet_rows.c.axis,
                facet_rows.c.term_key,
                facet_rows.c.label,
                sa.func.count(sa.distinct(facet_rows.c.dataset_id)).label(
                    "benchmark_count"
                ),
            ).group_by(facet_rows.c.axis, facet_rows.c.term_key, facet_rows.c.label)
        )
    rows = await session.execute(
        sa.union_all(*queries).order_by("axis", sa.desc("benchmark_count"), "label")
    )
    values: dict[str, list[DatasetFacetValue]] = {"domain": [], "capability": []}
    for axis_value, key, label, total in rows:
        values[axis_value].append(
            DatasetFacetValue(key=key, label=label, value=label, benchmark_count=total)
        )
    for axis, selected in (
        (TaxonomyAxis.DOMAIN, filters.domains),
        (TaxonomyAxis.CAPABILITY, filters.capabilities),
    ):
        present = {item.key for item in values[axis.value]}
        for key in controlled_filter_keys(axis, selected):
            term = TAXONOMY_REGISTRY.term(axis, key)
            if term is not None and key not in present:
                values[axis.value].append(
                    DatasetFacetValue(
                        key=key, label=term.label, value=term.label, benchmark_count=0
                    )
                )
                present.add(key)
    return DatasetFacets(
        domains=values["domain"],
        capabilities=values["capability"],
        categories=values["capability"],
    )


async def _labelled(
    session: AsyncSession,
    dataset_id: UUID,
    *,
    ordinal: int,
    seed: str,
    domain: str | None,
    category: str | None,
    contributor_id: str = CURATOR,
) -> Task:
    """A member carrying only legacy labels, as tasks did before classification."""
    task = await _member(
        session, dataset_id, ordinal=ordinal, seed=seed, contributor_id=contributor_id
    )
    task.domain = domain
    task.category = category
    await session.flush()
    return task


async def _drop_axis(session: AsyncSession, task: Task, axis: TaxonomyAxis) -> None:
    """Remove *task*'s assignment on *axis*, as a rollout that has not reached it."""
    await session.execute(
        sa.delete(TaskTaxonomyAssignment).where(
            TaskTaxonomyAssignment.task_id == task.task_id,
            TaskTaxonomyAssignment.axis == axis.value,
        )
    )


async def _catalog(session: AsyncSession) -> dict[str, Any]:
    """Current and superseded publications with classified, legacy, mixed and
    author-owned members, plus one task in no publication."""
    old = await _publication(session, name="alpha", seed="facet-old", task_count=1)
    stale = await _member(session, old, ordinal=0, seed="facet-old")
    await _classify(
        session, stale, domain="mathematics", capability="data_analysis_modeling"
    )
    await session.execute(
        sa.update(CanonicalDatasetPublication)
        .where(CanonicalDatasetPublication.dataset_id == old)
        .values(created_at=sa.func.now() - sa.text("interval '30 days'"))
    )
    alpha = await _publication(
        session, name="alpha", version="2.0.0", seed="facet-alpha", task_count=4
    )
    classified = await _member(session, alpha, ordinal=0, seed="facet-alpha")
    await _classify(
        session,
        classified,
        domain="finance_accounting",
        capability="research_information_retrieval",
    )
    await _labelled(
        session,
        alpha,
        ordinal=1,
        seed="facet-alpha",
        domain="Finance & Accounting",
        category="Research & Information Retrieval",
    )
    await _labelled(
        session, alpha, ordinal=2, seed="facet-alpha", domain="office", category="  "
    )
    authored = await _member(
        session, alpha, ordinal=3, seed="facet-alpha", contributor_id=READER
    )
    await _classify(
        session,
        authored,
        domain="health_medicine",
        capability="coding_software_maintenance",
    )
    beta = await _publication(session, name="beta", seed="facet-beta", task_count=2)
    mixed = await _member(session, beta, ordinal=0, seed="facet-beta")
    mixed.category = "Coding & Software Maintenance"
    await _classify(
        session,
        mixed,
        domain="health_medicine",
        capability="research_information_retrieval",
    )
    await _drop_axis(session, mixed, TaxonomyAxis.CAPABILITY)
    await _labelled(
        session, beta, ordinal=1, seed="facet-beta", domain=None, category="office"
    )
    await _without_apps(session, old, alpha, beta)
    await session.execute(sa.text("SET CONSTRAINTS ALL IMMEDIATE"))
    return {"alpha": alpha, "beta": beta, "old": old, "authored": authored}


async def _assert_parity(session: AsyncSession) -> None:
    """Every viewer and filter reads the same facets as the live statement."""
    for name, principal in PRINCIPALS.items():
        for filters in FILTERS:
            expected = await _live_statement(principal, session, filters)
            actual = await benchmark_facets(principal, session, filters)
            assert actual == expected, (name, filters)


async def _pair_ids(session: AsyncSession) -> dict[UUID, set[int]]:
    """Each publication's stored pair ids."""
    rows = await session.execute(sa.select(Pair.dataset_id, Pair.pair_id))
    found: dict[UUID, set[int]] = {}
    for dataset_id, pair_id in rows:
        found.setdefault(dataset_id, set()).add(pair_id)
    return found


async def _rewritten(session: AsyncSession) -> set[UUID]:
    """Rebuild, and name the publications whose stored rows were replaced."""
    await session.flush()
    before = await _pair_ids(session)
    await rebuild_benchmark_facets(session)
    after = await _pair_ids(session)
    assert not await session.scalar(sa.select(sa.func.count()).select_from(Stale))
    return {
        dataset_id
        for dataset_id in before.keys() | after.keys()
        if before.get(dataset_id) != after.get(dataset_id)
    }


async def _stored(session: AsyncSession) -> set[tuple[Any, ...]]:
    """The stored pairs, without their ids."""
    rows = await session.execute(
        sa.select(
            Pair.dataset_id,
            Pair.domain_key,
            Pair.domain_label,
            Pair.capability_key,
            Pair.capability_label,
        )
    )
    return {tuple(row) for row in rows}


async def _orphan(session: AsyncSession, seed: str) -> Task:
    """A benchmark task no publication pins."""
    task = Task(
        org="harbor",
        name=f"orphan-{seed}",
        version=1,
        digest=_digest(f"orphan-{seed}"),
        archive_digest=_digest(f"orphan-a-{seed}"),
        contributor_id=CURATOR,
        title="Orphan",
        domain="office",
        state=ReviewState.DRAFT,
        provenance=TaskProvenance.BENCHMARK_REFERENCE,
    )
    task.visibility = TaskVisibility.BENCHMARK
    session.add(task)
    await session.flush()
    return task


async def _marked(session: AsyncSession) -> set[UUID]:
    """The publications the stale marks name."""
    return set((await session.scalars(sa.select(Stale.dataset_id))).all())


async def _without_apps(session: AsyncSession, *dataset_ids: UUID) -> None:
    """Members of *dataset_ids* that use no app, so the deferred check that each app
    binds a component passes without one."""
    await session.flush()
    await session.execute(
        sa.update(CanonicalDatasetTask)
        .where(CanonicalDatasetTask.dataset_id.in_(dataset_ids))
        .values(app_identities=[])
    )


async def _built(session: AsyncSession, seed: str) -> tuple[UUID, list[Task], Task]:
    """A built publication of two classified members, the second with no capability
    yet, and a classified task no publication pins."""
    dataset_id = await _publication(session, name=seed, seed=seed, task_count=2)
    members = [await _member(session, dataset_id, ordinal=n, seed=seed) for n in (0, 1)]
    await _classify(
        session,
        members[0],
        domain="finance_accounting",
        capability="research_information_retrieval",
    )
    await _classify(
        session,
        members[1],
        domain="health_medicine",
        capability="data_analysis_modeling",
    )
    await _drop_axis(session, members[1], TaxonomyAxis.CAPABILITY)
    orphan = await _orphan(session, seed)
    await _classify(
        session, orphan, domain="mathematics", capability="coding_software_maintenance"
    )
    await _without_apps(session, dataset_id)
    await rebuild_benchmark_facets(session)
    assert await _marked(session) == set()
    return dataset_id, members, orphan


async def _keys(session: AsyncSession) -> set[str]:
    """The domain and capability keys a signed-out visitor's facets count."""
    facets = await benchmark_facets(None, session, PublicationFilters())
    return {item.key for item in [*facets.domains, *facets.capabilities]}


async def _task_count(session: AsyncSession, dataset_id: UUID, count: int) -> None:
    """Set *dataset_id*'s `task_count`, which publish writes with its members."""
    await session.execute(
        sa.update(Dataset)
        .where(Dataset.dataset_id == dataset_id)
        .values(task_count=count)
    )


async def _marks_and_rebuilds(session: AsyncSession, *dataset_ids: UUID) -> set[str]:
    """After a write the deferred checks pass, it marked only *dataset_ids*, every
    viewer reads live counts before and after the rebuild; the keys read after it."""
    await session.execute(sa.text("SET CONSTRAINTS ALL IMMEDIATE"))
    assert await _marked(session) == set(dataset_ids)
    await _assert_parity(session)
    assert await _rewritten(session) == set(dataset_ids)
    await _assert_parity(session)
    return await _keys(session)


def _capability_of(task: Task) -> sa.Update:
    """An UPDATE of *task*'s capability assignment."""
    return sa.update(TaskTaxonomyAssignment).where(
        TaskTaxonomyAssignment.task_id == task.task_id,
        TaskTaxonomyAssignment.axis == TaxonomyAxis.CAPABILITY.value,
    )


async def _register_version(session: AsyncSession, version: str, at: str) -> None:
    """Copy the registry's terms under *version*, registered at *at*."""
    term = TaskTaxonomyRegistryTerm
    columns = (term.axis, term.term_key, term.label, term.definition, term.sort_order)
    await session.execute(
        sa.insert(term).from_select(
            (term.taxonomy_version, *columns, term.created_at),
            sa.select(sa.literal(version), *columns, sa.text(at)).where(
                term.taxonomy_version == TAXONOMY_REGISTRY.version
            ),
        )
    )


def _membership(dataset_id: UUID, ordinal: int, task: Task) -> dict[str, Any]:
    """The columns of a membership pinning *task* at *ordinal*, as publish writes them
    for a task with no apps."""
    return {
        "dataset_id": dataset_id,
        "ordinal": ordinal,
        "source_task_id": f"upstream-{task.name}",
        "harbor_name": f"harbor/{task.name}",
        "bundle_path": f"tasks/{task.name}",
        "task_id": task.task_id,
        "task_digest": task.digest,
        "bundle_manifest_digest": _digest(f"{task.name}-manifest"),
        "step_count": 3,
        "verifier_environment_mode": "separate",
        "environment_type": "docker",
        "criterion_count": 2,
        "dimensions": ["correctness"],
        "app_identities": [],
    }


async def _pin(session: AsyncSession, dataset_id: UUID, tasks: list[Task]) -> None:
    """Membership rows for *tasks*, as the publish path writes them for tasks with no
    apps: after the publication row, in ordinal order."""
    for ordinal, task in enumerate(tasks):
        session.add(CanonicalDatasetTask(**_membership(dataset_id, ordinal, task)))
    await session.flush()


async def _committed_catalog(
    sessions: async_sessionmaker[AsyncSession],
) -> tuple[UUID, list[Task]]:
    """One built publication of two classified tasks, committed; its id and tasks."""
    async with sessions() as setup:
        setup.add(User(user_id=CURATOR, role=Role.ADMIN, display_name="Dev Admin"))
        await setup.flush()
        tasks = []
        for ordinal in range(2):
            task = Task(
                org="harbor",
                name=f"task-race-{ordinal}",
                version=1,
                digest=_digest(f"race{ordinal}"),
                archive_digest=_digest(f"race-a{ordinal}"),
                contributor_id=CURATOR,
                title=f"Task race{ordinal}",
                domain="office",
                state=ReviewState.DRAFT,
                provenance=TaskProvenance.BENCHMARK_REFERENCE,
            )
            task.visibility = TaskVisibility.BENCHMARK
            setup.add(task)
            await setup.flush()
            await _classify(
                setup, task, domain="mathematics", capability="data_analysis_modeling"
            )
            tasks.append(task)
        old = await _publication(setup, name="race", seed="race-old", task_count=2)
        await _pin(setup, old, tasks)
        await rebuild_benchmark_facets(setup)
        await setup.commit()
    return old, tasks


async def _read_across(
    sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    write: Callable[[], Awaitable[None]],
) -> tuple[DatasetFacets, list[object]]:
    """Signed-out facets with *write* committed right after the first statement; the
    facets and every statement sent."""
    async with sessions() as reader:
        execute = reader.execute
        pending = [write]
        sent: list[object] = []

        async def execute_then_write(*args: Any, **kwargs: Any) -> Any:
            """Run the statement, then commit *write* after the first one."""
            sent.append(args[0])
            result = await execute(*args, **kwargs)
            while pending:
                await pending.pop()()
            return result

        monkeypatch.setattr(reader, "execute", execute_then_write)
        return await benchmark_facets(None, reader, PublicationFilters()), sent


#: The taxonomy version a newer release's process builds the pairs for.
NEWER = "v-newer"
