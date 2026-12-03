"""Reading canonical dataset publications (ticket 116 M2, read side).

M2 landed the schema and the publisher and gave them no HTTP surface, so the
only way a client could name the curated corpus was
`?provenance=benchmark_reference` -- a filter that is correct while exactly one
publication exists and silently merges two the moment a second lands. These
queries are what makes a dataset addressable by its own id.

**Three visibility rules, not one, because there are three questions.**

* A *publication* is provenance for the curated corpus: which upstream
  revision, which converter, which licence. It is readable by any authenticated
  principal, matching `visible_to`'s `benchmark` disjunct (R25) -- the corpus is
  public because it was curated, and hiding the licence it was published under
  from the people entitled to run it would be strange.
* *Membership* joins to `tasks`, so it carries `visible_to(principal)` like
  every other task read path. A publication's `task_count` and the `total` this
  returns are therefore allowed to disagree, and that is the honest answer: the
  count is what was published, the total is what you may see.
* *Private component bindings* are not exposed at all. They name components
  that were deliberately never published to the catalog, and this endpoint has
  no principal-scoped filter that would make showing them safe.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from dataclasses import dataclass
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute

from ge_api.db.tables import (
    CanonicalDatasetComponent,
    CanonicalDatasetPublication,
    CanonicalDatasetTask,
    Dataset,
    Task,
)
from ge_api.services.dataset_filters import (
    PublicationFilters,
    matching_members,
    publication_conditions,
    with_text_counts,
)
from ge_api.services.run_visibility import (
    graded_counts,
    pinned_version_of,
    run_family,
)
from ge_api.services.visibility import visible_to
from ge_core.ports.identity import Principal


@dataclass(frozen=True, slots=True)
class PublicationRow:
    """One publication and the legacy `datasets` row it projects.

    Carried as a pair rather than merged, because `org` is the only thing the
    legacy row contributes and merging would hide which table each field came
    from at every call site.
    """

    publication: CanonicalDatasetPublication
    dataset: Dataset
    scored_run_count: int
    matching_task_count: int | None = None


@dataclass(frozen=True, slots=True)
class PublicationDetail:
    publication: CanonicalDatasetPublication
    dataset: Dataset
    components: tuple[CanonicalDatasetComponent, ...]
    scored_run_count: int


@dataclass(frozen=True, slots=True)
class PublicationListing:
    rows: tuple[PublicationRow, ...]
    total: int
    order_digest: str


@dataclass(frozen=True, slots=True)
class MembershipRow:
    """Membership with its job count and visible graded trial count."""

    membership: CanonicalDatasetTask
    task: Task
    run_count: int
    graded_trial_count: int


def _publication_join() -> sa.Select[tuple[CanonicalDatasetPublication, Dataset]]:
    """Publication joined to its legacy row.

    An inner join, and it cannot drop a row: the publication's FK is on
    `(dataset_id, name, version)` with `ondelete="RESTRICT"`, so a publication
    without its `datasets` row is not a state the schema permits.
    """
    return sa.select(CanonicalDatasetPublication, Dataset).join(
        Dataset, Dataset.dataset_id == CanonicalDatasetPublication.dataset_id
    )


def _stored_count_column(
    principal: Principal | None,
) -> InstrumentedAttribute[int]:
    """Signed-in viewers share the signed-in count; visitors read the public count."""
    return (
        CanonicalDatasetPublication.public_scored_run_count
        if principal is None
        else CanonicalDatasetPublication.signed_in_scored_run_count
    )


def _stored_count_value(
    publication: CanonicalDatasetPublication,
    principal: Principal | None,
) -> int:
    """Read the publication's stored count through `_stored_count_column`."""
    return int(getattr(publication, _stored_count_column(principal).key))


