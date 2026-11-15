"""Stored benchmark facets: parity with the live statement, per-publication rebuilds
and the plans that keep the read off the member tables."""

from __future__ import annotations

import ast
import asyncio
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from test_dataset_reads_api import (
    CURATOR,
    READER,
    STRANGER,
    _classify,
    _digest,
    _member,
    _publication,
)

from ge_api.db.tables import BenchmarkFacetPair as Pair
from ge_api.db.tables import BenchmarkFacetStale as Stale
from ge_api.db.tables import (
    CanonicalDatasetPublication,
    CanonicalDatasetTask,
    Dataset,
    SiteCounts,
    Task,
    TaskTaxonomyAssignment,
    TaskTaxonomyRegistryTerm,
    User,
)
from ge_api.db.tables import benchmark_facets as benchmark_facet_tables
from ge_api.schemas import DatasetFacets, DatasetFacetValue
from ge_api.services import dataset_facets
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
        session, name="alpha", version="2.0.0", seed="facet-alpha", task_count=5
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
    await session.flush()
    return {"alpha": alpha, "beta": beta, "old": old, "authored": authored}


async def _assert_parity(session: AsyncSession) -> None:
    """Every viewer and filter reads the same facets as the live statement."""
    for name, principal in PRINCIPALS.items():
        for filters in FILTERS:
            expected = await _live_statement(principal, session, filters)
            actual = await benchmark_facets(principal, session, filters)
            assert actual == expected, (name, filters)


async def test_stored_facets_equal_the_live_statement_for_every_viewer(
    session, users
) -> None:
    """Before the first build, after it, and after a member turns private."""
    catalog = await _catalog(session)
    await _assert_parity(session)
    await rebuild_benchmark_facets(session)
    assert await session.scalar(sa.select(sa.func.count()).select_from(Pair))
    await _assert_parity(session)
    catalog["authored"].visibility = TaskVisibility.PRIVATE
    await session.flush()
    await rebuild_benchmark_facets(session)
    await _assert_parity(session)
    author = await benchmark_facets(PRINCIPALS["author"], session, PublicationFilters())
    stranger = await benchmark_facets(
        PRINCIPALS["stranger"], session, PublicationFilters()
    )
    assert "health_medicine" in {item.key for item in author.domains}
    assert [item.benchmark_count for item in author.domains] != [
        item.benchmark_count for item in stranger.domains
    ]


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


async def test_each_write_rebuilds_only_its_publication(session, users) -> None:
    """Members, assignments, labels and visibility each rewrite one publication."""
    ids = {}
    tasks = {}
    for name in ("one", "two", "three"):
        ids[name] = await _publication(
            session, name=f"inc-{name}", seed=f"inc-{name}", task_count=2
        )
        for ordinal in range(2):
            task = await _member(
                session, ids[name], ordinal=ordinal, seed=f"inc-{name}"
            )
            await _classify(
                session,
                task,
                domain="finance_accounting",
                capability="research_information_retrieval",
            )
            tasks[name, ordinal] = task
    orphan = await _orphan(session, "inc")
    await rebuild_benchmark_facets(session)
    assert await _rewritten(session) == set()

    added = await _member(session, ids["one"], ordinal=2, seed="inc-one")
    await _classify(
        session, added, domain="health_medicine", capability="data_analysis_modeling"
    )
    assert await _rewritten(session) == {ids["one"]}

    await _drop_axis(session, tasks["two", 0], TaxonomyAxis.CAPABILITY)
    assert await _rewritten(session) == {ids["two"]}

    tasks["three", 1].domain = "Health & Medicine"
    assert await _rewritten(session) == {ids["three"]}

    tasks["one", 0].visibility = TaskVisibility.PRIVATE
    assert await _rewritten(session) == {ids["one"]}

    tasks["two", 1].title = "Renamed"
    await _classify(
        session, orphan, domain="health_medicine", capability="data_analysis_modeling"
    )
    orphan.domain = "Finance & Accounting"
    orphan.visibility = TaskVisibility.PRIVATE
    await session.flush()
    assert not await session.scalar(sa.select(sa.func.count()).select_from(Stale))
    assert await _rewritten(session) == set()

    incremental = await _stored(session)
    await session.execute(sa.update(SiteCounts).values(facets_taxonomy_version=None))
    await rebuild_benchmark_facets(session)
    assert await _stored(session) == incremental


