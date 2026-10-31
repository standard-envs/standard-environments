"""Shared publication and membership predicates for benchmark discovery."""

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
    TaskTaxonomyAssignment,
    TaskTaxonomyRegistryTerm,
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

    @property
    def filters_tasks(self) -> bool:
        return bool(self.domains or self.capabilities or (self.q and self.search_tasks))


def _assignment_match(axis: str, keys: tuple[str, ...]) -> sa.ColumnElement[bool]:
    return (
        sa.select(TaskTaxonomyAssignment.task_id)
        .where(
            TaskTaxonomyAssignment.task_id == Task.task_id,
            TaskTaxonomyAssignment.taxonomy_version == TAXONOMY_REGISTRY.version,
            TaskTaxonomyAssignment.axis == axis,
            TaskTaxonomyAssignment.term_key.in_(keys),
        )
        .correlate(Task)
        .exists()
    )


def _has_assignment(axis: str) -> sa.ColumnElement[bool]:
    return (
        sa.select(TaskTaxonomyAssignment.task_id)
        .where(
            TaskTaxonomyAssignment.task_id == Task.task_id,
            TaskTaxonomyAssignment.taxonomy_version == TAXONOMY_REGISTRY.version,
            TaskTaxonomyAssignment.axis == axis,
        )
        .correlate(Task)
        .exists()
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
    match on its legacy column."""
    keys = controlled_filter_keys(axis, values)
    assigned = _assignment_match(axis.value, keys)
    legacy = LEGACY_COLUMNS.get(axis)
    if legacy is None:
        return assigned
    return sa.or_(
        assigned,
        sa.and_(~_has_assignment(axis.value), legacy.in_(_legacy_values(axis, keys))),
    )


def task_text_match(q: str) -> sa.ColumnElement[bool]:
    """A task whose name, title, summary, labels or tags hold *q*."""
    label_match = (
        sa.select(TaskTaxonomyAssignment.task_id)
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
            TaskTaxonomyAssignment.task_id == Task.task_id,
            TaskTaxonomyAssignment.taxonomy_version == TAXONOMY_REGISTRY.version,
            TaskTaxonomyRegistryTerm.label.icontains(q, autoescape=True),
        )
        .correlate(Task)
        .exists()
    )
    return sa.or_(
        *(
            column.icontains(q, autoescape=True)
            for column in (
                Task.name,
                Task.title,
                Task.summary,
                Task.domain,
                Task.category,
                sa.func.array_to_string(Task.tags, " "),
            )
        ),
        label_match,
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
        conditions.append(sa.or_(metadata_match(filters), task_text_match(filters.q)))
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
