"""Runs: every run visible, findable, re-enterable (ticket 139-A).

Round 2's complaint was not that a job endpoint was missing a field. It was
that `/jobs` had no list at all -- only `POST`, a one-task-one-user `/active`,
`/{id}`, and `/cancel` -- so a run became unreachable the moment you left the
page you launched it from, and an errored run became a gap rather than a row.

Two routes, one predicate, one projection:

* `GET /runs` -- the searchable, filterable, sortable table. Own runs, every
  run of a `benchmark` task, and every succeeded run anywhere.
* `GET /runs/active` -- the same rows narrowed to `pending`/`running`, for the
  "what is happening right now" strip that floats in-progress runs to the top.

Neither replaces anything. `GET /jobs/{id}` stays the one-job detail a
re-entering owner reads (it is the route that pays for a live-stream scan), and
`GET /jobs/active` stays the workbench's per-task resolver. This is the list
those two never were.

**The first sort parameters in this API.** The pattern, for whoever adds the
second: the sortable set is a closed `StrEnum` (`services.runs.RunSort`), never
a column name off the wire; direction is a separate `order` parameter rather
than a `-field` convention, because parsing a sign out of a string is how a
sort parameter becomes a parser; and every `ORDER BY` ends in `job_id` so the
order is total and pagination cannot drop or repeat a row.
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Query

from ge_api.deps import ApiConfig, CurrentUser, DbSession
from ge_api.schemas import Page, RunRead
from ge_api.services.runs import (
    RunSort,
    SortOrder,
    list_runs,
    run_read,
)
from ge_core.ports.runner import RunStatus

router = APIRouter(prefix="/runs", tags=["runs"])

#: What `/runs/active` means. `pending` is in it deliberately: a queued run is
#: something the user asked for and is waiting on, and a strip that shows only
#: `running` looks empty for exactly as long as the worker takes to claim.
ACTIVE_STATUSES = (RunStatus.PENDING, RunStatus.RUNNING)


@router.get("", response_model=Page[RunRead], summary="Search runs")
async def list_runs_route(
    principal: CurrentUser,
    session: DbSession,
    settings: ApiConfig,
    status: Annotated[
        list[RunStatus] | None,
        Query(
            description="Repeatable. Any of pending/running/succeeded/failed/cancelled"
        ),
    ] = None,
    task_id: Annotated[UUID | None, Query()] = None,
    dataset: Annotated[
        UUID | None,
        Query(description="Canonical dataset (benchmark) the task belongs to"),
    ] = None,
    agent: Annotated[
        str | None, Query(description="Harness name, as the run was configured")
    ] = None,
    since: Annotated[
        datetime | None, Query(description="Submitted at or after this instant")
    ] = None,
    sort: Annotated[RunSort, Query()] = RunSort.SUBMITTED_AT,
    order: Annotated[SortOrder, Query()] = SortOrder.DESC,
    limit: Annotated[int, Query(ge=1)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> Page[RunRead]:
    """Runs you may see, filtered and sorted server-side.

    **Who is in the page.** Your own runs at any status -- an errored run is a
    row carrying its `last_error`, which is the whole point -- plus every run
    of a `benchmark`-visible task, plus every succeeded run whatever its task's
    visibility. A succeeded run is a result, and results are what a marketplace
    publishes.

    **What a row says.** Everything about the run, including the error text and
    the spend, on a stranger's row as much as on yours: the ruling is that a
    visible run row is fully public. Withheld from non-owners are the two
    fields that describe the machine rather than the run -- `external_ref` and
    the `env` selectors -- and no row at any level carries the
    `harbor_job_config` bundle path.

    **Filtering and sorting are the server's job**, not a client's over a page
    it already has: filtering after pagination filters one page and reports a
    total for another. `status` repeats (`?status=failed&status=cancelled`)
    because "everything that did not work" is one question, not two requests.

    Gate and image jobs share `job_submissions` and are never listed: the kind
    filter is applied here rather than offered, because a runs table showing
    the platform's own bookkeeping is a bug with a query parameter for a cause.
    """
    limit = min(limit, settings.max_page_size)
    rows, total = await list_runs(
        session,
        principal,
        statuses=status,
        task_id=task_id,
        dataset_id=dataset,
        agent=agent,
        since=since,
        sort=sort,
        order=order,
        limit=limit,
        offset=offset,
    )
    return Page(
        items=[run_read(row, principal) for row in rows],
        total=total,
        limit=limit,
        offset=offset,
    )


@router.get("/active", response_model=Page[RunRead], summary="Runs in flight")
async def list_active_runs(
    principal: CurrentUser,
    session: DbSession,
    settings: ApiConfig,
    task_id: Annotated[UUID | None, Query()] = None,
    dataset: Annotated[UUID | None, Query()] = None,
    limit: Annotated[int, Query(ge=1)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> Page[RunRead]:
    """Pending and running runs, newest first.

    The same predicate and the same projection as `GET /runs`, narrowed by
    status. A separate route rather than a documented filter because "what is
    in flight" is the question the runs page asks on every poll, and a client
    that has to remember two status values to ask it will eventually ask it
    differently in two places.

    Ordered by submission time and not sortable: an in-progress strip has one
    meaningful order, and a run's reward does not exist yet.

    **This is not a live-stream grant.** A row here says a run is happening;
    opening its trajectory goes through `/trials/{id}/stream`, which authorizes
    submitter-or-admin and is unchanged.

    Declared above `/runs/{...}`-shaped routes would matter if this module had
    any; it does not, and `active` is deliberately not a job id.
    """
    limit = min(limit, settings.max_page_size)
    rows, total = await list_runs(
        session,
        principal,
        statuses=ACTIVE_STATUSES,
        task_id=task_id,
        dataset_id=dataset,
        sort=RunSort.SUBMITTED_AT,
        order=SortOrder.DESC,
        limit=limit,
        offset=offset,
    )
    return Page(
        items=[run_read(row, principal) for row in rows],
        total=total,
        limit=limit,
        offset=offset,
    )
