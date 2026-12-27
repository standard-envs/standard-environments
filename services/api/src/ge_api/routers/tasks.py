"""Task search, list, and detail (SPEC 7 `bundles` service, read side).

Search runs against promoted columns only. That is the point of promoting them:
`tasks` is a thin index over content that lives in object storage, so a filter
that cannot be expressed against a column here is a filter that would have to
open every bundle.

Two list shapes, because "tasks" means two things:

* `/tasks` lists *current* versions -- the catalog view. Superseded rows are
  hidden by default, since a contributor with six iterations should appear once.
* `/tasks/{org}/{name}/versions` lists every version of one task, newest first.
  That is the history view, and it exists without SCD-2 tables because a version
  is just another row.
"""

from __future__ import annotations

from typing import Annotated
from uuid import UUID

import sqlalchemy as sa
from fastapi import APIRouter, HTTPException, Query, status
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import Task, TaskShare, ValidityGateResult
from ge_api.deps import (
    ApiConfig,
    CoreServices,
    CurrentUser,
    DbSession,
    ImageLivenessDep,
    Storage,
)

# The draft tree's page ceiling, imported rather than restated: the two routes
# page the same manifest through the same limit, and a second literal is a
# second thing to change.
from ge_api.routers.authoring import MAX_TREE_PAGE
from ge_api.schemas import (
    GateRunRead,
    GateRunRequest,
    JobEnvSelectors,
    Page,
    ShareCreate,
    ShareRead,
    StartSheetRead,
    TaskDetail,
    TaskFacetField,
    TaskFacetRead,
    TaskFacetValueRead,
    TaskFileRead,
    TaskMemberCountsRead,
    TaskRead,
    TaskStartEnvRead,
    TaskTreeEntryRead,
    TaskTreeRead,
    TrustCreate,
    TrustRead,
    VisibilityUpdate,
)
from ge_api.services.authored_runs import authored_task_run_status
from ge_api.services.catalog_search import (
    CatalogQuery,
    SearchScope,
    matching_task_ids,
    split_words,
)
from ge_api.services.credentials import (
    CredentialForbidden,
    CredentialNotFound,
    CredentialRolesConflict,
    CredentialSelectionAmbiguous,
    CredentialUnusable,
)
from ge_api.services.dataset_reads import dataset_membership_filter
from ge_api.services.gate import (
    GateRunRefused,
    enqueue_gate_run,
    quality_check_credential_id,
)
from ge_api.services.gate_read import read_task_validity_gate
from ge_api.services.launcher_input_registration import register_launcher_inputs
from ge_api.services.local_transfer import (
    PAYMENT_REQUIRED,
    LocalTransfer,
    paid_download,
)
from ge_api.services.owner_trust import TrustRefused, trust_task
from ge_api.services.run_visibility import graded_counts
from ge_api.services.start_env import read_start_env
from ge_api.services.start_sheet import stored_start_sheet
from ge_api.services.submission_eligibility import read_credential_provenance
from ge_api.services.task_access import may_run_task, teammates_task
from ge_api.services.task_archive import (
    ARCHIVE_MEDIA_TYPE,
    TaskArchiveResponse,
    task_archive_chunks,
)
from ge_api.services.task_capabilities import read_task_capabilities
from ge_api.services.task_reads import (
    attach_fork_origin,
    attach_run_readiness,
    attach_source_benchmark,
    attach_task_taxonomy,
    task_read,
    task_reads,
)
from ge_api.services.task_tree import (
    TaskFileNotFound,
    TaskFileTooLarge,
    TaskFileUnsupported,
    TaskTreeNotFound,
    TaskTreeUnavailable,
    project_entries,
    read_manifest,
    read_manifest_file,
    read_visible_task_digest,
    requested_manifest_path,
)
from ge_api.services.task_workspace import _projection_semaphore
from ge_api.services.visibility import (
    VisibilityForbidden,
    grant_share,
    revoke_share,
    set_visibility,
    visible_to,
)
from ge_cli_core.models.job_env import safe_job_env_selectors
from ge_core.harbor.launcher_inputs import LauncherInputDeclaration
from ge_core.models.review import ReviewState
from ge_core.models.task import GateCredentialPolicy, TaskProvenance, TaskVisibility
from ge_core.ports.identity import Principal
from ge_core.ports.meter import SpendRefused
from ge_core.task_judge import names_no_judge_selector

