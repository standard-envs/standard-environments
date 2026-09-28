"""Shared publication and membership predicates for benchmark discovery."""

from dataclasses import dataclass
from uuid import UUID

import sqlalchemy as sa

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
    ranked = sa.select(
        Publication.dataset_id,
        sa.func.row_number()
        .over(
            partition_by=Publication.name,
            order_by=(Publication.created_at.desc(), Publication.dataset_id.desc()),
        )
        .label("position"),
    ).subquery()
    return sa.select(ranked.c.dataset_id).where(ranked.c.position == 1)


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
    conditions = [visible_to(principal)]
    if filters.domains:
        domain_keys = controlled_filter_keys(TaxonomyAxis.DOMAIN, filters.domains)
        conditions.append(
            sa.or_(
                _assignment_match(
                    TaxonomyAxis.DOMAIN.value,
                    domain_keys,
                ),
                sa.and_(
                    ~_has_assignment(TaxonomyAxis.DOMAIN.value),
                    Task.domain.in_(_legacy_values(TaxonomyAxis.DOMAIN, domain_keys)),
                ),
            )
        )
    if filters.capabilities:
        capability_keys = controlled_filter_keys(
            TaxonomyAxis.CAPABILITY, filters.capabilities
        )
        conditions.append(
            sa.or_(
                _assignment_match(
                    TaxonomyAxis.CAPABILITY.value,
                    capability_keys,
                ),
                sa.and_(
                    ~_has_assignment(TaxonomyAxis.CAPABILITY.value),
                    Task.category.in_(
                        _legacy_values(TaxonomyAxis.CAPABILITY, capability_keys)
                    ),
                ),
            )
        )
    if filters.q and filters.search_tasks:
        taxonomy_match = (
            sa.select(TaskTaxonomyAssignment.task_id)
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
                TaskTaxonomyAssignment.task_id == Task.task_id,
                TaskTaxonomyAssignment.taxonomy_version == TAXONOMY_REGISTRY.version,
                TaskTaxonomyRegistryTerm.label.icontains(filters.q, autoescape=True),
            )
            .correlate(Task)
            .exists()
        )
        task_match = sa.or_(
            *(
                column.icontains(filters.q, autoescape=True)
                for column in (
                    Task.name,
                    Task.title,
                    Task.summary,
                    Task.domain,
                    Task.category,
                    sa.func.array_to_string(Task.tags, " "),
                )
            ),
            taxonomy_match,
        )
        conditions.append(sa.or_(metadata_match(filters), task_match))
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
