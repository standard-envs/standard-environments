"""One-step forks: a private, runnable copy of each execution-authorized task, at once.
No draft, gate or review sits in between; review is for publication."""

from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, HTTPException, status

from ge_api.deps import Admin, Contributor, DbSession, Storage

# Reviewed (2026-09-30): routers share HTTP helpers directly, as studio_control
# imports from endpoints and tasks from authoring; both routes answer a benchmark
# the same way, so the mapping lives once, with the benchmark router.
from ge_api.routers.custom_benchmarks import (
    benchmark_fields,
    benchmark_read,
    http_error,
)
from ge_api.schemas import ForkRequest, ForkResult, ForkRunReturnRead
from ge_api.services.custom_benchmarks import (
    CustomBenchmarkConflict,
    CustomBenchmarkInvalid,
    CustomBenchmarkNotFound,
    owned_detail,
)
from ge_api.services.fork_run_returns import (
    ForkRunReturnMissing,
    ForkRunReturnRefused,
    return_runs,
    undo_return,
)
from ge_api.services.forks import ForkRefused, ForkSourceMissing, fork_for_user
from ge_api.services.task_reads import task_reads

router = APIRouter(prefix="/forks", tags=["forks"])


@router.post(
    "",
    response_model=ForkResult,
    status_code=status.HTTP_201_CREATED,
    responses={
        404: {"description": "A task or the named benchmark is not visible"},
        409: {"description": "A fork or the benchmark change was refused"},
        422: {"description": "The new benchmark's fields are invalid"},
    },
    summary="Fork execution-authorized tasks into private copies",
)
async def create_forks(
    body: ForkRequest, principal: Contributor, session: DbSession, storage: Storage
) -> ForkResult:
    """Forks up to 50 execution-authorized tasks as private copies.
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


@router.post(
    "/{fork_task_id}/return-runs",
    response_model=ForkRunReturnRead,
    responses={
        404: {"description": "No task has this id"},
        422: {"description": "The task is not an unedited fork of a Library task"},
    },
    summary="Count an unedited fork's runs on its source benchmark (admins)",
)
async def return_fork_runs(
    fork_task_id: UUID, principal: Admin, session: DbSession
) -> ForkRunReturnRead:
    """Its runs join the source task's benchmarks, readable as any public task's are."""
    try:
        row = await return_runs(session, principal, fork_task_id)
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
    fork_task_id: UUID, _principal: Admin, session: DbSession
) -> None:
    """Undoes a return; a fork that was never returned changes nothing."""
    await undo_return(session, fork_task_id)
    await session.commit()
