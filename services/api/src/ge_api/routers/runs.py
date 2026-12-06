"""Runs: every run visible, findable, re-enterable (ticket 139-A).

Round 2's complaint was not that a job endpoint was missing a field. It was
that `/jobs` had no list at all -- only `POST`, a one-task-one-user `/active`,
`/{id}`, and `/cancel` -- so a run became unreachable the moment you left the
page you launched it from, and an errored run became a gap rather than a row.

Two routes, one predicate, one projection:

* `GET /runs` -- the searchable, filterable, sortable table. Own runs at any
  status, plus the runs of tasks that are themselves public.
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

import base64
import struct
from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.deps import ApiConfig, CurrentUser, DbSession, OptionalUser
from ge_api.schemas import (
    ActiveRunPage,
    Page,
    RunRead,
    RunTrialSummaryBatchRequest,
    RunTrialSummaryRead,
    TaskRunBatchRead,
    TaskRunBatchRequest,
    TaskRunPage,
)
from ge_api.services.custom_benchmarks import CustomBenchmarkNotFound, load_owned
from ge_api.services.run_group_failures import viewer_failure_trials
from ge_api.services.run_list_reads import (
    RunFilters,
    graded_runs_by_tasks,
    read_runs,
    read_runs_page,
)
from ge_api.services.run_totals import task_run_totals
from ge_api.services.runs import (
    RunSort,
    SortOrder,
    read_trial_summaries,
    viewer_trial_clause,
)
from ge_core.ports.identity import Principal
from ge_core.ports.runner import RunStatus

router = APIRouter(prefix="/runs", tags=["runs"])

#: What `/runs/active` means. `pending` is in it deliberately: a queued run is
#: something the user asked for and is waiting on, and a strip that shows only
#: `running` looks empty for exactly as long as the worker takes to claim.
ACTIVE_STATUSES = (RunStatus.PENDING, RunStatus.RUNNING)


async def _require_custom_benchmark_scope(
    session: AsyncSession,
    principal: Principal | None,
    dataset: UUID | None,
    custom_benchmark: UUID | None,
) -> None:
    """Refuse a custom-benchmark filter the caller may not use: 422 with a second task
    source, 401 for a visitor, and a non-owner's 404 like every benchmark read."""
    if custom_benchmark is None:
        return
    if dataset is not None:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="filter by dataset or custom_benchmark, not both",
        )
    if principal is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, detail="sign in required")
    try:
        await load_owned(session, principal, custom_benchmark, edit=False)
    except CustomBenchmarkNotFound as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


def _require_admin_without_benchmark(
    principal: Principal | None, filters: RunFilters
) -> None:
    """Refuse a read naming no dataset or custom benchmark to all but admins: 401 for a
    visitor, 403 for a signed-in account (STA-450)."""
    if filters.dataset_id is not None or filters.custom_benchmark_id is not None:
        return
    if principal is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, detail="sign in required")
    if not principal.is_admin:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            detail="the all-runs list is for admins; "
            "filter by dataset or custom_benchmark",
        )


async def _checked_filters(
    session: AsyncSession, principal: Principal | None, filters: RunFilters
) -> RunFilters:
    """*filters* once the caller may read them (an admin, or a benchmark's runs with a
    custom one proved), with purged runs listed only to a signed-in caller."""
    _require_admin_without_benchmark(principal, filters)
    await _require_custom_benchmark_scope(
        session, principal, filters.dataset_id, filters.custom_benchmark_id
    )
    return replace(
        filters, include_purged=filters.include_purged and principal is not None
    )


def run_filters(
    status: Annotated[
        list[RunStatus] | None,
        Query(
            description="Repeatable. Any of pending/running/succeeded/failed/cancelled"
        ),
    ] = None,
    task_id: Annotated[UUID | None, Query()] = None,
    all_versions: Annotated[
        bool,
        Query(description="With task_id: runs of every version of that task"),
    ] = False,
    dataset: Annotated[
        UUID | None,
        Query(description="Canonical dataset (benchmark) the task belongs to"),
    ] = None,
    custom_benchmark: Annotated[
        UUID | None,
        Query(description="Your custom benchmark; its members' runs only"),
    ] = None,
    grouped: Annotated[
        bool | None, Query(description="Whether a run belongs to a run group")
    ] = None,
    graded_only: Annotated[
        bool,
        Query(
            description="Only successful runs holding at least one counted graded trial"
        ),
    ] = False,
    agent: Annotated[
        str | None, Query(description="Harness name, as the run was configured")
    ] = None,
    submitted_by: Annotated[
        str | None, Query(description="Exact user id; narrows, never widens")
    ] = None,
    q: Annotated[
        str | None,
        Query(description="Substring of task org/name/title, agent, or model"),
    ] = None,
    since: Annotated[
        datetime | None, Query(description="Submitted at or after this instant")
    ] = None,
    include_purged: Annotated[
        bool, Query(description="Also list runs whose files an admin purged")
    ] = False,
) -> RunFilters:
    """The filters `GET /runs` takes, declared here once and read as run reads take
    them."""
    return RunFilters(
        statuses=status,
        task_id=task_id,
        all_versions=all_versions,
        dataset_id=dataset,
        custom_benchmark_id=custom_benchmark,
        grouped=grouped,
        graded_only=graded_only,
        agent=agent,
        submitted_by=submitted_by,
        q=q,
        since=since,
        include_purged=include_purged,
    )