async def _marked(session: AsyncSession) -> set[UUID]:
    """The publications the stale marks name."""
    return set((await session.scalars(sa.select(Stale.dataset_id))).all())


async def test_a_truncate_marks_every_stored_publication(session, users) -> None:
    """TRUNCATE fires no row triggers: emptying assignments rebuilds every publication
    from legacy labels, and emptying memberships leaves none of them stored."""
    ids = set()
    for name in ("one", "two"):
        dataset_id = await _publication(
            session, name=f"trunc-{name}", seed=f"trunc-{name}", task_count=1
        )
        task = await _member(session, dataset_id, ordinal=0, seed=f"trunc-{name}")
        task.domain = "office"
        await _classify(
            session,
            task,
            domain="finance_accounting",
            capability="research_information_retrieval",
        )
        ids.add(dataset_id)
    await session.flush()
    await session.execute(sa.update(CanonicalDatasetTask).values(app_identities=[]))
    await session.execute(sa.text("SET CONSTRAINTS ALL IMMEDIATE"))
    await rebuild_benchmark_facets(session)
    assert {row[0] for row in await _stored(session)} == ids

    await session.execute(sa.text("TRUNCATE task_taxonomy_assignments CASCADE"))
    assert await _marked(session) == ids
    assert await _rewritten(session) == ids
    assert {row[1:] for row in await _stored(session)} == {
        ("office", "office", None, None)
    }

    await session.execute(sa.text("TRUNCATE canonical_dataset_tasks CASCADE"))
    assert await _marked(session) == ids
    assert await _rewritten(session) == ids
    assert await _stored(session) == set()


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
    await rebuild_benchmark_facets(session)
    assert await _marked(session) == set()
    return dataset_id, members, orphan


async def _keys(session: AsyncSession) -> set[str]:
    """The domain and capability keys a signed-out visitor's facets count."""
    facets = await benchmark_facets(None, session, PublicationFilters())
    return {item.key for item in [*facets.domains, *facets.capabilities]}


async def _marks_and_rebuilds(session: AsyncSession, dataset_id: UUID) -> set[str]:
    """After a write: it marked only *dataset_id*, every viewer reads the live counts
    before and after the rebuild, and the keys read once rebuilt."""
    assert await _marked(session) == {dataset_id}
    await _assert_parity(session)
    assert await _rewritten(session) == {dataset_id}
    await _assert_parity(session)
    return await _keys(session)


async def test_a_new_member_marks_its_publication(session, users) -> None:
    """A membership row alone, for a task already classified, as publish writes it."""
    dataset_id, _members, orphan = await _built(session, "facet-pin")
    session.add(
        CanonicalDatasetTask(
            dataset_id=dataset_id,
            ordinal=2,
            source_task_id=f"upstream-{orphan.name}",
            harbor_name=f"harbor/{orphan.name}",
            bundle_path=f"tasks/{orphan.name}",
            task_id=orphan.task_id,
            task_digest=orphan.digest,
            bundle_manifest_digest=_digest(f"{orphan.name}-manifest"),
            step_count=3,
            verifier_environment_mode="separate",
            environment_type="docker",
            criterion_count=2,
            dimensions=["correctness"],
            app_identities=[],
        )
    )
    await session.flush()
    assert "mathematics" in await _marks_and_rebuilds(session, dataset_id)


async def test_a_removed_member_marks_its_publication(session, users) -> None:
    """Deleting a membership row drops its task's labels from the counts."""
    dataset_id, members, _orphan = await _built(session, "facet-drop")
    await session.execute(
        sa.delete(CanonicalDatasetTask).where(
            CanonicalDatasetTask.task_id == members[1].task_id
        )
    )
    assert "health_medicine" not in await _marks_and_rebuilds(session, dataset_id)