async def list_publications(
    session: AsyncSession,
    principal: Principal | None,
    *,
    limit: int,
    offset: int,
    filters: PublicationFilters | None = None,
) -> PublicationListing:
    """Current named publications ordered by stored shared count, date, and name."""
    filters = await with_text_counts(filters or PublicationFilters())
    conditions = publication_conditions(principal, filters)
    count_column = _stored_count_column(principal)
    rank_statement = (
        sa.select(CanonicalDatasetPublication.dataset_id, count_column)
        .join(Dataset, Dataset.dataset_id == CanonicalDatasetPublication.dataset_id)
        .where(*conditions)
        .order_by(
            count_column.desc(),
            CanonicalDatasetPublication.source_published_at.desc().nulls_last(),
            CanonicalDatasetPublication.name.asc(),
        )
    )
    keys = (await session.execute(rank_statement)).all()
    order_digest = hashlib.sha256(
        json.dumps(
            [str(dataset_id) for dataset_id, _ in keys], separators=(",", ":")
        ).encode()
    ).hexdigest()
    page_keys = keys[offset : offset + limit]
    page_ids = [dataset_id for dataset_id, _ in page_keys]
    rows_by_id: dict[UUID, tuple[CanonicalDatasetPublication, Dataset]] = {}
    if page_ids:
        page_rows = await session.execute(
            _publication_join()
            .where(CanonicalDatasetPublication.dataset_id.in_(page_ids))
            .limit(len(page_ids))
        )
        rows_by_id = {
            publication.dataset_id: (publication, dataset)
            for publication, dataset in page_rows.all()
        }
    matching_counts: dict[UUID, int] = dict(filters.text_counts or {})
    if page_ids and filters.filters_tasks and filters.text_counts is None:
        members = (
            matching_members(principal, filters)
            .join(
                CanonicalDatasetPublication,
                CanonicalDatasetPublication.dataset_id
                == CanonicalDatasetTask.dataset_id,
            )
            .join(Dataset, Dataset.dataset_id == CanonicalDatasetPublication.dataset_id)
            .where(CanonicalDatasetTask.dataset_id.in_(page_ids))
            .subquery()
        )
        counts = await session.execute(
            sa.select(members.c.dataset_id, sa.func.count()).group_by(
                members.c.dataset_id
            )
        )
        matching_counts = dict(counts.tuples().all())
    rows = tuple(
        PublicationRow(
            publication=rows_by_id[dataset_id][0],
            dataset=rows_by_id[dataset_id][1],
            scored_run_count=scored_count,
            matching_task_count=matching_counts.get(dataset_id, 0)
            if filters.filters_tasks
            else None,
        )
        for dataset_id, scored_count in page_keys
    )
    return PublicationListing(
        rows=rows,
        total=len(keys),
        order_digest=order_digest,
    )


async def get_publication(
    session: AsyncSession, principal: Principal | None, dataset_id: UUID
) -> PublicationDetail | None:
    """One publication with its approved component bindings, or None."""
    row = (
        await session.execute(
            _publication_join().where(
                CanonicalDatasetPublication.dataset_id == dataset_id
            )
        )
    ).first()
    if row is None:
        return None
    publication, dataset = row
    scored_run_count = _stored_count_value(publication, principal)
    components = await session.scalars(
        sa.select(CanonicalDatasetComponent)
        .where(CanonicalDatasetComponent.dataset_id == dataset_id)
        .order_by(CanonicalDatasetComponent.app_identity.asc())
    )
    return PublicationDetail(
        publication=publication,
        dataset=dataset,
        components=tuple(components),
        scored_run_count=scored_run_count,
    )


async def publication_exists(session: AsyncSession, dataset_id: UUID) -> bool:
    """Whether a publication is there at all.

    Asked separately by the membership route so that an unknown dataset id 404s
    rather than returning an empty page. "No such dataset" and "a dataset whose
    tasks you cannot see" are different answers and a client acts on them
    differently.
    """
    found = await session.scalar(
        sa.select(CanonicalDatasetPublication.dataset_id).where(
            CanonicalDatasetPublication.dataset_id == dataset_id
        )
    )
    return found is not None


async def membership_counts(
    session: AsyncSession,
    principal: Principal | None,
    dataset_id: UUID,
    task_ids: Sequence[UUID],
) -> dict[UUID, tuple[int, int, Task]]:
    """The viewer-scoped run and graded-trial counts for named members: one member
    statement plus the shared count helper."""
    if not task_ids:
        return {}
    join = sa.join(
        CanonicalDatasetTask,
        Task,
        sa.and_(
            Task.task_id == CanonicalDatasetTask.task_id,
            Task.digest == CanonicalDatasetTask.task_digest,
        ),
    )
    rows = (
        await session.execute(
            sa.select(CanonicalDatasetTask.task_id, Task)
            .select_from(join)
            .where(
                CanonicalDatasetTask.dataset_id == dataset_id,
                CanonicalDatasetTask.task_id.in_(task_ids),
                visible_to(principal),
            )
        )
    ).all()
    counts = await graded_counts(session, principal, (task for _, task in rows))
    return {
        task_id: (*counts.get((task.org, task.name), (0, 0)), task)
        for task_id, task in rows
    }


