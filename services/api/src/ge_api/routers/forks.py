"""One-step forks: a private, runnable copy of each execution-authorized task, at once.
No draft, gate or review sits in between; review is for publication."""

from __future__ import annotations

from typing import Any
from uuid import UUID

from fastapi import APIRouter, HTTPException, Response, status
from fastapi.responses import JSONResponse

from ge_api.deps import Admin, Contributor, CurrentUser, DbSession, FreshAdmin, Storage

# Reviewed (2026-09-30): routers share HTTP helpers directly, as studio_control
# imports from endpoints and tasks from authoring; both routes answer a benchmark
# the same way, so the mapping lives once, with the benchmark router.
from ge_api.routers.custom_benchmarks import (
    benchmark_fields,
    benchmark_read,
    http_error,
)
from ge_api.routers.follow_origin_http import (
    FOLLOW_ORIGIN_ERRORS,
    follow_origin_http_error,
    follow_origin_read,
)
from ge_api.schemas import (
    FollowOriginRead,
    FollowOriginWrite,
    ForkRequest,
    ForkResult,
    ForkRunReturnRead,
    ForkUpdateFileRead,
    ForkUpdatePlanRead,
    ForkUpdateRequest,
    TaskRead,
)
from ge_api.services.custom_benchmarks import (
    CustomBenchmarkConflict,
    CustomBenchmarkInvalid,
    CustomBenchmarkNotFound,
    owned_detail,
)
from ge_api.services.follow_origin import (
    FollowOriginForbidden,
    FollowOriginMissing,
    FollowOriginRefused,
    write_fork_follow_origin,
)
from ge_api.services.fork_run_returns import (
    ForkRunReturnMissing,
    ForkRunReturnRefused,
    return_runs,
    undo_return,
)
from ge_api.services.fork_updates import (
    ForkUpdateCurrent,
    ForkUpdateForbidden,
    ForkUpdateInvalid,
    ForkUpdateMissing,
    ForkUpdateRefused,
    apply_update,
    plan_update,
)
from ge_api.services.forks import ForkRefused, ForkSourceMissing, fork_for_user
from ge_api.services.task_reads import task_read, task_reads
from ge_core.ports.meter import SpendRefused

router = APIRouter(prefix="/forks", tags=["forks"])

_UPDATE_ERRORS: dict[int | str, dict[str, Any]] = {
    403: {"description": "Only the fork's owner updates it"},
    404: {"description": "No task the caller can open has this id"},
    409: {"description": "The task has no update now, or this one cannot land"},
}


def _update_error(exc: Exception) -> HTTPException:
    """The status each refusal of a fork update answers with."""
    code = {
        ForkUpdateMissing: status.HTTP_404_NOT_FOUND,
        ForkUpdateForbidden: status.HTTP_403_FORBIDDEN,
        ForkUpdateInvalid: status.HTTP_422_UNPROCESSABLE_CONTENT,
    }.get(type(exc), status.HTTP_409_CONFLICT)
    return HTTPException(code, detail=str(exc))


@router.post(
    "",
    response_model=ForkResult,
    status_code=status.HTTP_201_CREATED,
    responses={
        402: {"description": "The fork creation policy refused the request"},
        404: {"description": "A task or the named benchmark is not visible"},
        409: {"description": "A fork or the benchmark change was refused"},
        422: {"description": "The new benchmark's fields are invalid"},
    },
    summary="Fork runnable tasks or published forks into private copies",
)
async def create_forks(
    body: ForkRequest, principal: Contributor, session: DbSession, storage: Storage
) -> ForkResult:
    """Forks up to 50 runnable tasks or published forks as private copies.
    They may join an existing benchmark or a new one."""
    try:
        batch = await fork_for_user(
            session,
            storage,
            principal,
            body.task_ids,
            benchmark_id=body.benchmark_id,
            new_benchmark=(
                benchmark_fields(body.new_benchmark)
                if body.new_benchmark is not None
                else None
            ),
        )
        detail = (
            await owned_detail(session, principal, batch.benchmark.benchmark_id)
            if batch.benchmark is not None
            else None
        )
    except ForkSourceMissing as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except SpendRefused as exc:
        raise HTTPException(status.HTTP_402_PAYMENT_REQUIRED, detail=str(exc)) from exc
    except ForkRefused as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except (
        CustomBenchmarkNotFound,
        CustomBenchmarkInvalid,
        CustomBenchmarkConflict,
    ) as exc:
        raise http_error(exc) from exc
    await session.commit()
    return ForkResult(
        forks=await task_reads(session, batch.forks, principal=principal),
        benchmark=(benchmark_read(detail, principal) if detail is not None else None),
    )


