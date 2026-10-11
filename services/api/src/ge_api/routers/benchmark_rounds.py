"""A custom benchmark's rounds side by side, and Run again for any run group."""

from __future__ import annotations

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Query, status

from ge_api.deps import (
    ApiConfig,
    CoreServices,
    CurrentUser,
    DbSession,
    HarnessRegistry,
    ImageLivenessDep,
    ImagePublisher,
    ModelCatalogs,
)
from ge_api.routers.custom_benchmarks import http_error

# Reviewed: a route reusing a peer router's submit flow is how this API shares one
# (rounds.py, forks.py, tasks.py do); a rerun must submit exactly as a launch does.
from ge_api.routers.run_groups import http_refusals, submit_comparison, submit_group
from ge_api.schemas import BenchmarkRoundsRead, RunGroupRead, RunGroupRerunRequest
from ge_api.services.benchmark_rounds import MAX_ROUNDS, benchmark_rounds
from ge_api.services.custom_benchmarks import CustomBenchmarkNotFound
from ge_api.services.run_group_reruns import (
    ComparisonRerun,
    RerunReplay,
    rerun_request,
)
from ge_api.services.run_groups import read_run_group

router = APIRouter(tags=["run-groups"])


@router.get(
    "/custom-benchmarks/{benchmark_id}/rounds",
    response_model=BenchmarkRoundsRead,
    responses={
        404: {"description": "No custom benchmark with this id the caller owns"}
    },
    tags=["custom-benchmarks"],
    summary="A custom benchmark's runs side by side, one column per config",
)
async def read_benchmark_rounds(
    benchmark_id: UUID,
    principal: CurrentUser,
    session: DbSession,
    limit: Annotated[int, Query(ge=1, le=MAX_ROUNDS)] = MAX_ROUNDS,
) -> BenchmarkRoundsRead:
    """The newest run groups over the benchmark, each task's mean reward per config."""
    try:
        return await benchmark_rounds(session, principal, benchmark_id, limit=limit)
    except CustomBenchmarkNotFound as exc:
        raise http_error(exc) from exc


@router.post(
    "/run-groups/{group_id}/rerun",
    response_model=RunGroupRead,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Run a group's launch again over its source's current tasks",
)
async def rerun_run_group(
    group_id: UUID,
    principal: CurrentUser,
    session: DbSession,
    services: CoreServices,
    settings: ApiConfig,
    catalogs: ModelCatalogs,
    harness_registry: HarnessRegistry,
    body: RunGroupRerunRequest,
    image_publisher: ImagePublisher,
    image_liveness: ImageLivenessDep,
) -> RunGroupRead:
    """A new group from the stored launch over its source's current tasks; a comparison
    sibling reruns the whole comparison, linked again, and answers with its new self."""
    with http_refusals():
        submit = await rerun_request(session, group_id, principal, body.idempotency_key)
        if isinstance(submit, RerunReplay):
            return await read_run_group(session, submit.group_id, principal)
        if isinstance(submit, ComparisonRerun):
            compared = await submit_comparison(
                principal,
                session,
                services,
                settings,
                catalogs,
                harness_registry,
                submit.request,
                image_publisher,
                image_liveness,
            )
            return compared.groups[submit.position]
        return await submit_group(
            principal,
            session,
            services,
            settings,
            catalogs,
            harness_registry,
            submit,
            image_publisher,
            image_liveness,
        )