router = APIRouter(prefix="/tasks", tags=["tasks"])


@router.get("", response_model=Page[TaskRead], summary="Search tasks")
async def list_tasks(
    principal: CurrentUser,
    session: DbSession,
    settings: ApiConfig,
    q: Annotated[str | None, Query(description="Substring of title or name")] = None,
    domain: Annotated[str | None, Query()] = None,
    category: Annotated[str | None, Query()] = None,
    difficulty: Annotated[str | None, Query()] = None,
    state: Annotated[ReviewState | None, Query()] = None,
    provenance: Annotated[TaskProvenance | None, Query()] = None,
    visibility: Annotated[TaskVisibility | None, Query()] = None,
    dataset_id: Annotated[
        UUID | None,
        Query(
            description=(
                "Only tasks published by this canonical dataset. Returns the "
                "exact versions the publication pinned, including any later "
                "superseded, so the result matches "
                "GET /datasets/{dataset_id}/tasks."
            )
        ),
    ] = None,
    include_member_counts: Annotated[
        bool,
        Query(
            description=(
                "Include viewer-scoped run and graded-trial counts for this page; "
                "requires dataset_id."
            )
        ),
    ] = False,
    tag: Annotated[list[str] | None, Query(description="Repeatable; ANDed")] = None,
    app_slug: Annotated[
        list[str] | None, Query(description="Repeatable; ANDed")
    ] = None,
    contributor_id: Annotated[str | None, Query()] = None,
    forked: Annotated[
        bool | None,
        Query(description="true: only forks (a forked_from_digest); false: none"),
    ] = None,
    organization: Annotated[
        bool,
        Query(
            description=(
                "Only private tasks made by others in the caller's shared organization"
            )
        ),
    ] = False,
    profile_version: Annotated[str | None, Query()] = None,
    has_golden_trajectory: Annotated[bool | None, Query()] = None,
    include_superseded: Annotated[bool, Query()] = False,
    limit: Annotated[int, Query(ge=1)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> Page[TaskRead]:
    """List task versions, filtered.

    You see your own work, the curated benchmark corpus, anything published to
    the catalog, anything explicitly shared with you, the member tasks of a
    published Community benchmark, and your shared organization's own tasks.
    Nothing else -- being reviewed no longer means being visible (D17, R1).

    That is a one-line rule here rather than a second endpoint, which is the
    whole reason SPEC 6.2 collapses nine page trees into one route tree; and it
    is *the same* line in every read path, which is why it lives in
    `services.visibility` rather than being spelled out per route.
    """
    if include_member_counts and dataset_id is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="include_member_counts requires dataset_id",
        )
    limit = min(limit, settings.max_page_size)
    # First condition, always, and applied to the count as well as the page --
    # a predicate on the rows but not the total produces a "1-50 of 812" over
    # 12 visible tasks, which leaks the size of everyone else's estate.
    conditions: list[sa.ColumnElement[bool]] = [visible_to(principal)]

    if visibility is not None:
        # A filter, not a widening. It narrows what you may already see, in the
        # same way `?provenance=` does -- "show me my private drafts" is the
        # query a contributor actually types.
        conditions.append(Task.visibility == visibility)

    if words := split_words(q or ""):
        # Public tasks and published Community members come from the index, other
        # private ones from here; no index is a 503, as private rows alone look whole.
        public = sa.bindparam(
            "text_task_ids",
            await matching_task_ids(CatalogQuery(words, SearchScope.TASK_LIST)),
            type_=ARRAY(sa.Uuid),
        )
        conditions.append(
            sa.or_(
                Task.task_id == sa.any_(public),
                sa.and_(
                    Task.visibility != TaskVisibility.BENCHMARK,
                    *[
                        Task.search_text.contains(word, autoescape=True)
                        for word in words
                    ],
                ),
            )
        )
    if domain:
        conditions.append(Task.domain == domain)
    if category:
        conditions.append(Task.category == category)
    if difficulty:
        conditions.append(Task.difficulty == difficulty)
    if state is not None:
        conditions.append(Task.state == state)
    if provenance is not None:
        # A filter, not a restriction. The benchmark corpus is *meant* to be
        # browsable -- SPEC 8.5 makes it the task explorer's day-one content.
        # What it must never do is reach a listing, and that is enforced in the
        # database (`LISTING_PROVENANCE_TRIGGER`) rather than here, because a
        # query parameter no caller is obliged to pass is not an invariant.
        conditions.append(Task.provenance == provenance)
    if dataset_id is not None:
        # The filter that makes the corpus addressable by *which* dataset it
        # is. `?provenance=benchmark_reference` was the only way to name it,
        # and every publication answers to that filter identically -- so with
        # two published datasets it returns their union under either name, with
        # no error to say so. Narrows, like every other filter here: it is
        # ANDed with `visible_to`, never a way around it.
        #
        # It does, however, turn off the hide-superseded default below --
        # membership pins exact versions, so the dataset says what is in it.
        conditions.append(dataset_membership_filter(dataset_id))
    if tag:
        # `@>` (contains) rather than `&&` (overlaps): repeating ?tag= should
        # narrow the result, not widen it.
        conditions.append(Task.tags.contains(tag))
    if app_slug:
        conditions.append(Task.app_slugs.contains(app_slug))
    if contributor_id:
        conditions.append(Task.contributor_id == contributor_id)
    if forked is not None:
        # Lineage, not visibility: a fork stays a fork when its author shares it.
        conditions.append(
            Task.forked_from_digest.is_not(None)
            if forked
            else Task.forked_from_digest.is_(None)
        )
    if organization:
        conditions.append(teammates_task(principal))
    if profile_version:
        conditions.append(Task.profile_version == profile_version)
    if has_golden_trajectory is not None:
        conditions.append(Task.has_golden_trajectory.is_(has_golden_trajectory))
    if not include_superseded and dataset_id is None:
        # `dataset_id is None` is the whole point of this clause's condition.
        # A membership row pins an *exact* version -- `(task_id, task_digest)`
        # -- so when the caller has named a dataset, the membership is the
        # authority on what is in it and the catalog's hide-superseded default
        # is simply the wrong question. Left in, a task version that authoring
        # later superseded silently vanished from `?dataset_id=` while
        # `/datasets/{id}/tasks` still listed it: two routes disagreeing about
        # one dataset's own membership, with no error anywhere.
        #
        # A published dataset must never appear to shrink because someone
        # forked one of its tasks and moved on. That is the same reason the
        # FK is on the digest and not the id alone.
        conditions.append(Task.superseded_by_task_id.is_(None))

    where = sa.and_(*conditions) if conditions else sa.true()

    total = await session.scalar(
        sa.select(sa.func.count()).select_from(Task).where(where)
    )
    rows = list(
        await session.scalars(
            sa.select(Task)
            .where(where)
            # `task_id` breaks ties: ordering by a timestamp alone is not a total
            # order, and a non-total order makes pagination drop and repeat rows.
            .order_by(Task.created_at.desc(), Task.task_id.desc())
            .limit(limit)
            .offset(offset)
        )
    )
    reads = await task_reads(session, rows, principal=principal)
    if include_member_counts and rows:
        counts = await graded_counts(session, principal, rows)
        for read in reads:
            run_count, graded_trial_count = counts.get((read.org, read.name), (0, 0))
            read.member_counts = TaskMemberCountsRead(
                run_count=run_count, graded_trial_count=graded_trial_count
            )
    return Page(
        items=reads,
        total=total or 0,
        limit=limit,
        offset=offset,
    )


# Registered **before** `/{task_id}`, and it has to be. FastAPI matches routes
# in registration order, so with `/{task_id}` first the literal path `/facets`
# is captured by the UUID parameter and the request 422s on a path that exists.
@router.get(
    "/facets",
    response_model=TaskFacetRead,
    summary="Distinct values and counts for one task column",
)
async def list_task_facets(
    principal: CurrentUser,
    session: DbSession,
    field: Annotated[
        TaskFacetField, Query(description="Which column to tally")
    ] = TaskFacetField.DOMAIN,
    dataset_id: Annotated[UUID | None, Query()] = None,
    domain: Annotated[str | None, Query()] = None,
    category: Annotated[str | None, Query()] = None,
) -> TaskFacetRead:
    """Tally one column across the curated corpus.

    This is the index a sector chip row is built from: the counts *are* the
    navigation, and clicking a value hands it straight back as a filter on
    `GET /tasks`. Without it the frontend walks the whole task list page by
    page to derive the same tally -- three requests for today's 480 tasks, and
    growing with the corpus for a number the database computes in one scan.

    **Contract: a chip must link to `?{field}={value}&visibility=benchmark`,
    both parameters.** This endpoint tallies the shared corpus; `GET /tasks`
    shows everything the *caller* may see. Those are different scopes on
    purpose -- see the note on `benchmark` scoping below -- so a chip linking
    to `?domain=X` alone reads "3" and lands on 4 rows for any caller who
    happens to own a private task in that domain. `?visibility=benchmark`
    narrows the list to exactly what was counted, and it is not a new
    parameter: `GET /tasks` has always accepted it.

    Stated here rather than fixed by widening the tally, because the tally is
    the half that is right. Making the counts principal-scoped would make two
    people disagree about how big a sector is, which is worse than a client
    having to send a second parameter that already exists.

    **Scoped to `benchmark` visibility**, not to everything the caller may see.
    A sector index is a statement about the shared corpus; folding in the
    caller's own private drafts would make two people disagree about how many
    tasks a sector has. `visible_to` is ANDed anyway, redundantly today because
    `benchmark` is public to everyone (R25) -- but if that disjunct ever
    narrows, this narrows with it instead of becoming the one read path that
    forgot.

    Superseded versions are excluded by default, matching `GET /tasks`. When a
    dataset is named, both routes instead keep the exact versions its
    membership pins. A chip reading "42" that filters to 37 rows is a bug
    report waiting to happen.
    """
    column = getattr(Task, field.value)
    conditions = [
        Task.visibility == TaskVisibility.BENCHMARK,
        visible_to(principal),
    ]
    if dataset_id is not None:
        conditions.append(dataset_membership_filter(dataset_id))
    else:
        conditions.append(Task.superseded_by_task_id.is_(None))
    if domain:
        conditions.append(Task.domain == domain)
    if category:
        conditions.append(Task.category == category)
    where = sa.and_(*conditions)
    total = await session.scalar(
        sa.select(sa.func.count()).select_from(Task).where(where)
    )
    rows = await session.execute(
        sa.select(column, sa.func.count().label("count"))
        .where(sa.and_(where, column.is_not(None)))
        .group_by(column)
        # Count first because the chips are ranked by it; value second because
        # `ORDER BY count` alone is not a total order and two sectors of equal
        # size would swap places between identical requests.
        .order_by(sa.desc("count"), column.asc())
    )
    return TaskFacetRead(
        field=field,
        values=[
            TaskFacetValueRead(value=value, count=count) for value, count in rows.all()
        ],
        total=total or 0,
    )


@router.get("/{task_id}", response_model=TaskDetail, summary="Task detail")
async def get_task(
    principal: CurrentUser,
    session: DbSession,
    task_id: UUID,
) -> TaskDetail:
    """One task version with its gate result and provenance."""
    # The predicate goes in the WHERE rather than into an `if` after the fetch,
    # which collapses "does not exist" and "you may not see it" into one code
    # path. 404 for both, deliberately: telling a stranger that a task exists
    # but is not theirs leaks the existence of unreleased work, and a task id
    # is guessable enough to matter once tasks are commercial.
    task = await session.scalar(
        sa.select(Task).where(Task.task_id == task_id, visible_to(principal))
    )
    if task is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=f"no task {task_id}"
        )

    gate = await session.get(ValidityGateResult, task_id)
    detail = TaskDetail.model_validate(task)
    capabilities = await read_task_capabilities(session, task, principal)
    detail.can_run = capabilities.can_run
    detail.can_run_gate = capabilities.can_run_gate
    detail.can_save_private = capabilities.can_save_private
    await attach_task_taxonomy(session, [detail])
    await attach_run_readiness(session, [task], [detail])
    await attach_source_benchmark(session, [detail])
    # This is the API's task read for API-key clients, so it carries what the list
    # routes carry; the web task page reads `/workspace`, which maps the same field.
    await attach_fork_origin(session, principal, [detail])
    detail.author_run_status = await authored_task_run_status(session, task)
    detail.validity_gate = await read_task_validity_gate(session, task_id)
    detail.credential_provenance = await read_credential_provenance(
        session,
        task,
        gate.evidence_history_id if gate is not None else None,
        checked_at=gate.checked_at if gate is not None else None,
    )
    return detail