@router.get(
    "/{fork_task_id}/update",
    response_model=ForkUpdatePlanRead,
    responses=_UPDATE_ERRORS,
    summary="Preview updating a fork to its origin's newer accepted version",
)
async def preview_fork_update(
    fork_task_id: UUID, principal: Contributor, session: DbSession, storage: Storage
) -> ForkUpdatePlanRead | JSONResponse:
    """Lists each file the update changes and who changed it; a conflict takes the
    origin's copy unless the owner keeps theirs."""
    try:
        plan = await plan_update(session, storage, principal, fork_task_id)
    except ForkUpdateCurrent as exc:
        return JSONResponse(
            status_code=status.HTTP_409_CONFLICT,
            content={"detail": str(exc), "code": "fork_up_to_date"},
        )
    except (
        ForkUpdateMissing,
        ForkUpdateForbidden,
        ForkUpdateRefused,
    ) as exc:
        raise _update_error(exc) from exc
    return ForkUpdatePlanRead(
        from_version=plan.base.version,
        to_version=plan.target.version,
        files=[
            ForkUpdateFileRead(path=path, source=source) for path, source in plan.files
        ],
    )


@router.post(
    "/{fork_task_id}/update",
    response_model=TaskRead,
    status_code=status.HTTP_201_CREATED,
    responses={
        **_UPDATE_ERRORS,
        200: {
            "model": TaskRead,
            "description": "The fork already held the update and now follows it",
        },
        422: {"description": "A kept file is not one both sides changed"},
    },
    summary="Update a fork to its origin's newer accepted version",
)
async def update_fork(
    fork_task_id: UUID,
    body: ForkUpdateRequest,
    principal: Contributor,
    session: DbSession,
    storage: Storage,
    response: Response,
) -> TaskRead:
    """Saves the fork's next version from the previewed origin version, moving its
    benchmarks; when the merge is the fork's own files it answers 200 with the fork."""
    try:
        task = await apply_update(
            session,
            storage,
            principal,
            fork_task_id,
            to_version=body.to_version,
            keep_fork=body.keep_fork,
        )
    except (
        ForkUpdateMissing,
        ForkUpdateForbidden,
        ForkUpdateRefused,
        ForkUpdateInvalid,
    ) as exc:
        raise _update_error(exc) from exc
    await session.commit()
    if task.task_id == fork_task_id:
        response.status_code = status.HTTP_200_OK
    return await task_read(session, task, principal=principal)


@router.post(
    "/{fork_task_id}/return-runs",
    response_model=ForkRunReturnRead,
    responses={
        404: {"description": "No task has this id"},
        422: {
            "description": (
                "The task is not an unedited fork of a Library task, "
                "or its images differ"
            )
        },
    },
    summary="Count an unedited fork's runs on its source benchmark (admins)",
)
# Review note (STA-100): POST is additive and reversible attribution, so only the
# destructive DELETE below takes `FreshAdmin` (approved STA-100 destructive scope).
async def return_fork_runs(
    fork_task_id: UUID, principal: Admin, session: DbSession, storage: Storage
) -> ForkRunReturnRead:
    """Its runs join the source task's benchmarks, readable as any public task's are."""
    try:
        row = await return_runs(session, principal, storage, fork_task_id)
    except ForkRunReturnMissing as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ForkRunReturnRefused as exc:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)
        ) from exc
    read = ForkRunReturnRead.model_validate(row)
    await session.commit()
    return read


@router.delete(
    "/{fork_task_id}/return-runs",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Stop counting a fork's runs on its source benchmark (admins)",
)
async def undo_fork_run_return(
    fork_task_id: UUID, _principal: FreshAdmin, session: DbSession
) -> None:
    """Undoes a return; a fork that was never returned changes nothing."""
    await undo_return(session, fork_task_id)
    await session.commit()


@router.put(
    "/{fork_task_id}/follow-origin",
    response_model=FollowOriginRead,
    responses=FOLLOW_ORIGIN_ERRORS,
    summary="Set or clear a fork's explicit follow-origin mode",
)
async def put_fork_follow_origin(
    fork_task_id: UUID,
    body: FollowOriginWrite,
    principal: CurrentUser,
    session: DbSession,
) -> FollowOriginRead:
    """Owner-only setting (`manual`, `auto`, or `null` to inherit); one conditional
    UPDATE, with no advisory lock and no SELECT FOR UPDATE."""
    try:
        state = await write_fork_follow_origin(
            session, principal, fork_task_id, body.follow_origin
        )
    except (
        FollowOriginMissing,
        FollowOriginForbidden,
        FollowOriginRefused,
    ) as exc:
        raise follow_origin_http_error(exc) from exc
    await session.commit()
    return follow_origin_read(state)