async def test_a_repointed_member_marks_its_publication(session, users) -> None:
    """A membership row moved to another task counts that task's labels instead."""
    dataset_id, members, orphan = await _built(session, "facet-move")
    await session.execute(
        sa.update(CanonicalDatasetTask)
        .where(CanonicalDatasetTask.task_id == members[1].task_id)
        .values(task_id=orphan.task_id, task_digest=orphan.digest)
    )
    keys = await _marks_and_rebuilds(session, dataset_id)
    assert "mathematics" in keys and "health_medicine" not in keys


def _capability_of(task: Task) -> sa.Update:
    """An UPDATE of *task*'s capability assignment."""
    return sa.update(TaskTaxonomyAssignment).where(
        TaskTaxonomyAssignment.task_id == task.task_id,
        TaskTaxonomyAssignment.axis == TaxonomyAxis.CAPABILITY.value,
    )


async def test_an_added_assignment_marks_its_publications(session, users) -> None:
    """A rollout reaching a member's missing axis adds one row under the member's
    existing classification run, as `_write_labels` adds it."""
    dataset_id, members, _orphan = await _built(session, "facet-add")
    run_id = await session.scalar(
        sa.select(TaskTaxonomyAssignment.classification_id).where(
            TaskTaxonomyAssignment.task_id == members[1].task_id
        )
    )
    session.add(
        TaskTaxonomyAssignment(
            task_id=members[1].task_id,
            taxonomy_version=TAXONOMY_REGISTRY.version,
            axis=TaxonomyAxis.CAPABILITY.value,
            term_key="data_analysis_modeling",
            classification_id=run_id,
            confidence=0.99,
            is_primary=True,
        )
    )
    await session.flush()
    assert "data_analysis_modeling" in await _marks_and_rebuilds(session, dataset_id)


async def test_an_updated_assignment_marks_its_publications(session, users) -> None:
    """An assignment moved to another term; no writer updates one today, so the
    trigger is held for the day one does."""
    dataset_id, members, _orphan = await _built(session, "facet-relabel")
    await session.execute(
        _capability_of(members[0]).values(term_key="coding_software_maintenance")
    )
    keys = await _marks_and_rebuilds(session, dataset_id)
    assert "coding_software_maintenance" in keys
    assert "research_information_retrieval" not in keys


async def test_marked_publications_read_live_until_a_rebuild_drains_them(
    session, users
) -> None:
    """A failed rebuild, or a notice lost while LISTEN reconnects, leaves the marks
    and the old pairs; every viewer still reads what the live statement reads."""
    catalog = await _catalog(session)
    await rebuild_benchmark_facets(session)
    catalog["authored"].visibility = TaskVisibility.PRIVATE
    catalog["authored"].domain = "mathematics"
    await session.flush()
    assert await _marked(session) == {catalog["alpha"]}
    await _assert_parity(session)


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


async def test_a_process_on_an_older_taxonomy_leaves_newer_pairs_alone(
    session, users
) -> None:
    """In a release overlap the older process leaves the newer one's pairs, stamp
    and marks alone; a stamp from an older taxonomy is still rebuilt forward."""
    alpha = await _publication(session, name="overlap", seed="overlap", task_count=1)
    task = await _member(session, alpha, ordinal=0, seed="overlap")
    await _classify(
        session, task, domain="finance_accounting", capability="data_analysis_modeling"
    )
    await rebuild_benchmark_facets(session)
    await _register_version(session, "v-newer", "clock_timestamp()")
    await session.execute(
        sa.update(SiteCounts).values(facets_taxonomy_version="v-newer")
    )
    built = await _stored(session)
    task.domain = "Health & Medicine"
    await session.flush()
    await rebuild_benchmark_facets(session)
    assert await session.scalar(sa.select(SiteCounts.facets_taxonomy_version)) == (
        "v-newer"
    )
    assert await _stored(session) == built
    assert await _marked(session) == {alpha}

    await _register_version(session, "v-older", "timestamptz '2000-01-01'")
    await session.execute(
        sa.update(SiteCounts).values(facets_taxonomy_version="v-older")
    )
    await rebuild_benchmark_facets(session)
    assert await session.scalar(sa.select(SiteCounts.facets_taxonomy_version)) == (
        TAXONOMY_REGISTRY.version
    )
    assert await _marked(session) == set()


