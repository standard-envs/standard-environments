"""Shared publication and membership predicates for benchmark discovery."""

from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from functools import cached_property
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import InstrumentedAttribute

from ge_api.db.tables import (
    BenchmarkSearchChunk,
    Dataset,
    Task,
    TaskTaxonomyAssignment,
)
from ge_api.db.tables import CanonicalDatasetPublication as Publication
from ge_api.db.tables import CanonicalDatasetTask as Membership
from ge_api.services.catalog_search import (
    PUBLISHED,
    CatalogQuery,
    SearchScope,
    dataset_counts,
    facet_term,
    matching_task_ids,
    split_words,
)
from ge_api.services.visibility import visible_to
from ge_core.ports.identity import Principal
from ge_core.task_taxonomy import TAXONOMY_REGISTRY, TaxonomyAxis


@dataclass(frozen=True)
class PublicationFilters:
    q: str = ""
    domains: tuple[str, ...] = ()
    capabilities: tuple[str, ...] = ()
    search_tasks: bool = False
    #: Also match *q* in generated metadata; only the builder's search asks for it.
    search_metadata: bool = False
    #: What the index found for *q*, per benchmark, for the benchmark list.
    text_counts: Mapping[UUID, int] | None = field(default=None, compare=False)
    #: What the index found for *q*, per task, for a query that joins members.
    text_task_ids: list[UUID] | None = field(default=None, compare=False)

    @cached_property
    def words(self) -> tuple[str, ...]:
        """The pieces of *q* a match must hold; none means no keyword filter."""
        return split_words(self.q)

    @property
    def searches_tasks(self) -> bool:
        """Whether *q* holds a word and the index searches task text for it."""
        return bool(self.words) and self.search_tasks

    @property
    def filters_tasks(self) -> bool:
        return bool(self.domains or self.capabilities or self.searches_tasks)


#: The facet kind that names a benchmark in the search index.
BENCHMARK_FACET = "benchmark"


def _assigned_tasks(axis: str, keys: tuple[str, ...]) -> sa.Select[tuple[UUID]]:
    """Tasks assigned one of *keys* on *axis*."""
    return sa.select(TaskTaxonomyAssignment.task_id).where(
        TaskTaxonomyAssignment.taxonomy_version == TAXONOMY_REGISTRY.version,
        TaskTaxonomyAssignment.axis == axis,
        TaskTaxonomyAssignment.term_key.in_(keys),
    )


def controlled_filter_keys(
    axis: TaxonomyAxis, values: tuple[str, ...]
) -> tuple[str, ...]:
    """*values* as task keys: a task term's label is taken as its key."""
    # Review: `multiple` labels benchmarks, so no classified task carries it. A task's
    # legacy free-form domain of "multiple" matches like any legacy value, and facets
    # list it the same way; dropping it here alone would leave the routes disagreeing.
    label_keys = {term.label: term.key for term in TAXONOMY_REGISTRY.terms_for(axis)}
    return tuple(dict.fromkeys(label_keys.get(value, value) for value in values))


def _legacy_values(axis: TaxonomyAxis, keys: tuple[str, ...]) -> tuple[str, ...]:
    values = set(keys)
    values.update(
        term.label
        for key in keys
        if (term := TAXONOMY_REGISTRY.term(axis, key)) is not None
    )
    return tuple(values)


def current_publication_ids() -> sa.Select[tuple[UUID]]:
    """Select the newest publication per name with stable UUID tie-breaking."""
    return (
        sa.select(Publication.dataset_id)
        .distinct(Publication.name)
        .order_by(
            Publication.name,
            Publication.created_at.desc(),
            Publication.dataset_id.desc(),
        )
    )


#: The column each axis fell back to before tasks carried assignments.
LEGACY_COLUMNS: Mapping[TaxonomyAxis, InstrumentedAttribute[str | None]] = {
    TaxonomyAxis.DOMAIN: Task.domain,
    TaxonomyAxis.CAPABILITY: Task.category,
}


def taxonomy_match(
    axis: TaxonomyAxis, values: tuple[str, ...]
) -> sa.ColumnElement[bool]:
    """A task assigned one of *values*; one with no assignment on the axis may still
    match on its legacy column. A set, so Postgres joins it, not probes it per row."""
    keys = controlled_filter_keys(axis, values)
    legacy = LEGACY_COLUMNS.get(axis)
    if legacy is None:
        return Task.task_id.in_(_assigned_tasks(axis.value, keys))
    # One select, not a UNION: a UNION's output has no statistics, so Postgres guesses
    # 200 rows and picks a nested loop that ran past 15 seconds on two filters.
    on_axis = sa.and_(
        TaskTaxonomyAssignment.task_id == Task.task_id,
        TaskTaxonomyAssignment.taxonomy_version == TAXONOMY_REGISTRY.version,
        TaskTaxonomyAssignment.axis == axis.value,
    )
    matches = sa.or_(
        TaskTaxonomyAssignment.term_key.in_(keys),
        sa.and_(
            TaskTaxonomyAssignment.task_id.is_(None),
            legacy.in_(_legacy_values(axis, keys)),
        ),
    )
    return Task.task_id.in_(
        sa.select(Task.task_id)
        .outerjoin(TaskTaxonomyAssignment, on_axis)
        .where(matches)
        .correlate(None)
    )