@router.get(
    "/{task_id}/archive",
    response_class=TaskArchiveResponse,
    status_code=status.HTTP_200_OK,
    responses={
        200: {
            "description": (
                "A storage or integrity failure after headers interrupts the body. "
                "Complete the download and verify the gzip trailer before using it."
            ),
            "content": {
                ARCHIVE_MEDIA_TYPE: {"schema": {"type": "string", "format": "binary"}}
            },
        },
        402: PAYMENT_REQUIRED,
        404: {"description": "No visible task at this ID"},
        409: {
            "description": "Indexed task archive missing or invalid before streaming"
        },
        503: {"description": "Task storage temporarily unreachable before streaming"},
    },
    summary="Download an immutable task archive",
)
async def download_task_archive(
    principal: CurrentUser,
    session: DbSession,
    storage: Storage,
    task_id: UUID,
) -> TaskArchiveResponse:
    """Authorize the exact version and release the DB before reading its archive."""
    try:
        digest = await read_visible_task_digest(session, principal, task_id)
        transfer = await paid_download(
            session, principal.user_id, LocalTransfer.TASK_PULL, task_id
        )
        await session.close()
        chunks = await task_archive_chunks(storage, digest)
    except TaskTreeNotFound as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
        ) from exc
    except TaskTreeUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail=str(exc)
        ) from exc
    return TaskArchiveResponse(task_id, chunks, transfer)


