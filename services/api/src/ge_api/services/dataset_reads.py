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
from dataclasses import dataclass
from functools import cache
from typing import cast
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    CanonicalDatasetComponent,
    CanonicalDatasetPublication,
    CanonicalDatasetTask,
    Dataset,
    JobSubmission,
    RunListAsk,
    RunListKey,
    RunListRow,
    RunListState,
    Task,
    User,
)
from ge_api.services.agent_receipts import replaced_by_retry
from ge_api.services.dataset_filters import (
    PublicationFilters,
    matching_members,
    publication_conditions,
    with_text_counts,
)
from ge_api.services.run_visibility import (
    HARBOR_RUN_KIND,
    Audience,
    fallback_run_keys,
    graded_counts,
    job_visible_to,
    live_shared_runs,
    pinned_version_of,
    run_family,
    viewer_audience,
)
from ge_api.services.task_access import QueryViewer
from ge_api.services.trial_policy import completed_graded_run
from ge_api.services.visibility import job_evidence_allowed, visible_to
from ge_core.ports.identity import ADMIN_ROLES, Principal, Role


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


_RANK_VIEWER_ID = "catalog_rank_viewer_id"
_RANK_FALLBACK_KEYS = "catalog_rank_fallback_keys"


@dataclass(frozen=True, slots=True)
class _BoundRankViewer:
    """Access shape and SQL identity placeholder for the catalog ranking."""

    user_id: sa.ColumnElement[str]
    role: Role

    @property
    def is_admin(self) -> bool:
        """Whether ranking uses the operator access predicates."""
        return self.role in ADMIN_ROLES


def _publication_rank_statement(
    run_counts: sa.CTE, conditions: list[sa.ColumnElement[bool]]
) -> sa.Select:
    """Order matching publication IDs and counts before page slicing."""
    scored_run_count = sa.func.coalesce(run_counts.c.run_count, 0).label(
        "scored_run_count"
    )
    return (
        sa.select(CanonicalDatasetPublication.dataset_id, scored_run_count)
        .join(Dataset, Dataset.dataset_id == CanonicalDatasetPublication.dataset_id)
        .outerjoin(
            run_counts,
            run_counts.c.dataset_id == CanonicalDatasetPublication.dataset_id,
        )
        .where(*conditions)
        .order_by(
            sa.desc("scored_run_count"),
            CanonicalDatasetPublication.source_published_at.desc().nulls_last(),
            CanonicalDatasetPublication.name.asc(),
        )
    )


@cache
def _unfiltered_publication_rank(audience: Audience) -> sa.Select:
    """Build one unbound unfiltered ranking statement per access shape."""
    viewer = (
        None
        if audience == "public"
        else _BoundRankViewer(
            sa.bindparam(_RANK_VIEWER_ID, type_=User.user_id.type, required=True),
            Role.ADMIN if audience == "evidence" else Role.CONTRIBUTOR,
        )
    )
    return _publication_rank_statement(
        _publication_run_counts(viewer),
        publication_conditions(None, PublicationFilters()),
    )


async def list_publications(
    session: AsyncSession,
    principal: Principal | None,
    *,
    limit: int,
    offset: int,
    filters: PublicationFilters | None = None,
) -> PublicationListing:
    """Current named publications ordered by scored runs, upstream date, and name."""
    from ge_api.services.run_list_rows import SHAPE

    filters = await with_text_counts(filters or PublicationFilters())
    rank_params: dict[str, str | list[str]] = {
        _RANK_FALLBACK_KEYS: fallback_run_keys(principal)
    }
    if principal is not None:
        rank_params[_RANK_VIEWER_ID] = principal.user_id
    if filters.q or filters.filters_tasks:
        conditions = publication_conditions(principal, filters)
        if filters.q:
            publications = (
                sa.select(CanonicalDatasetPublication.dataset_id)
                .join(
                    Dataset,
                    Dataset.dataset_id == CanonicalDatasetPublication.dataset_id,
                )
                .where(*conditions)
                .cte("catalog_matched_publications")
                .prefix_with("MATERIALIZED")
            )
            projected = await session.scalar(sa.select(RunListState.shape)) == SHAPE
            run_counts = (
                _matched_publication_run_counts(principal, publications)
                if projected
                else _member_probe_run_counts(principal, publications)
            )
            conditions = [
                CanonicalDatasetPublication.dataset_id.in_(
                    sa.select(publications.c.dataset_id)
                )
            ]
        else:
            run_counts = _live_publication_run_counts(principal, sa.true())
        rank_statement = _publication_rank_statement(run_counts, conditions)
        keys = (await session.execute(rank_statement, rank_params)).all()
    else:
        rank_statement = _unfiltered_publication_rank(viewer_audience(principal))
        keys = (await session.execute(rank_statement, rank_params)).all()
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
            _publication_join()
            .add_columns(_scored_run_count(principal))
            .where(CanonicalDatasetPublication.dataset_id == dataset_id)
        )
    ).first()
    if row is None:
        return None
    publication, dataset, scored_run_count = row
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


