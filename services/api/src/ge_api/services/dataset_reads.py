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

from dataclasses import dataclass
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    CanonicalDatasetComponent,
    CanonicalDatasetPublication,
    CanonicalDatasetTask,
    Dataset,
    JobSubmission,
    Task,
    Trial,
    TrialReward,
)
from ge_api.services.run_visibility import HARBOR_RUN_KIND, job_visible_to
from ge_api.services.visibility import visible_to
from ge_core.ports.identity import Principal
from ge_core.ports.runner import RunStatus


@dataclass(frozen=True, slots=True)
class PublicationRow:
    """One publication and the legacy `datasets` row it projects.

    Carried as a pair rather than merged, because `org` is the only thing the
    legacy row contributes and merging would hide which table each field came
    from at every call site.
    """

    publication: CanonicalDatasetPublication
    dataset: Dataset
    completed_run_count: int


@dataclass(frozen=True, slots=True)
class PublicationDetail:
    publication: CanonicalDatasetPublication
    dataset: Dataset
    components: tuple[CanonicalDatasetComponent, ...]
    completed_run_count: int


@dataclass(frozen=True, slots=True)
class MembershipRow:
    membership: CanonicalDatasetTask
    task: Task
    run_count: int


def _publication_join() -> sa.Select[tuple[CanonicalDatasetPublication, Dataset]]:
    """Publication joined to its legacy row.

    An inner join, and it cannot drop a row: the publication's FK is on
    `(dataset_id, name, version)` with `ondelete="RESTRICT"`, so a publication
    without its `datasets` row is not a state the schema permits.
    """
    return sa.select(CanonicalDatasetPublication, Dataset).join(
        Dataset, Dataset.dataset_id == CanonicalDatasetPublication.dataset_id
    )


async def list_publications(
    session: AsyncSession, principal: Principal, *, limit: int, offset: int
) -> tuple[tuple[PublicationRow, ...], int]:
    """Every canonical publication in the benchmark library's natural order.

    `dataset_id` breaks ties on `created_at`. Two imports in the same
    transaction share a timestamp, and ordering by a non-total order makes
    pagination drop and repeat rows -- the same reason `list_tasks` orders by
    `(created_at, task_id)`.
    """
    ranked = sa.select(
        CanonicalDatasetPublication.dataset_id,
        sa.func.row_number()
        .over(
            partition_by=CanonicalDatasetPublication.name,
            order_by=(
                CanonicalDatasetPublication.created_at.desc(),
                CanonicalDatasetPublication.dataset_id.desc(),
            ),
        )
        .label("position"),
    ).subquery()
    current = sa.join(
        CanonicalDatasetPublication,
        ranked,
        sa.and_(
            ranked.c.dataset_id == CanonicalDatasetPublication.dataset_id,
            ranked.c.position == 1,
        ),
    )
    total = await session.scalar(sa.select(sa.func.count()).select_from(current))
    completed_run_count = _completed_run_count(principal)
    rows = await session.execute(
        _publication_join()
        .add_columns(completed_run_count)
        .join(ranked, ranked.c.dataset_id == CanonicalDatasetPublication.dataset_id)
        .where(ranked.c.position == 1)
        .order_by(
            completed_run_count.desc(),
            CanonicalDatasetPublication.source_published_at.desc().nulls_last(),
            CanonicalDatasetPublication.name.asc(),
            CanonicalDatasetPublication.dataset_id.asc(),
        )
        .limit(limit)
        .offset(offset)
    )
    return (
        tuple(
            PublicationRow(
                publication=publication,
                dataset=dataset,
                completed_run_count=completed_count,
            )
            for publication, dataset, completed_count in rows.all()
        ),
        total or 0,
    )


async def get_publication(
    session: AsyncSession, principal: Principal, dataset_id: UUID
) -> PublicationDetail | None:
    """One publication with its approved component bindings, or None."""
    row = (
        await session.execute(
            _publication_join()
            .add_columns(_completed_run_count(principal))
            .where(CanonicalDatasetPublication.dataset_id == dataset_id)
        )
    ).first()
    if row is None:
        return None
    publication, dataset, completed_run_count = row
    components = await session.scalars(
        sa.select(CanonicalDatasetComponent)
        .where(CanonicalDatasetComponent.dataset_id == dataset_id)
        .order_by(CanonicalDatasetComponent.app_identity.asc())
    )
    return PublicationDetail(
        publication=publication,
        dataset=dataset,
        components=tuple(components),
        completed_run_count=completed_run_count,
    )


def _completed_run_count(principal: Principal) -> sa.ScalarSelect[int]:
    """Caller-visible successful scored runs in the current publication."""
    exact_member = (
        sa.exists()
        .where(
            sa.and_(
                CanonicalDatasetTask.dataset_id
                == CanonicalDatasetPublication.dataset_id,
                CanonicalDatasetTask.task_id == JobSubmission.task_id,
            )
        )
        .correlate(CanonicalDatasetPublication, JobSubmission)
    )
    scored_result = (
        sa.exists()
        .where(
            Trial.job_id == JobSubmission.job_id,
            TrialReward.trial_id == Trial.trial_id,
            TrialReward.status == "scored",
            TrialReward.value.is_not(None),
        )
        .correlate(JobSubmission)
    )
    return (
        sa.select(sa.func.count(JobSubmission.job_id))
        .where(
            JobSubmission.kind == HARBOR_RUN_KIND,
            JobSubmission.status == RunStatus.SUCCEEDED,
            exact_member,
            scored_result,
            job_visible_to(principal),
        )
        .correlate(CanonicalDatasetPublication)
        .scalar_subquery()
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


async def list_publication_tasks(
    session: AsyncSession,
    principal: Principal,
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
    run_count = (
        sa.select(sa.func.count(JobSubmission.job_id))
        .where(
            JobSubmission.kind == HARBOR_RUN_KIND,
            JobSubmission.task_id == Task.task_id,
            job_visible_to(principal),
        )
        .correlate(Task)
        .scalar_subquery()
    )
    rows = await session.execute(
        sa.select(CanonicalDatasetTask, Task, run_count)
        .select_from(join)
        .where(where)
        .order_by(CanonicalDatasetTask.ordinal.asc())
        .limit(limit)
        .offset(offset)
    )
    return (
        tuple(
            MembershipRow(
                membership=membership,
                task=task,
                run_count=task_run_count,
            )
            for membership, task, task_run_count in rows.all()
        ),
        total or 0,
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
