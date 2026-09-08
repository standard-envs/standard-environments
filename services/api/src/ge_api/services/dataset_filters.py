"""Shared publication and membership predicates for benchmark discovery."""

from dataclasses import dataclass
from uuid import UUID

import sqlalchemy as sa

from ge_api.db.tables import CanonicalDatasetPublication as Publication
from ge_api.db.tables import CanonicalDatasetTask as Membership
from ge_api.db.tables import Dataset, Task
from ge_api.services.visibility import visible_to
from ge_core.ports.identity import Principal


@dataclass(frozen=True)
class PublicationFilters:
    q: str = ""
    domain: str = ""
    category: str = ""
    search_tasks: bool = False

    @property
    def filters_tasks(self) -> bool:
        return bool(self.domain or self.category or (self.q and self.search_tasks))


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
    principal: Principal,
    filters: PublicationFilters,
) -> sa.Select[tuple[UUID, UUID, str | None, str | None]]:
    conditions = [visible_to(principal)]
    if filters.domain:
        conditions.append(Task.domain == filters.domain)
    if filters.category:
        conditions.append(Task.category == filters.category)
    if filters.q and filters.search_tasks:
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
            )
        )
        conditions.append(sa.or_(metadata_match(filters), task_match))
    return (
        sa.select(Membership.dataset_id, Task.task_id, Task.domain, Task.category)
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
    principal: Principal,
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
            and not (filters.domain or filters.category)
        ):
            member_match = sa.or_(metadata_match(filters), member_match)
        conditions.append(member_match)
    return conditions