def taxonomy_facet_terms(
    axis: TaxonomyAxis, values: tuple[str, ...]
) -> tuple[str, ...]:
    """The index terms for *values* on *axis*, each spelling `taxonomy_match` takes."""
    keys = controlled_filter_keys(axis, values)
    spellings = _legacy_values(axis, keys) if axis in LEGACY_COLUMNS else keys
    return tuple(facet_term(axis.value, spelling) for spelling in spellings)


def _text_query(filters: PublicationFilters, *, with_taxonomy: bool) -> CatalogQuery:
    """*filters*' text as one index lookup, in the scope its path reads."""
    axes = (
        (TaxonomyAxis.DOMAIN, filters.domains),
        (TaxonomyAxis.CAPABILITY, filters.capabilities),
    )
    return CatalogQuery(
        filters.words,
        SearchScope.BUILDER_BENCHMARKS
        if filters.search_metadata
        else SearchScope.BENCHMARKS_PAGE,
        (
            (PUBLISHED,),
            *(
                taxonomy_facet_terms(axis, values)
                for axis, values in axes
                if with_taxonomy and values
            ),
        ),
    )


async def with_text_counts(filters: PublicationFilters) -> PublicationFilters:
    """*filters* with the index's per-benchmark counts, when it searches tasks."""
    # Review: no private member counts under a dataset, though Community may index it.
    # Production has none: 0 of 170,969 benchmark members are non-public (2026-11-09).
    if not filters.searches_tasks:
        return filters
    counts = await dataset_counts(_text_query(filters, with_taxonomy=True))
    return replace(filters, text_counts=counts)


async def with_text_task_ids(filters: PublicationFilters) -> PublicationFilters:
    """*filters* with the tasks the index found; taxonomy stays in the member query."""
    if not filters.searches_tasks:
        return filters
    found = await matching_task_ids(_text_query(filters, with_taxonomy=False))
    return replace(filters, text_task_ids=found)


def _metadata_holds(word: str) -> sa.ColumnElement[bool]:
    """The benchmark's name, organization or description holds *word*, read from
    their stored lowercase, which uses the same rule that lowered *word*."""
    return Dataset.search_text.contains(word, autoescape=True)


def metadata_match(filters: PublicationFilters) -> sa.ColumnElement[bool]:
    """A benchmark whose name, organization or description holds every word."""
    return sa.and_(sa.true(), *[_metadata_holds(word) for word in filters.words])


def document_match(filters: PublicationFilters) -> sa.ColumnElement[bool]:
    """A benchmark whose metadata or stored word set holds every word, as the Library's
    Zero search matches it."""
    return sa.and_(
        sa.true(),
        *[
            sa.or_(
                _metadata_holds(word),
                # Review findings (unindexed substring scan) measured, stand: 39-50 ms
                # a word over 48 MB on Postgres 18 (2026-12-09), zero-cache 12-58 ms.
                # A trigram index adds 120 MB and a plain copy in zero-cache's replica;
                # a word limit would be a cap (Code rule 12).
                sa.exists().where(
                    BenchmarkSearchChunk.dataset_id == Publication.dataset_id,
                    BenchmarkSearchChunk.words.contains(word, autoescape=True),
                ),
            )
            for word in filters.words
        ],
    )


def member_task_join() -> sa.ColumnElement[bool]:
    """The join of a membership to the task version it pins."""
    return sa.and_(
        Task.task_id == Membership.task_id,
        Task.digest == Membership.task_digest,
    )


def matching_members(
    principal: Principal | None,
    filters: PublicationFilters,
) -> sa.Select[tuple[UUID, UUID]]:
    """Visible publication members that match *filters*, one row per pair."""
    conditions = [visible_to(principal)]
    if filters.domains:
        conditions.append(taxonomy_match(TaxonomyAxis.DOMAIN, filters.domains))
    if filters.capabilities:
        conditions.append(taxonomy_match(TaxonomyAxis.CAPABILITY, filters.capabilities))
    if filters.searches_tasks:
        assert filters.text_task_ids is not None, "resolve the text first"
        found = sa.bindparam(
            "text_task_ids",
            filters.text_task_ids,
            type_=ARRAY(sa.Uuid),
            unique=True,
        )
        conditions.append(Task.task_id == sa.any_(found))
    return (
        sa.select(Membership.dataset_id, Task.task_id)
        .join(Task, member_task_join())
        .where(*conditions)
    )


def publication_conditions(
    principal: Principal | None,
    filters: PublicationFilters,
    *,
    membership_joined: bool = False,
) -> list[sa.ColumnElement[bool]]:
    conditions: list[sa.ColumnElement[bool]] = [
        Publication.dataset_id.in_(current_publication_ids())
    ]
    if filters.words and not filters.search_tasks:
        conditions.append(document_match(filters))
    if filters.filters_tasks and not membership_joined:
        if filters.searches_tasks:
            assert filters.text_counts is not None, "resolve the text first"
            found: sa.ColumnElement[bool] = Publication.dataset_id.in_(
                list(filters.text_counts)
            )
            if not (filters.domains or filters.capabilities):
                found = sa.or_(metadata_match(filters), found)
            conditions.append(found)
            return conditions
        members = matching_members(principal, filters).where(
            Membership.dataset_id == Publication.dataset_id
        )
        conditions.append(members.correlate(Publication, Dataset).exists())
    return conditions
