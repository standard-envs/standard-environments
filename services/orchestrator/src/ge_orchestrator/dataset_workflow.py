"""Deterministic orchestration for one registered dataset publication."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any, Literal

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import (
    ActivityError,
    ApplicationError,
    is_cancelled_exception,
)

_ACTIVITY_TIMEOUT = timedelta(hours=24)
_FINALIZER_TIMEOUT = timedelta(seconds=30)
_RETRY_POLICY = RetryPolicy(
    initial_interval=timedelta(seconds=2),
    backoff_coefficient=2.0,
    maximum_interval=timedelta(minutes=2),
    maximum_attempts=5,
)


@dataclass(frozen=True)
class DatasetWorkflowInput:
    run_id: str
    definition_id: str
    definition: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class DatasetCancellationInput:
    run_id: str


@dataclass(frozen=True)
class DatasetFailureInput:
    run_id: str
    definition_id: str
    error_code: str


@dataclass(frozen=True)
class CurationResult:
    manifest_digest: str
    task_total: int
    failure_total: int


@dataclass(frozen=True)
class PublishResult:
    status: Literal["accepted", "duplicate"]
    dataset_id: str


@dataclass(frozen=True)
class DatasetWorkflowResult:
    status: Literal["succeeded"]
    manifest_digest: str
    task_total: int
    dataset_id: str


async def _activity(name: str, request: object, result_type: type):
    return await workflow.execute_activity(
        name,
        request,
        start_to_close_timeout=_ACTIVITY_TIMEOUT,
        retry_policy=_RETRY_POLICY,
        result_type=result_type,
    )


async def _finalize_cancel(request: DatasetWorkflowInput) -> None:
    await workflow.execute_activity(
        "dataset_mark_cancelled",
        DatasetCancellationInput(run_id=request.run_id),
        start_to_close_timeout=_FINALIZER_TIMEOUT,
        retry_policy=_RETRY_POLICY,
        result_type=type(None),
    )


@workflow.defn
class DatasetPublishWorkflow:
    @workflow.run
    async def run(self, request: DatasetWorkflowInput) -> DatasetWorkflowResult:
        try:
            inventory_total = await _activity("dataset_prepare", request, int)
            converted_total = await _activity("dataset_convert", request, int)
            curated = await _activity("dataset_curate", request, CurationResult)
            if (
                curated.failure_total != 0
                or curated.task_total != inventory_total
                or converted_total != inventory_total
            ):
                await _activity(
                    "dataset_mark_failed",
                    DatasetFailureInput(
                        run_id=request.run_id,
                        definition_id=request.definition_id,
                        error_code="curation_incomplete",
                    ),
                    type(None),
                )
                raise ApplicationError(
                    "curation_incomplete",
                    non_retryable=True,
                    type="curation_incomplete",
                )
            published = await _activity("dataset_publish", request, PublishResult)
            await _activity("dataset_verify", request, type(None))
            await _activity("dataset_replay", request, type(None))
            await _activity("dataset_cleanup", request, type(None))
            return DatasetWorkflowResult(
                status="succeeded",
                manifest_digest=curated.manifest_digest,
                task_total=curated.task_total,
                dataset_id=published.dataset_id,
            )
        except asyncio.CancelledError:
            await _finalize_cancel(request)
            raise
        except ActivityError as exc:
            if is_cancelled_exception(exc):
                await _finalize_cancel(request)
                raise
            cause = exc.cause
            error_code = (
                cause.type
                if isinstance(cause, ApplicationError) and cause.type
                else "pipeline_activity_failed"
            )
            await _activity(
                "dataset_mark_failed",
                DatasetFailureInput(
                    run_id=request.run_id,
                    definition_id=request.definition_id,
                    error_code=error_code,
                ),
                type(None),
            )
            raise


__all__ = [
    "CurationResult",
    "DatasetCancellationInput",
    "DatasetFailureInput",
    "DatasetPublishWorkflow",
    "DatasetWorkflowInput",
    "DatasetWorkflowResult",
    "PublishResult",
]