async def test_repeated_writes_leave_one_mark_per_publication(session, users) -> None:
    """Marks wait for a rebuild that may not come (a release without one): a
    publication already marked is not marked again by later statements or rows."""
    dataset_id = await _publication(session, name="once", seed="once", task_count=2)
    tasks = []
    for ordinal in range(2):
        task = await _member(session, dataset_id, ordinal=ordinal, seed="once")
        await _classify(
            session,
            task,
            domain="finance_accounting",
            capability="data_analysis_modeling",
        )
        tasks.append(task)
    await rebuild_benchmark_facets(session)
    tasks[0].domain = "Health & Medicine"
    await session.flush()
    tasks[1].domain = "Health & Medicine"
    await session.flush()
    await session.execute(
        sa.update(Task)
        .where(Task.task_id.in_([task.task_id for task in tasks]))
        .values(category="Mathematics")
    )
    await _drop_axis(session, tasks[0], TaxonomyAxis.DOMAIN)
    rows = await session.scalars(sa.select(Stale.dataset_id))
    assert list(rows) == [dataset_id]


async def _committed_marks(engine: AsyncEngine, dataset_id: UUID) -> int:
    """How many committed marks name *dataset_id*."""
    async with engine.connect() as connection:
        count = await connection.scalar(
            sa.select(sa.func.count())
            .select_from(Stale)
            .where(Stale.dataset_id == dataset_id)
        )
    assert count is not None
    return count


async def test_a_writer_relying_on_a_mark_and_a_rebuild_never_wait_on_each_other(
    isolated_engine,
) -> None:
    """A writer that adds no mark holds the one it relies on until it commits, and
    a writer meeting a mark a rebuild is deleting adds its own; neither waits."""
    dataset_id = uuid4()
    mark = sa.select(sa.func.mark_benchmark_facets_stale([dataset_id]))
    async with isolated_engine.begin() as connection:
        await connection.execute(
            sa.update(SiteCounts).values(
                facets_taxonomy_version=TAXONOMY_REGISTRY.version
            )
        )
        await connection.execute(mark)
    rebuilds = async_sessionmaker(isolated_engine)
    async with isolated_engine.connect() as writer:
        await writer.begin()
        await writer.execute(mark)
        async with rebuilds() as rebuild:
            await asyncio.wait_for(rebuild_benchmark_facets(rebuild), 10)
            await rebuild.commit()
        assert await _committed_marks(isolated_engine, dataset_id) == 1
        await writer.commit()
    async with rebuilds() as rebuild:
        await rebuild_benchmark_facets(rebuild)
        await rebuild.commit()
    assert await _committed_marks(isolated_engine, dataset_id) == 0

    async with isolated_engine.begin() as connection:
        await connection.execute(mark)
    async with rebuilds() as rebuild:
        await rebuild_benchmark_facets(rebuild)
        async with isolated_engine.begin() as writer:
            await asyncio.wait_for(writer.execute(mark), 10)
        await rebuild.commit()
    assert await _committed_marks(isolated_engine, dataset_id) == 1


async def _pin(session: AsyncSession, dataset_id: UUID, tasks: list[Task]) -> None:
    """Membership rows for *tasks*, as the publish path writes them for tasks with no
    apps: after the publication row, in ordinal order."""
    for ordinal, task in enumerate(tasks):
        session.add(
            CanonicalDatasetTask(
                dataset_id=dataset_id,
                ordinal=ordinal,
                source_task_id=f"upstream-{task.name}",
                harbor_name=f"harbor/{task.name}",
                bundle_path=f"tasks/{task.name}",
                task_id=task.task_id,
                task_digest=task.digest,
                bundle_manifest_digest=_digest(f"{task.name}-manifest"),
                step_count=3,
                verifier_environment_mode="separate",
                environment_type="docker",
                criterion_count=2,
                dimensions=["correctness"],
                app_identities=[],
            )
        )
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