def _scored_run_conditions(
    principal: QueryViewer | None,
) -> tuple[sa.ColumnElement[bool], ...]:
    """Keep publication list and detail counts on the same eligibility policy."""
    return (
        JobSubmission.kind == HARBOR_RUN_KIND,
        completed_graded_run(),
        ~replaced_by_retry(),
        JobSubmission.purged_at.is_(None),
        job_visible_to(principal),
    )


def _ranking_row_current() -> sa.ColumnElement[bool]:
    """Whether the job has a row of this build's shape with no waiting rewrite."""
    # Read the shape after initialization because the projection worker imports
    # this module for its dataset summaries.
    from ge_api.services.run_list_rows import SHAPE

    return sa.and_(
        RunListRow.job_id.is_not(None),
        RunListRow.shape == SHAPE,
        JobSubmission.job_id.not_in(sa.select(RunListAsk.job_id)),
    )


def _ranking_viewer_keys(principal: QueryViewer | None) -> sa.ColumnElement[list[str]]:
    """The viewer's keys from the ranking statement's snapshot, as `viewer_run_keys`."""
    # SQLAlchemy types ARRAY by element, while this bind takes the whole list.
    fallback = sa.bindparam(
        _RANK_FALLBACK_KEYS,
        type_=cast(sa.types.TypeEngine[list[str]], sa.ARRAY(sa.Text)),
        required=True,
    )
    if principal is None:
        return fallback
    stored = sa.select(User.permissions).where(User.user_id == principal.user_id)
    return sa.func.coalesce(stored.scalar_subquery(), fallback)


def _ranking_jobs(
    principal: QueryViewer | None, keys: sa.ColumnElement[list[str]]
) -> sa.CTE:
    """Current stored eligibility, with live checks only for jobs awaiting a row."""
    from ge_api.services.run_list_rows import SHAPE

    built = (sa.select(RunListState.shape).scalar_subquery() == SHAPE).is_(True)
    current = _ranking_row_current()
    readable: sa.ColumnElement[bool] = sa.exists().where(
        RunListKey.job_id == RunListRow.job_id,
        RunListKey.key == sa.any_(keys),
    )
    if principal is not None:
        readable = (
            sa.true()
            if principal.is_admin
            else sa.or_(readable, live_shared_runs(principal, stored=True))
        )
    fresh = (
        sa.select(JobSubmission.job_id, JobSubmission.task_id)
        .join(RunListRow, RunListRow.job_id == JobSubmission.job_id)
        .where(
            built,
            current,
            JobSubmission.kind == HARBOR_RUN_KIND,
            JobSubmission.purged_at.is_(None),
            RunListRow.graded.is_(True),
            readable,
            job_evidence_allowed(principal),
        )
    )
    pending = (
        sa.select(JobSubmission.job_id)
        .outerjoin(RunListRow, RunListRow.job_id == JobSubmission.job_id)
        .where(
            built,
            current.is_not(True),
            JobSubmission.kind == HARBOR_RUN_KIND,
            JobSubmission.purged_at.is_(None),
        )
        .cte("catalog_pending_jobs")
        .prefix_with("MATERIALIZED")
    )
    # OFFSET keeps Postgres's live grade lookups scoped to the pending job's index.
    live = (
        sa.select(JobSubmission.job_id, JobSubmission.task_id)
        .where(
            JobSubmission.job_id == pending.c.job_id,
            *_scored_run_conditions(principal),
        )
        .correlate(pending)
        .offset(0)
        .lateral("catalog_pending_eligible")
    )
    return (
        sa.union_all(
            fresh,
            sa.select(live.c.job_id, live.c.task_id)
            .select_from(pending)
            .join(live, sa.true()),
        )
        .cte("catalog_ranked_jobs")
        .prefix_with("MATERIALIZED")
    )