async def list_publication_tasks(
    session: AsyncSession,
    principal: Principal | None,
    dataset_id: UUID,
    *,
    limit: int,
    offset: int,
) -> tuple[tuple[MembershipRow, ...], int]:
    """One page of membership, in corpus order.

    Ordered by `ordinal`, which is the whole point of the endpoint: it is the
    order the converter emitted and it exists nowhere on the task row. It is
    also already a total order -- `(dataset_id, ordinal)` is the primary key --
    so no tiebreaker is needed here.

    `visible_to` is applied to both the page and the count, for the reason
    `services.visibility` states: a predicate on the rows but not the total
    produces a "1-50 of 480" over 12 visible rows.
    """
    where = sa.and_(
        CanonicalDatasetTask.dataset_id == dataset_id, visible_to(principal)
    )
    join = sa.join(
        CanonicalDatasetTask,
        Task,
        # The exact `(task_id, task_digest)` pair the membership pins, not the
        # id alone. A publication claims "this task, at these exact bytes", and
        # joining on the id would quietly follow a row that drifted out from
        # under it.
        sa.and_(
            Task.task_id == CanonicalDatasetTask.task_id,
            Task.digest == CanonicalDatasetTask.task_digest,
        ),
    )
    total = await session.scalar(
        sa.select(sa.func.count()).select_from(join).where(where)
    )
    rows = (
        await session.execute(
            sa.select(CanonicalDatasetTask, Task)
            .select_from(join)
            .where(where)
            .order_by(CanonicalDatasetTask.ordinal.asc())
            .limit(limit)
            .offset(offset)
        )
    ).all()
    counts = await graded_counts(session, principal, (row[1] for row in rows))
    return (
        tuple(
            MembershipRow(
                membership,
                task,
                *counts.get((task.org, task.name), (0, 0)),
            )
            for membership, task in rows
        ),
        total or 0,
    )


def run_datasets(
    task_id: sa.SQLColumnExpression[UUID | None],
) -> sa.Select[tuple[UUID]]:
    """The publications a run of *task_id* counts toward: any version of a member task,
    or its returned forks, up to the version the publication pins."""
    ran = run_family("ran")
    pinned = sa.orm.aliased(Task)
    return sa.select(CanonicalDatasetTask.dataset_id).where(
        CanonicalDatasetTask.task_id == pinned.task_id,
        ran.c.task_id == task_id,
        pinned_version_of(ran.c, pinned),
    )


def dataset_run_filter(dataset_id: UUID) -> sa.ColumnElement[bool]:
    """`dataset_id=` for runs, as a predicate over the run's `tasks` row: *dataset_id*
    is one of `run_datasets`."""
    return (
        run_datasets(Task.task_id)
        .where(CanonicalDatasetTask.dataset_id == dataset_id)
        .correlate(Task)
        .exists()
    )


def dataset_membership_filter(dataset_id: UUID) -> sa.ColumnElement[bool]:
    """`tasks.dataset_id=` as a predicate over `tasks`.

    An `EXISTS` rather than a join, for the reason `visible_to`'s share clause
    gives: a join multiplies rows when a task belongs to two publications --
    which the schema permits, since membership is unique per
    `(dataset_id, ordinal)` and says nothing about a task appearing twice --
    and a multiplied row set quietly breaks `count()`.

    Matched on the exact `(task_id, digest)` pair, so filtering by dataset
    cannot return a task version the publication did not pin.
    """
    return sa.exists().where(
        sa.and_(
            CanonicalDatasetTask.dataset_id == dataset_id,
            CanonicalDatasetTask.task_id == Task.task_id,
            CanonicalDatasetTask.task_digest == Task.digest,
        )
    )