async def test_a_replacement_committed_between_the_two_reads_is_counted(
    isolated_engine, monkeypatch
) -> None:
    """A newer version of a benchmark committed after the marker read and before the
    facet query is counted, matching the catalog after that commit."""
    sessions = async_sessionmaker(isolated_engine, expire_on_commit=False)
    old, tasks = await _committed_catalog(sessions)

    async def replace() -> None:
        """Publish 2.0.0 pinning the same tasks, in the publish path's write order."""
        async with sessions() as writer:
            new = await _publication(
                writer, name="race", version="2.0.0", seed="race-new", task_count=2
            )
            await _pin(writer, new, tasks)
            await writer.execute(sa.text("SET CONSTRAINTS ALL IMMEDIATE"))
            await writer.commit()

    raced, sent = await _read_across(sessions, monkeypatch, replace)
    counts = {value.key: value.benchmark_count for value in raced.domains}
    assert counts.get("mathematics") == 1, raced
    # The marker read, the count that finds the new mark, and one rerun.
    assert len(sent) == 3, sent
    async with sessions() as after:
        assert raced == await _live_statement(None, after, PublicationFilters())


#: The taxonomy version a newer release's process builds the pairs for.
NEWER = "v-newer"


async def test_a_newer_releases_rebuild_between_the_two_reads_is_read_live(
    isolated_engine, monkeypatch
) -> None:
    """In a release overlap, a newer process's full rebuild committed after the stamp
    read leaves this process counting live under its own taxonomy version."""
    sessions = async_sessionmaker(isolated_engine, expire_on_commit=False)
    await _committed_catalog(sessions)

    async def newer_release() -> None:
        """Commit what a newer version's full rebuild commits: marks drained, every
        pair rewritten under its keys, the stamp moved to it."""
        async with sessions() as writer:
            built = (await writer.execute(sa.select(*dataset_facets._STORED))).all()
            await writer.execute(sa.delete(Stale))
            await writer.execute(sa.delete(Pair))
            await writer.execute(
                sa.insert(Pair),
                [
                    {
                        "dataset_id": row.dataset_id,
                        "domain_key": row.domain_key and f"{NEWER}:{row.domain_key}",
                        "domain_label": row.domain_label,
                        "capability_key": row.capability_key
                        and f"{NEWER}:{row.capability_key}",
                        "capability_label": row.capability_label,
                    }
                    for row in built
                ],
            )
            await writer.execute(
                sa.update(SiteCounts).values(facets_taxonomy_version=NEWER)
            )
            await writer.commit()

    raced, sent = await _read_across(sessions, monkeypatch, newer_release)
    keys = [value.key for value in (*raced.domains, *raced.capabilities)]
    assert not [key for key in keys if key.startswith(NEWER)], raced
    async with sessions() as after:
        assert raced == await _live_statement(None, after, PublicationFilters())
    # The stamp read, the stored count that sees the moved stamp, and one live count.
    assert len(sent) == 3, sent


async def test_site_counts_keeps_only_the_taxonomy_stamp_for_facets(session) -> None:
    """The facet build stamps its taxonomy version and nothing it never reads."""
    columns = await session.scalars(
        sa.text(
            "SELECT column_name FROM information_schema.columns"
            " WHERE table_name = 'site_counts' AND column_name LIKE 'facets%'"
        )
    )
    assert set(columns) == {"facets_taxonomy_version"}


def test_the_facet_modules_keep_docstrings_to_two_lines() -> None:
    """Code rule 2 holds every docstring the stored facets added to two lines."""
    for module in (dataset_facets, benchmark_facet_tables):
        assert module.__file__ is not None
        tree = ast.parse(Path(module.__file__).read_text())
        for node in ast.walk(tree):
            if isinstance(
                node,
                ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef,
            ):
                docstring = ast.get_docstring(node)
                if docstring is not None:
                    lines = docstring.splitlines()
                    assert len(lines) <= 2, (module.__name__, lines)