def _publication_run_counts(principal: QueryViewer | None) -> sa.CTE:
    """Sum eligible jobs by ran task before the indexed family and membership joins."""
    from ge_api.services.run_list_rows import SHAPE

    jobs = _ranking_jobs(principal, _ranking_viewer_keys(principal))
    totals = (
        sa.select(jobs.c.task_id, sa.func.count().label("run_count"))
        .group_by(jobs.c.task_id)
        .cte("catalog_task_run_counts")
        .prefix_with("MATERIALIZED")
    )
    ran = run_family("ran")
    families = (
        sa.select(ran.c.org, ran.c.name, ran.c.version, totals.c.run_count)
        .join(totals, totals.c.task_id == ran.c.task_id)
        .cte("catalog_ranked_families")
        .prefix_with("MATERIALIZED")
    )
    pinned = sa.orm.aliased(Task)
    pins = (
        sa.select(pinned.task_id)
        .where(pinned_version_of(families.c, pinned))
        .correlate(families)
        .offset(0)
        .lateral("catalog_ranked_pins")
    )
    members = (
        sa.select(CanonicalDatasetTask.dataset_id)
        .where(CanonicalDatasetTask.task_id == pins.c.task_id)
        .distinct()
        .correlate(pins)
        .lateral("catalog_ranked_members")
    )
    stored = (
        sa.select(
            members.c.dataset_id,
            sa.cast(sa.func.sum(families.c.run_count), sa.BigInteger).label(
                "run_count"
            ),
        )
        .select_from(families)
        .join(pins, sa.true())
        .join(members, sa.true())
        .group_by(members.c.dataset_id)
    )
    built = (sa.select(RunListState.shape).scalar_subquery() == SHAPE).is_(True)
    live = _live_publication_run_counts(principal, built.is_not(True))
    return sa.union_all(stored, sa.select(live)).cte("catalog_run_counts")


def _live_publication_run_counts(
    principal: QueryViewer | None, enabled: sa.ColumnElement[bool]
) -> sa.CTE:
    """Live catalog ranking for task facets or before the current build finishes."""
    jobs = (
        sa.select(JobSubmission.job_id, JobSubmission.task_id)
        .where(enabled, *_scored_run_conditions(principal))
        .cte("catalog_live_graded_jobs")
        .prefix_with("MATERIALIZED")
    )
    members = (
        sa.select(CanonicalDatasetTask.dataset_id, CanonicalDatasetTask.task_id)
        .distinct()
        .subquery()
    )
    ran = run_family("ran")
    pinned = sa.orm.aliased(Task)
    return (
        sa.select(members.c.dataset_id, sa.func.count().label("run_count"))
        .select_from(jobs)
        # A run of any version of a member task, up to the version the dataset pins.
        .join(ran, ran.c.task_id == jobs.c.task_id)
        .join(pinned, pinned_version_of(ran.c, pinned))
        .join(members, members.c.task_id == pinned.task_id)
        .group_by(members.c.dataset_id)
        .cte("catalog_live_run_counts")
    )


def _member_probe_run_counts(
    principal: Principal | None, publications: sa.CTE
) -> sa.CTE:
    """Count a keyword search's eligible runs by probing their member tasks."""
    # Materializing task families for all current publications slowed the unfiltered
    # list in paired Cloud SQL runs (STA-68), so that path uses the global join.
    members = (
        sa.select(CanonicalDatasetTask.dataset_id, CanonicalDatasetTask.task_id)
        .join(
            publications,
            publications.c.dataset_id == CanonicalDatasetTask.dataset_id,
        )
        .distinct()
        .subquery()
    )
    ran = run_family("ran")
    pinned = sa.orm.aliased(Task)
    matched_members = (
        sa.select(members.c.dataset_id, ran.c.task_id)
        .select_from(members)
        .join(pinned, pinned.task_id == members.c.task_id)
        .join(ran, pinned_version_of(ran.c, pinned))
        .cte("catalog_matched_members")
        .prefix_with("MATERIALIZED")
    )
    jobs = (
        sa.select(JobSubmission.job_id, JobSubmission.task_id)
        .where(
            JobSubmission.task_id.in_(sa.select(matched_members.c.task_id)),
            *_scored_run_conditions(principal),
        )
        .cte("catalog_graded_jobs")
        .prefix_with("MATERIALIZED")
    )
    # Distinct pinned members can map to the same ran task; each contributes a count.
    return (
        sa.select(matched_members.c.dataset_id, sa.func.count().label("run_count"))
        .select_from(jobs)
        .join(matched_members, matched_members.c.task_id == jobs.c.task_id)
        .group_by(matched_members.c.dataset_id)
        .cte("catalog_run_counts")
    )