RunFilterQuery = Annotated[RunFilters, Depends(run_filters)]


def failure_candidates(items: Sequence[RunRead]) -> dict[UUID, str]:
    """Rows whose failure trial the stored projection did not already resolve."""
    return {
        item.job_id: item.last_error
        for item in items
        if item.failure_trial_id is None
        and item.last_error is not None
        and len(item.trial_ids) > 1
    }


def with_failure_trial_ids(
    items: Sequence[RunRead], matched: Mapping[UUID, UUID]
) -> list[RunRead]:
    """The page with each matched failure trial id attached."""
    return [
        item.model_copy(update={"failure_trial_id": matched[item.job_id]})
        if item.job_id in matched
        else item
        for item in items
    ]


@router.get("", response_model=Page[RunRead], summary="Search runs")
async def list_runs_route(
    principal: OptionalUser,
    session: DbSession,
    settings: ApiConfig,
    filters: RunFilterQuery,
    sort: Annotated[RunSort, Query()] = RunSort.SUBMITTED_AT,
    order: Annotated[SortOrder, Query()] = SortOrder.DESC,
    limit: Annotated[int, Query(ge=1)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> Page[RunRead]:
    """Runs you may see, filtered and sorted server-side.

    **Who may ask.** A read naming a `dataset` or `custom_benchmark` is any
    account's; one naming neither is for admins (401 visitor, 403 others).

    **Who is in the page.** Your own runs at any status -- an errored run is a
    row carrying its `last_error`, which is the whole point -- plus the runs of
    tasks that are themselves public (`benchmark`, or `listed` and accepted). A
    run inherits its task's audience and has none of its own: a successful run
    of an unpublished task someone is still testing stays theirs.

    **What a row says.** Everything about the run, including the error text and
    the spend, on a stranger's row as much as on yours: the ruling is that a
    *visible* run row is fully public. The two rulings meet here -- the first
    narrows which rows are visible, the second says a visible one holds nothing
    back except the fields that describe the machine rather than the run
    (`external_ref` and the `env` selectors). No row at any level carries the
    `harbor_job_config` bundle path.

    **Filtering, searching, and sorting are the server's job**, not a client's
    over a page it already has: filtering after pagination filters one page and
    reports a total for another, so the table says "1-12 of 340" over three
    matching rows. That is why `q` exists as a parameter rather than as a
    `.filter()` in the browser.

    `status` repeats (`?status=failed&status=cancelled`) because "everything
    that did not work" is one question, not two requests. `submitted_by`
    narrows and never widens -- it is the "only mine" checkbox, and pointing it
    at another user shows only their runs you could already see. `q` is a
    case-insensitive substring over task org/name/title and the agent/model
    matrix; `?agent=` remains the exact structural filter when precision
    matters (see `services.runs.text_search`).

    Gate and image jobs share `job_submissions` and are never listed: the kind
    filter is applied here rather than offered, because a runs table showing
    the platform's own bookkeeping is a bug with a query parameter for a cause.
    """
    limit = min(limit, settings.max_page_size)
    filters = await _checked_filters(session, principal, filters)
    items, total = await read_runs(
        session, principal, filters, sort=sort, order=order, limit=limit, offset=offset
    )
    failures = failure_candidates(items)
    if failures:
        items = with_failure_trial_ids(
            items,
            await viewer_failure_trials(
                session, failures, viewer_trial_clause(principal)
            ),
        )
    return Page(items=items, total=total, limit=limit, offset=offset)


@router.post(
    "/by-tasks", response_model=TaskRunBatchRead, summary="Batch graded runs by task"
)
async def list_graded_runs_by_tasks_route(
    body: TaskRunBatchRequest,
    principal: CurrentUser,
    session: DbSession,
) -> TaskRunBatchRead:
    """Each named task's page of graded runs, with its configuration totals."""
    # Review: "restore per-principal admission" was shown invalid: the removed slots and
    # deadline named no dated incident (CLAUDE.md Code rule 12), and this route goes
    # with the web switch to Zero's `runs.byFamily` (STA-94).
    pages = await graded_runs_by_tasks(
        session,
        principal,
        task_ids=body.task_ids,
        limit=body.limit,
        offset=body.offset,
    )
    totals = await task_run_totals(
        session,
        principal,
        {task_id: pages[task_id][0] for task_id in body.task_ids},
    )
    return TaskRunBatchRead(
        tasks=[
            TaskRunPage(
                task_id=task_id,
                items=pages[task_id][0],
                has_more=pages[task_id][1],
                limit=body.limit,
                offset=body.offset,
                configurations=totals[task_id].configurations,
                grade_counts=totals[task_id].grade_counts,
                scores_updating=totals[task_id].scores_updating,
                scores_stale=totals[task_id].scores_stale,
            )
            for task_id in body.task_ids
        ]
    )


@router.post("/trial-summaries", response_model=dict[UUID, RunTrialSummaryRead])
async def run_trial_summaries(
    body: RunTrialSummaryBatchRequest, principal: OptionalUser, session: DbSession
) -> dict[UUID, RunTrialSummaryRead]:
    """Return only readable authoritative details from at most 100 requested IDs."""
    return await read_trial_summaries(session, body.trial_ids, principal)


_ACTIVE_CURSOR = struct.Struct("!q16s")
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def _encode_active_cursor(key: tuple[datetime, UUID]) -> str:
    """The cursor that starts a page after the run *key* names: the submit time in
    microseconds since the epoch, then the job id's 16 bytes, base64url-encoded."""
    submitted_at, job_id = key
    micros = (submitted_at - _EPOCH) // timedelta(microseconds=1)
    payload = _ACTIVE_CURSOR.pack(micros, job_id.bytes)
    return base64.urlsafe_b64encode(payload).decode().rstrip("=")


def _decode_active_cursor(cursor: str) -> tuple[datetime, UUID]:
    """The run a cursor from `_encode_active_cursor` names; anything else is a 422."""
    try:
        padding = "=" * (-len(cursor) % 4)
        payload = base64.b64decode(cursor + padding, altchars=b"-_", validate=True)
        micros, job_id = _ACTIVE_CURSOR.unpack(payload)
        return _EPOCH + timedelta(microseconds=micros), UUID(bytes=job_id)
    except (ValueError, struct.error, OverflowError) as exc:
        raise HTTPException(status_code=422, detail="invalid run cursor") from exc


@router.get("/active", response_model=ActiveRunPage, summary="Runs in flight")
async def list_active_runs(
    principal: CurrentUser,
    session: DbSession,
    settings: ApiConfig,
    task_id: Annotated[UUID | None, Query()] = None,
    dataset: Annotated[UUID | None, Query()] = None,
    custom_benchmark: Annotated[UUID | None, Query()] = None,
    grouped: Annotated[bool | None, Query()] = None,
    submitted_by: Annotated[str | None, Query()] = None,
    q: Annotated[str | None, Query()] = None,
    limit: Annotated[int, Query(ge=1)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
    cursor: Annotated[str | None, Query()] = None,
) -> ActiveRunPage:
    # Review (round 2), shown invalid: this body predates the PR; the cursor paragraph
    # the PR adds is two lines. Cutting the body would drop the 2026-08-27 ruling text.
    """Pending and running runs, newest first.

    `cursor`, the `next_cursor` the page before gave, starts the page after the last run
    that page fetched. A cursor and an `offset` cannot be combined (422).

    The same predicate, projection and who-may-ask rule as `GET /runs` (naming
    no `dataset` or `custom_benchmark` is for admins), narrowed by status. A
    separate route rather than a documented filter because "what is
    in flight" is the question the runs page asks on every poll, and a client
    that has to remember two status values to ask it will eventually ask it
    differently in two places.

    Ordered by submission time and not sortable: an in-progress strip has one
    meaningful order, and a run's reward does not exist yet. `submitted_by` and
    `q` are carried over from `GET /runs` because the same table controls sit
    above both views and a control that silently stops working when you switch
    to "in flight" is worse than one that is absent.

    **There is no global activity projection** (principal ruling, 2026-08-27).
    An earlier draft of the ticket had this route add other people's running
    jobs as anonymous activity rows on top of the predicate. It does not: a run
    in flight on an unpublished task is exactly the "private by nature" case
    the ruling names, and being in progress is not a weaker disclosure than
    being finished -- it is the same task, mid-experiment.

    **Nor is it a live-stream grant.** A row here says a run is happening;
    opening its trajectory goes through `/trials/{id}/stream`, which authorizes
    submitter-or-admin and is unchanged.

    Declared above `/runs/{...}`-shaped routes would matter if this module had
    any; it does not, and `active` is deliberately not a job id.
    """
    if cursor is not None and offset:
        raise HTTPException(
            status_code=422, detail="a cursor and an offset cannot be combined"
        )
    after = _decode_active_cursor(cursor) if cursor is not None else None
    limit = min(limit, settings.max_page_size)
    filters = await _checked_filters(
        session,
        principal,
        RunFilters(
            statuses=ACTIVE_STATUSES,
            task_id=task_id,
            dataset_id=dataset,
            custom_benchmark_id=custom_benchmark,
            grouped=grouped,
            submitted_by=submitted_by,
            q=q,
        ),
    )
    items, total, last = await read_runs_page(
        session,
        principal,
        filters,
        sort=RunSort.SUBMITTED_AT,
        order=SortOrder.DESC,
        limit=limit,
        offset=offset,
        after=after,
    )
    return ActiveRunPage(
        items=items,
        total=total,
        limit=limit,
        offset=offset,
        next_cursor=None if last is None else _encode_active_cursor(last),
    )