@router.get(
    "/{task_id}/tree",
    response_model=TaskTreeRead,
    summary="Browse a published task's file tree",
)
async def list_task_tree(
    principal: CurrentUser,
    session: DbSession,
    storage: Storage,
    task_id: UUID,
    limit: Annotated[int, Query(ge=1, le=MAX_TREE_PAGE)] = 250,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> TaskTreeRead:
    """Page an authorized immutable manifest after releasing its DB checkout."""
    try:
        digest = await read_visible_task_digest(session, principal, task_id)
        await session.close()
        entries = project_entries(await read_manifest(storage, digest))
    except TaskTreeNotFound as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
        ) from exc
    except TaskTreeUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail=str(exc)
        ) from exc
    page = entries[offset : offset + limit]
    return TaskTreeRead(
        entries=[TaskTreeEntryRead.model_validate(entry) for entry in page],
        total=len(entries),
        limit=limit,
        offset=offset,
    )


@router.get(
    "/{task_id}/file",
    response_model=TaskFileRead,
    summary="Preview one published task file",
)
async def get_task_file(
    principal: CurrentUser,
    session: DbSession,
    storage: Storage,
    task_id: UUID,
    path: Annotated[str, Query(min_length=1)],
) -> TaskFileRead:
    """Fetch one verified UTF-8 blob through its visible task manifest."""
    try:
        path = requested_manifest_path(path, "task")
        digest = await read_visible_task_digest(session, principal, task_id)
        await session.close()
        entries = await read_manifest(storage, digest)
        file = await read_manifest_file(storage, entries, path)
    except (TaskTreeNotFound, TaskFileNotFound) as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
        ) from exc
    except TaskFileUnsupported as exc:
        raise HTTPException(
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE, detail=str(exc)
        ) from exc
    except TaskFileTooLarge as exc:
        raise HTTPException(
            status_code=status.HTTP_413_CONTENT_TOO_LARGE, detail=str(exc)
        ) from exc
    except TaskTreeUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail=str(exc)
        ) from exc
    return TaskFileRead.model_validate(file)


