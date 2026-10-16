"""One-step forks: a private, runnable copy of each execution-authorized task, at once.
No draft, gate or review sits in between; review is for publication."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, status

from ge_api.deps import Contributor, DbSession, Storage

# Reviewed (2026-09-30): routers share HTTP helpers directly, as studio_control
# imports from endpoints and tasks from authoring; both routes answer a benchmark
# the same way, so the mapping lives once, with the benchmark router.
from ge_api.routers.custom_benchmarks import (
    benchmark_fields,
    benchmark_read,
    http_error,
)
from ge_api.schemas import ForkRequest, ForkResult
from ge_api.services.custom_benchmarks import (
    CustomBenchmarkConflict,
    CustomBenchmarkInvalid,
    CustomBenchmarkNotFound,
    owned_detail,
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
        forks=await task_reads(session, batch.forks),
        benchmark=(
            benchmark_read(
                detail.benchmark,
                detail.task_count,
                principal,
                edit_granted=detail.edit_granted,
            )
            if detail is not None
            else None
        ),
    )