#: Tables the size where Postgres prefers an index lookup for one small publication.
FILLER_TASKS = 3000
_FILLER = (
    """INSERT INTO tasks (task_id, org, name, version, digest, state, contributor_id,
         title, domain, category, provenance, visibility)
       SELECT gen_random_uuid(), 'harbor', 'filler-' || g, 1,
         'sha256:' || encode(sha256(('filler-' || g)::bytea), 'hex'), 'draft',
         :contributor, 'Filler', 'office', 'office', 'benchmark_reference', 'benchmark'
       FROM generate_series(1, :count) g""",
    """INSERT INTO canonical_dataset_tasks (dataset_id, ordinal, source_task_id,
         harbor_name, bundle_path, task_id, task_digest, bundle_manifest_digest,
         step_count, verifier_environment_mode, environment_type, criterion_count,
         dimensions, app_identities)
       SELECT :dataset_id, row_number() OVER (ORDER BY name) - 1, 'up-' || name,
         'harbor/' || name, 'tasks/' || name, task_id, digest, digest, 3, 'separate',
         'docker', 2, ARRAY['correctness'], '{}'
       FROM tasks WHERE name LIKE 'filler-%'""",
    """INSERT INTO task_taxonomy_classification_runs (task_id, evidence_digest,
         taxonomy_version, classifier_version, provider, requested_model, status,
         decision, report_digest)
       SELECT task_id, digest, :version, 'test-v1', 'test', 'test/model', 'accepted',
         '{}', digest
       FROM tasks WHERE name LIKE 'filler-%'""",
    """INSERT INTO task_taxonomy_assignments (task_id, taxonomy_version, axis,
         term_key, classification_id, confidence, is_primary)
       SELECT r.task_id, r.taxonomy_version, t.axis, t.term_key, r.classification_id,
         0.9, true
       FROM task_taxonomy_classification_runs r
       JOIN tasks k ON k.task_id = r.task_id AND k.name LIKE 'filler-%'
       CROSS JOIN LATERAL (
         SELECT axis, term_key FROM task_taxonomy_registry_terms
         WHERE taxonomy_version = r.taxonomy_version
           AND axis IN ('domain', 'capability')
         ORDER BY md5(r.task_id::text || axis || term_key) LIMIT 2
       ) t
       ON CONFLICT DO NOTHING""",
)


async def _sized_catalog(session: AsyncSession) -> UUID:
    """A large classified publication, then a small one with a private member; the
    small one's id."""
    filler = await _publication(
        session, name="filler", seed="filler", task_count=FILLER_TASKS
    )
    for statement in _FILLER:
        await session.execute(
            sa.text(statement),
            {
                "contributor": CURATOR,
                "count": FILLER_TASKS,
                "dataset_id": filler,
                "version": TAXONOMY_REGISTRY.version,
            },
        )
    small = await _publication(session, name="small", seed="small", task_count=3)
    for ordinal in range(2):
        task = await _member(session, small, ordinal=ordinal, seed="small")
        await _classify(
            session,
            task,
            domain="finance_accounting",
            capability="research_information_retrieval",
        )
    hidden = await _member(
        session,
        small,
        ordinal=2,
        seed="small",
        contributor_id=READER,
        visibility=TaskVisibility.PRIVATE,
        provenance=TaskProvenance.CONTRIBUTED,
    )
    await _classify(
        session, hidden, domain="health_medicine", capability="data_analysis_modeling"
    )
    await session.execute(
        sa.text(
            "ANALYZE tasks, canonical_dataset_tasks, task_taxonomy_assignments,"
            " canonical_dataset_publications, benchmark_facet_pairs"
        )
    )
    return small


def _plan_nodes(plan: dict[str, Any]) -> Iterator[dict[str, Any]]:
    """Walk a plan's nodes, subplans included."""
    yield plan
    for child in plan.get("Plans", []):
        yield from _plan_nodes(child)


#: The tables the stored read must not scan.
MEMBER_TABLES = {"tasks", "task_taxonomy_assignments", "canonical_dataset_tasks"}