@router.get(
    "/{task_id}/start-env",
    response_model=TaskStartEnvRead,
    summary="The names and saved logins for a task's own start.sh",
)
async def get_task_start_env(
    principal: CurrentUser,
    session: DbSession,
    storage: Storage,
    task_id: UUID,
    services: CoreServices,
    image_liveness: ImageLivenessDep,
) -> TaskStartEnvRead:
    """What the person who added this version may fill in for its launcher."""
    try:
        return await read_start_env(
            session,
            storage,
            principal,
            task_id,
            settings=services.settings,
            image_liveness=image_liveness,
        )
    except TaskTreeNotFound as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
        ) from exc
    except TaskTreeUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail=str(exc)
        ) from exc


@router.get(
    "/{task_id}/start-sheet",
    response_model=StartSheetRead,
    summary="What will start for one task, and what is missing",
)
async def get_task_start_sheet(
    principal: CurrentUser, session: DbSession, storage: Storage, task_id: UUID
) -> StartSheetRead:
    """The start sheet of a task whose files the caller may read, with the state of
    the caller's own saved keys."""
    try:
        digest = await read_visible_task_digest(session, principal, task_id)
        await session.close()
    except TaskTreeNotFound as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
        ) from exc
    except TaskTreeUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail=str(exc)
        ) from exc
    # A task page's own slots: a very large task takes seconds of processor time.
    async with _projection_semaphore():
        lines = await stored_start_sheet(session, principal.user_id, storage, digest)
    return StartSheetRead(lines=lines)


