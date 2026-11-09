"""Shared publication and membership predicates for benchmark discovery."""

import re
from collections.abc import Mapping
from dataclasses import dataclass
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.orm import InstrumentedAttribute

from ge_api.db.tables import CanonicalDatasetPublication as Publication
from ge_api.db.tables import CanonicalDatasetTask as Membership
from ge_api.db.tables import (
    Dataset,
    Task,
    TaskMetadataDocument,
    TaskTaxonomyAssignment,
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

    @property
    def filters_tasks(self) -> bool:
        return bool(self.domains or self.capabilities or (self.q and self.search_tasks))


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


def _labelled_terms(q: str) -> list[tuple[str, str]]:
    """The terms whose label holds *q*, read once for a search and not once per task."""
    needle = q.casefold()
    return [
        (term.axis.value, term.key)
        for term in TAXONOMY_REGISTRY.terms
        if needle in term.label.casefold()
    ]


def _text_columns(q: str) -> list[sa.ColumnElement[bool]]:
    """One condition per text column of a task that may hold *q*."""
    return [
        column.icontains(q, autoescape=True)
        for column in (
            Task.name,
            Task.title,
            Task.summary,
            Task.domain,
            Task.category,
            sa.func.array_to_string(Task.tags, " "),
        )
    ]


def _assigned_one_of(terms: list[tuple[str, str]]) -> sa.ColumnElement[bool]:
    """An assignment, in the current taxonomy, to one of *terms*."""
    pair = sa.tuple_(TaskTaxonomyAssignment.axis, TaskTaxonomyAssignment.term_key)
    return sa.and_(
        TaskTaxonomyAssignment.taxonomy_version == TAXONOMY_REGISTRY.version,
        pair.in_(terms),
    )


def task_text_match(q: str) -> sa.ColumnElement[bool]:
    """A task whose name, title, summary, labels or tags hold *q*, as a per-row check
    that may sit under an OR; an `IN` there risks a scan of the whole set per row."""
    matches = _text_columns(q)
    terms = _labelled_terms(q)
    if terms:
        matches.append(
            sa.select(TaskTaxonomyAssignment.task_id)
            .where(
                TaskTaxonomyAssignment.task_id == Task.task_id, _assigned_one_of(terms)
            )
            .correlate(Task)
            .exists()
        )
    return sa.or_(*matches)


def task_text_set(q: str) -> sa.Select[tuple[UUID]]:
    """The tasks `task_text_match` holds for, as a set a whole-catalog scan can join."""
    query = sa.select(Task.task_id).correlate(None)
    matches = _text_columns(q)
    terms = _labelled_terms(q)
    if terms:
        query = query.outerjoin(
            TaskTaxonomyAssignment,
            sa.and_(
                TaskTaxonomyAssignment.task_id == Task.task_id, _assigned_one_of(terms)
            ),
        )
        matches.append(TaskTaxonomyAssignment.task_id.is_not(None))
    return query.where(sa.or_(*matches))


def metadata_text_set(q: str) -> sa.Select[tuple[UUID]]:
    """Tasks whose generated metadata holds *q* in a field's value. A line's name does
    not count, or a search for `software` would be every document."""
    literal = re.sub(r"(\W)", r"\\\1", q)
    # The bare word is what the trigram index narrows by: the field pattern alone had it
    # return 163,078 of 163,465 production documents to recheck.
    return sa.select(TaskMetadataDocument.task_id).where(
        TaskMetadataDocument.search_text.regexp_match(literal, flags="i"),
        TaskMetadataDocument.search_text.regexp_match(
            f"(?n)^[a-z_]+: .*{literal}", flags="i"
        ),
    )


def metadata_match(filters: PublicationFilters) -> sa.ColumnElement[bool]:
    return sa.or_(
        Publication.name.icontains(filters.q, autoescape=True),
        Dataset.org.icontains(filters.q, autoescape=True),
        Dataset.description.icontains(filters.q, autoescape=True),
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
    if filters.q and filters.search_tasks:
        text = [metadata_match(filters), task_text_match(filters.q)]
        if filters.search_metadata:
            text.append(Task.task_id.in_(metadata_text_set(filters.q)))
        conditions.append(sa.or_(*text))
    return (
        sa.select(Membership.dataset_id, Task.task_id)
        .join(
            Task,
            sa.and_(
                Task.task_id == Membership.task_id,
                Task.digest == Membership.task_digest,
            ),
        )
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
    if filters.q and not filters.search_tasks:
        conditions.append(metadata_match(filters))
    if filters.filters_tasks and not membership_joined:
        members = matching_members(principal, filters).where(
            Membership.dataset_id == Publication.dataset_id
        )
        member_match: sa.ColumnElement[bool] = members.correlate(
            Publication, Dataset
        ).exists()
        if (
            filters.q
            and filters.search_tasks
            and not (filters.domains or filters.capabilities)
        ):
            member_match = sa.or_(metadata_match(filters), member_match)
        conditions.append(member_match)
    return conditions