async def _plans(
    session: AsyncSession, run: Callable[[], Awaitable[object]], marker: str
) -> list[dict[str, Any]]:
    """The planned shape of each statement *run* sends that holds *marker*."""
    connection = await session.connection()
    sent: list[tuple[str, Any]] = []

    def capture(_conn, _cursor, statement, parameters, _context, _many) -> None:
        """Keep each statement with its parameters."""
        sent.append((statement, parameters))

    sa.event.listen(connection.sync_connection, "before_cursor_execute", capture)
    try:
        await run()
    finally:
        sa.event.remove(connection.sync_connection, "before_cursor_execute", capture)
    plans = []
    for statement, parameters in sent:
        if marker in statement:
            explained = await connection.exec_driver_sql(
                "EXPLAIN (FORMAT JSON) " + statement, parameters
            )
            plans.append(explained.scalar_one()[0]["Plan"])
    assert plans, marker
    return plans


def _member_scans(plan: dict[str, Any]) -> list[dict[str, Any]]:
    """The plan's scans of tasks, assignments and memberships."""
    return [
        node for node in _plan_nodes(plan) if node.get("Relation Name") in MEMBER_TABLES
    ]


async def test_a_publication_rebuild_reads_only_its_members_by_index(
    session, users
) -> None:
    """One small publication's rebuild looks up its members; no table is scanned."""
    small = await _sized_catalog(session)
    await rebuild_benchmark_facets(session)
    pinned = sa.select(CanonicalDatasetTask.task_id).where(
        CanonicalDatasetTask.dataset_id == small
    )
    await session.execute(
        sa.update(Task).where(Task.task_id.in_(pinned)).values(category="Mathematics")
    )
    (plan,) = await _plans(
        session,
        lambda: rebuild_benchmark_facets(session),
        "INSERT INTO benchmark_facet_pairs",
    )
    scans = _member_scans(plan)
    assert {node["Relation Name"] for node in scans} == MEMBER_TABLES, plan
    assert all("Index" in node["Node Type"] for node in scans), plan
    members = [n for n in scans if n["Relation Name"] == "canonical_dataset_tasks"]
    assert all("dataset_id" in n.get("Index Cond", "") for n in members), members


async def test_the_stored_read_reaches_members_only_for_viewer_only_tasks(
    session, users
) -> None:
    """Stored pairs answer the read; the viewer's own private members come by index."""
    await _sized_catalog(session)
    await rebuild_benchmark_facets(session)
    for name, principal in PRINCIPALS.items():
        (plan,) = await _plans(
            session,
            partial(benchmark_facets, principal, session, PublicationFilters()),
            "benchmark_facet_pairs",
        )
        scans = _member_scans(plan)
        assert all(
            node["Node Type"] in ("Index Scan", "Index Only Scan", "Bitmap Heap Scan")
            for node in scans
        ), (name, plan)
        indexed = [node for node in _plan_nodes(plan) if "Index Name" in node]
        assert any("visibility" in node["Index Name"] for node in indexed), (name, plan)


async def test_a_marked_publication_is_read_live_by_index(session, users) -> None:
    """While its mark waits for a rebuild, the read looks up only the marked
    publication's members, by index."""
    small = await _sized_catalog(session)
    await rebuild_benchmark_facets(session)
    pinned = sa.select(CanonicalDatasetTask.task_id).where(
        CanonicalDatasetTask.dataset_id == small
    )
    await session.execute(
        sa.update(Task).where(Task.task_id.in_(pinned)).values(category="Mathematics")
    )
    assert await _marked(session) == {small}
    for name, principal in PRINCIPALS.items():
        (plan,) = await _plans(
            session,
            partial(benchmark_facets, principal, session, PublicationFilters()),
            "benchmark_facet_pairs",
        )
        scans = _member_scans(plan)
        assert all(
            node["Node Type"] in ("Index Scan", "Index Only Scan", "Bitmap Heap Scan")
            for node in scans
        ), (name, plan)
        members = [n for n in scans if n["Relation Name"] == "canonical_dataset_tasks"]
        assert any("dataset_id" in n.get("Index Cond", "") for n in members), plan