@router.get(
    "/{org}/{name}/versions",
    response_model=Page[TaskRead],
    summary="Every version of one task",
)
async def list_versions(
    principal: CurrentUser,
    session: DbSession,
    settings: ApiConfig,
    org: str,
    name: str,
    limit: Annotated[int, Query(ge=1)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> Page[TaskRead]:
    """The version history, newest first.

    This is what replaced SCD-2 versioning across ~65 tables: one row per
    version, ordered by a counter, with the digest as the real identity.

    Filtered per version, not per name. Visibility is a property of a row and
    `tasks` is one row per version, so a contributor who shared version 3 and
    then kept working shows exactly version 3 here -- the later drafts are not
    yet anyone else's business. Before D17 this route filtered on nothing at
    all and handed every version of every task to any caller who knew an
    `org/name`, which was the largest read leak in the service.
    """
    limit = min(limit, settings.max_page_size)
    where = sa.and_(Task.org == org, Task.name == name, visible_to(principal))
    total = await session.scalar(
        sa.select(sa.func.count()).select_from(Task).where(where)
    )
    rows = await session.scalars(
        sa.select(Task)
        .where(where)
        .order_by(Task.version.desc())
        .limit(limit)
        .offset(offset)
    )
    return Page(
        items=await task_reads(session, rows, principal=principal),
        total=total or 0,
        limit=limit,
        offset=offset,
    )


# --------------------------------------------------------------------------
# the write side of D17: choosing who sees your work
# --------------------------------------------------------------------------
#
# Three routes, all author-only. They are what makes "private by default"
# livable rather than merely safe: a default nobody can move is not a default,
# it is a wall. The sharing *UI* is out of scope this wave (007 "Not in"); the
# API is not, because without it the ladder has six values and no way to climb.


async def _own_task(session: AsyncSession, principal: Principal, task_id: UUID) -> Task:
    """Fetch a task the caller may at least see, or 404.

    Authorization to *act* is then the service's business, so that "task does
    not exist" and "task is not yours" cannot accidentally return different
    status codes from different routes.
    """
    task = await session.scalar(
        sa.select(Task).where(Task.task_id == task_id, visible_to(principal))
    )
    if task is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=f"no task {task_id}"
        )
    return task


@router.post(
    "/{task_id}/gate",
    response_model=GateRunRead,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Run the validity gate on a task, server-side",
)
async def create_gate_run(
    principal: CurrentUser,
    session: DbSession,
    services: CoreServices,
    settings: ApiConfig,
    task_id: UUID,
    body: GateRunRequest | None = None,
) -> GateRunRead:
    """Queue the gate ladder: nop 0.0, then oracle 1.0, then the check rung.

    The third rung is Harbor's `analyze` phase (a) and it runs only when the
    caller holds a credential its agent can authenticate with -- see below.

    202, not 200: the run is container trials and takes as long as the task
    takes. The result lands on `GET /tasks/{task_id}` under `validity_gate`,
    where `outcome` names it in SPEC 8.4b's vocabulary.

    **Author or admin only.** It spends metered money against the caller's
    ceiling on someone else's bytes, and after 007 every contributor can see the
    whole benchmark corpus -- so "anyone who can read the task" would mean any
    contributor can queue 480 metered runs. Reviewers are deliberately not
    included: a reviewer who needs a gate run needs the author to ask for one,
    which keeps the spend attached to the person who owns the task.

    `SpendRefused` becomes a 402 rather than a 400. The request is well-formed
    and the caller is authorized; what is missing is budget, and that is the one
    thing a client can actually act on by topping up.
    """
    task = await _own_task(session, principal, task_id)
    # Benchmark references are open to any user (principal ruling, 2026-08-26); the
    # spend still attaches to the caller pressing the button.
    if not may_run_task(principal, task):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="only the task's author or an admin may queue a gate run",
        )

    if (
        body is not None
        and body.credential_policy is GateCredentialPolicy.OWNER_KEYS_REQUIRED
    ):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={
                "code": "platform_revalidation_unavailable",
                "required_credential_source": "platform",
                "message": (
                    "Revalidation on the owner's keys is unavailable until "
                    "the owner's provider key is configured; no gate run was queued"
                ),
            },
        )

    requested = body.estimated_usd if body is not None else None
    estimated_usd = requested if requested is not None else settings.gate_estimated_usd
    credential_id = body.credential_id if body is not None else None
    judge_credential_id = body.judge_credential_id if body is not None else None

    # The check rung (ticket 135) runs claude-code, so the ladder can only
    # climb to it if the caller holds a credential that agent can authenticate
    # with. Resolved here, once, and its presence is what budgets the rung.
    #
    # A caller without one is *not* refused: nop and oracle are the free and
    # the cheap rung and both still answer real questions about the task, and
    # refusing the whole ladder over the third rung would take the first-run
    # gate buttons away from every user who has not registered a Claude
    # credential. Their gate simply stops at oracle and the panel says the
    # check has not run -- which is true.
    quality_credential_id: UUID | None = None
    quality_estimated_usd: float | None = None
    try:
        quality_credential_id = await quality_check_credential_id(
            session,
            user_id=principal.user_id,
            credential_id=credential_id,
            judge_credential_id=judge_credential_id,
            task_default_judge=names_no_judge_selector(
                body.env.as_mapping() if body is not None else None
            ),
        )
    except (
        CredentialUnusable,
        CredentialNotFound,
        CredentialForbidden,
        CredentialSelectionAmbiguous,
        CredentialRolesConflict,
    ):
        quality_credential_id = None
    if quality_credential_id is not None:
        credential_id = quality_credential_id
        requested_quality = body.quality_estimated_usd if body is not None else None
        quality_estimated_usd = (
            requested_quality
            if requested_quality is not None
            else settings.gate_quality_estimated_usd
        )

    lane = services.settings.runner.environment.value
    if refusal := services.settings.runner.lane_refusal(lane):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=refusal)
    try:
        job = await enqueue_gate_run(
            session,
            task,
            meter=services.meter,
            submitted_by=principal.user_id,
            estimated_usd=estimated_usd,
            quality_estimated_usd=quality_estimated_usd,
            quality_credential_id=quality_credential_id,
            environment=services.settings.runner.environment.value,
            credential_id=None,
            judge_credential_id=judge_credential_id,
            env=body.env.as_mapping() if body is not None else None,
        )
    except SpendRefused as exc:
        raise HTTPException(
            status_code=status.HTTP_402_PAYMENT_REQUIRED, detail=str(exc)
        ) from exc
    except (CredentialSelectionAmbiguous, CredentialRolesConflict) as exc:
        # 409, alongside the other "no amount of money fixes this" refusal.
        # These reached the caller as an unhandled 500 before: the gate uses
        # the spendless fallback, which considers *every* live credential, so
        # any user holding two hit it on the ordinary path.
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail=str(exc)
        ) from exc
    except CredentialUnusable as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail=str(exc)
        ) from exc
    except CredentialNotFound as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=f"no credential {exc}"
        ) from exc
    except CredentialForbidden as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="a credential belongs to the user who registered it",
        ) from exc
    except GateRunRefused as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail=str(exc)
        ) from exc

    return GateRunRead(
        job_id=job.job_id,
        task_id=task.task_id,
        digest=task.digest,
        kind=job.kind,
        status=str(job.status),
        estimated_usd=job.estimated_usd,
        env=JobEnvSelectors.from_mapping(
            safe_job_env_selectors({row.name: row.value for row in job.env})
        ),
    )