def _matched_publication_run_counts(
    principal: Principal | None, publications: sa.CTE
) -> sa.CTE:
    """Count a keyword search's runs from their stored `dataset:` keys, or a member.

    A stored key names a publication once, so no member task is probed for it; a run
    awaiting a rewrite, or with no row of this shape, counts through its pinned member.
    """
    from ge_api.services.run_list_rows import SHAPE

    jobs = _ranking_jobs(principal, _ranking_viewer_keys(principal))
    matched = sa.select(publications.c.dataset_id)
    keys = sa.select(
        (
            sa.literal(DATASET_KEY_PREFIX) + sa.cast(publications.c.dataset_id, sa.Text)
        ).label("key"),
        publications.c.dataset_id.label("dataset_id"),
    ).subquery("catalog_matched_keys")
    # `_ranking_row_current` for this join: a row of this shape with no rewrite queued.
    current = sa.and_(
        RunListRow.shape == SHAPE,
        RunListRow.job_id.not_in(sa.select(RunListAsk.job_id)),
    )
    stored = (
        sa.select(keys.c.dataset_id, sa.func.count().label("run_count"))
        .select_from(jobs)
        .join(RunListRow, sa.and_(RunListRow.job_id == jobs.c.job_id, current))
        .join(RunListKey, RunListKey.job_id == jobs.c.job_id)
        .join(keys, keys.c.key == RunListKey.key)
        .group_by(keys.c.dataset_id)
    )
    pending = (
        sa.select(jobs.c.job_id, jobs.c.task_id)
        .where(
            ~sa.exists(
                sa.select(sa.literal(1)).where(
                    RunListRow.job_id == jobs.c.job_id, current
                )
            )
        )
        .cte("catalog_unstored_runs")
        .prefix_with("MATERIALIZED")
    )
    ran = run_family("ran")
    pinned = sa.orm.aliased(Task)
    unstored = (
        sa.select(
            CanonicalDatasetTask.dataset_id,
            sa.func.count(sa.distinct(pending.c.job_id)).label("run_count"),
        )
        .select_from(pending)
        .join(ran, ran.c.task_id == pending.c.task_id)
        .join(pinned, pinned_version_of(ran.c, pinned))
        .join(CanonicalDatasetTask, CanonicalDatasetTask.task_id == pinned.task_id)
        .where(CanonicalDatasetTask.dataset_id.in_(matched))
        .group_by(CanonicalDatasetTask.dataset_id)
    )
    both = sa.union_all(stored, unstored).subquery("catalog_count_rows")
    return (
        sa.select(
            both.c.dataset_id,
            sa.cast(sa.func.sum(both.c.run_count), sa.BigInteger).label("run_count"),
        )
        .group_by(both.c.dataset_id)
        .cte("catalog_run_counts")
    )


def _scored_run_count(principal: Principal | None) -> sa.ScalarSelect[int]:
    """The same completed-grade eligibility used by benchmark task results."""
    ran = run_family("ran")
    pinned = sa.orm.aliased(Task)
    exact_member = (
        sa.exists()
        .where(
            sa.and_(
                CanonicalDatasetTask.dataset_id
                == CanonicalDatasetPublication.dataset_id,
                ran.c.task_id == JobSubmission.task_id,
                pinned_version_of(ran.c, pinned),
                CanonicalDatasetTask.task_id == pinned.task_id,
            )
        )
        .correlate(CanonicalDatasetPublication, JobSubmission)
    )
    return (
        sa.select(sa.func.count(JobSubmission.job_id))
        .where(
            exact_member,
            *_scored_run_conditions(principal),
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


#: The `run_list_keys` prefix of each publication a stored run counts toward.
DATASET_KEY_PREFIX = "dataset:"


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