def _forbidden(exc: VisibilityForbidden) -> HTTPException:
    return HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))


@router.patch(
    "/{task_id}/visibility",
    response_model=TaskRead,
    summary="Move a task along the visibility ladder",
)
async def update_visibility(
    principal: CurrentUser,
    session: DbSession,
    task_id: UUID,
    body: VisibilityUpdate,
) -> TaskRead:
    """Set `private`, `shared`, or `collaborative`. The author's call.

    The other three values are refused with a 403 that says why: `benchmark`,
    `listed`, and `rfq_submitted` record that curation, a review, or an RFQ
    submission happened, so accepting one here would let any contributor
    publish to the catalog with a PATCH. The database refuses the same write
    (`TASK_VISIBILITY_TRIGGER`); this is the layer that turns it into a
    sentence a human can act on.
    """
    task = await _own_task(session, principal, task_id)
    try:
        await set_visibility(session, task, principal, body.visibility)
    except VisibilityForbidden as exc:
        raise _forbidden(exc) from exc
    return await task_read(session, task, principal=principal)


@router.put(
    "/{task_id}/launcher-inputs",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Register the launcher inputs for one task version",
)
async def put_launcher_inputs(
    principal: CurrentUser,
    session: DbSession,
    storage: Storage,
    task_id: UUID,
    body: LauncherInputDeclaration,
) -> None:
    """Let the contributor bind named roster fields without changing the archive."""
    try:
        await register_launcher_inputs(session, storage, principal, task_id, body)
    except TaskTreeNotFound as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
        ) from exc
    except TaskTreeUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail=str(exc)
        ) from exc


@router.post(
    "/{task_id}/trust",
    response_model=TrustRead,
    summary="Record the author's local gate scores for a private version",
)
async def create_trust(
    principal: CurrentUser,
    session: DbSession,
    storage: Storage,
    task_id: UUID,
    body: TrustCreate,
) -> TrustRead:
    """Record a trust receipt holding this exact version's local nop and oracle scores.

    Author-only, for a private, shared or collaborative version whose server and local
    gates passed; running it never needs the receipt. A refusal is a 409 naming why.
    """
    task = await _own_task(session, principal, task_id)
    try:
        trust = await trust_task(session, storage, task, principal, body.evidence)
    except TrustRefused as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail=str(exc)
        ) from exc
    return TrustRead.model_validate(trust)


@router.get(
    "/{task_id}/shares",
    response_model=Page[ShareRead],
    summary="Who this task is shared with",
)
async def list_shares(
    principal: CurrentUser,
    session: DbSession,
    settings: ApiConfig,
    task_id: UUID,
    limit: Annotated[int, Query(ge=1)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> Page[ShareRead]:
    """The grant list, author-only.

    Author-only rather than visible-to-collaborators: who else you shared your
    draft with is not something a collaborator is entitled to enumerate.
    """
    task = await _own_task(session, principal, task_id)
    if task.contributor_id != principal.user_id and not principal.is_admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="only the author may see who a task version is shared with",
        )

    limit = min(limit, settings.max_page_size)
    where = TaskShare.task_id == task_id
    total = await session.scalar(
        sa.select(sa.func.count()).select_from(TaskShare).where(where)
    )
    rows = await session.scalars(
        sa.select(TaskShare)
        .where(where)
        .order_by(TaskShare.granted_at.desc(), TaskShare.user_id.asc())
        .limit(limit)
        .offset(offset)
    )
    return Page(
        items=[ShareRead.model_validate(row) for row in rows],
        total=total or 0,
        limit=limit,
        offset=offset,
    )


@router.post(
    "/{task_id}/shares",
    response_model=ShareRead,
    status_code=status.HTTP_201_CREATED,
    summary="Share a task version with one user",
)
async def create_share(
    principal: CurrentUser,
    session: DbSession,
    task_id: UUID,
    body: ShareCreate,
) -> ShareRead:
    """Grant read (or, with `can_edit`, write) access to one named user.

    The grant does not move the task's visibility for you. That stays an
    explicit act, because a share row that silently published a private draft
    would be precisely the accident D17 exists to prevent -- and because the
    ladder rung is what the *predicate* reads, so a grant without it is
    inert and visibly so.
    """
    task = await _own_task(session, principal, task_id)
    try:
        share = await grant_share(
            session, task, principal, body.user_id, can_edit=body.can_edit
        )
    except VisibilityForbidden as exc:
        raise _forbidden(exc) from exc
    except IntegrityError as exc:
        # The only integrity failure reachable here is an unknown user_id.
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"no user {body.user_id!r} to share with",
        ) from exc
    return ShareRead.model_validate(share)


@router.delete(
    "/{task_id}/shares/{user_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Revoke a share",
)
async def delete_share(
    principal: CurrentUser,
    session: DbSession,
    task_id: UUID,
    user_id: str,
) -> None:
    task = await _own_task(session, principal, task_id)
    try:
        removed = await revoke_share(session, task, principal, user_id)
    except VisibilityForbidden as exc:
        raise _forbidden(exc) from exc
    if not removed:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"task {task_id} is not shared with {user_id!r}",
        )
