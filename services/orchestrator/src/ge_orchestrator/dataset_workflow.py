"""Deterministic orchestration for one registered dataset publication."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field, replace
from datetime import timedelta
from typing import Any, Literal

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import (
    ActivityError,
    ApplicationError,
    WorkflowAlreadyStartedError,
    is_cancelled_exception,
)
from temporalio.workflow import ParentClosePolicy

with workflow.unsafe.imports_passed_through():
    from ge_api.services import dataset_queue

_ACTIVITY_TIMEOUT = timedelta(hours=24)
#: Activities beat every 30 s, so five minutes rides out a stalled loop yet
#: sends a dead attempt back to a live worker within minutes, not 24 hours.
_HEARTBEAT_TIMEOUT = timedelta(minutes=5)
_FINALIZER_TIMEOUT = timedelta(seconds=30)
#: Temporal counts a worker-shutdown failure as an attempt and cannot exclude it, so
#: the ceiling is high enough for a day of releases to land mid-publish.
_RETRY_POLICY = RetryPolicy(
    initial_interval=timedelta(seconds=2),
    backoff_coefficient=2.0,
    maximum_interval=timedelta(minutes=2),
    maximum_attempts=20,
)
#: A 30 s finalizer is not cut by a release the way a long publish is.
_FINALIZER_RETRY_POLICY = replace(_RETRY_POLICY, maximum_attempts=5)
#: Each classify retry asks the paid taxonomy model again, so it keeps main's ceiling.
_PAID_MODEL_RETRY_POLICY = replace(_RETRY_POLICY, maximum_attempts=5)


@dataclass(frozen=True)
class DatasetWorkflowInput:
    run_id: str
    definition_id: str
    definition: dict[str, Any] = field(default_factory=dict)
    # Frozen in Temporal history at dispatch. None supports replay of histories
    # created before controlled taxonomy, and fails closed before classification.
    taxonomy_task_budget: int | None = None
    # Off by default: the auto image build runs a dataset's build.sh on the
    # build host, so it stays explicit until isolated workers land (ticket 175).
    auto_publish_images: bool = False


@dataclass(frozen=True)
class DatasetCancellationInput:
    run_id: str


@dataclass(frozen=True)
class DatasetFailureInput:
    run_id: str
    definition_id: str
    error_code: str
    error_detail: str | None = None


@dataclass(frozen=True)
class CurationResult:
    manifest_digest: str
    task_total: int
    failure_total: int


@dataclass(frozen=True)
class ClassificationResult:
    report_digest: str
    task_total: int
    # Tasks published on a flagged low-confidence best guess.
    unresolved_total: int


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


async def _activity(
    name: str,
    request: object,
    result_type: type,
    retry_policy: RetryPolicy = _RETRY_POLICY,
):
    """Run one pipeline activity under the 24 h deadline, heartbeat and retry policy."""
    return await workflow.execute_activity(
        name,
        request,
        start_to_close_timeout=_ACTIVITY_TIMEOUT,
        heartbeat_timeout=_HEARTBEAT_TIMEOUT,
        retry_policy=retry_policy,
        result_type=result_type,
    )


async def _finalize_cancel(request: DatasetWorkflowInput) -> None:
    """Mark the run cancelled, under the short finalizer retry policy."""
    await workflow.execute_activity(
        "dataset_mark_cancelled",
        DatasetCancellationInput(run_id=request.run_id),
        start_to_close_timeout=_FINALIZER_TIMEOUT,
        retry_policy=_FINALIZER_RETRY_POLICY,
        result_type=type(None),
    )


async def _start_image_publish(request: DatasetWorkflowInput) -> None:
    """Publish the dataset's images as soon as it lands, so a first run never
    bounces on a local-only image (166). Detached: a cold build can take an hour."""
    # Versioned so a pre-patch history that already recorded the child start
    # still replays it; the gate applies to new executions only (175).
    if workflow.patched("dataset-auto-image-publish-gate") and (
        not request.auto_publish_images
    ):
        return
    dataset = request.definition.get("catalog_dataset_id")
    if not isinstance(dataset, str) or not dataset:
        return
    try:
        await workflow.start_child_workflow(
            "DatasetImagesWorkflow",
            {"dataset": dataset, "force": False},
            id=f"dataset-images/plain/{dataset}",
            task_queue=workflow.info().task_queue,
            parent_close_policy=ParentClosePolicy.ABANDON,
        )
    except WorkflowAlreadyStartedError:
        return


@dataclass(frozen=True)
class CatalogSyncResult:
    active: int
    blocked: int
    catalog_digest: str


@workflow.defn
class CatalogSyncWorkflow:
    """Reads the catalog where the dataset worker runs; one attempt per click."""

    @workflow.run
    async def run(self) -> CatalogSyncResult:
        return await workflow.execute_activity(
            "dataset_catalog_sync",
            start_to_close_timeout=dataset_queue.CATALOG_SYNC_ACTIVITY_TIMEOUT,
            retry_policy=RetryPolicy(maximum_attempts=1),
            result_type=CatalogSyncResult,
        )


@workflow.defn
class DatasetPublishWorkflow:
    @workflow.run
    async def run(self, request: DatasetWorkflowInput) -> DatasetWorkflowResult:
        """Run the stages in order; a failure or a cancel finalizes the run row."""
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
                    _FINALIZER_RETRY_POLICY,
                )
                raise ApplicationError(
                    "curation_incomplete",
                    non_retryable=True,
                    type="curation_incomplete",
                )
            if workflow.patched("dataset-controlled-taxonomy-v1"):
                classified = await _activity(
                    "dataset_classify",
                    request,
                    ClassificationResult,
                    _PAID_MODEL_RETRY_POLICY,
                )
                if classified.task_total != curated.task_total:
                    await _activity(
                        "dataset_mark_failed",
                        DatasetFailureInput(
                            run_id=request.run_id,
                            definition_id=request.definition_id,
                            error_code="taxonomy_classification_incomplete",
                        ),
                        type(None),
                        _FINALIZER_RETRY_POLICY,
                    )
                    raise ApplicationError(
                        "taxonomy_classification_incomplete",
                        non_retryable=True,
                        type="taxonomy_classification_incomplete",
                    )
            published = await _activity("dataset_publish", request, PublishResult)
            await _activity("dataset_verify", request, type(None))
            await _start_image_publish(request)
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
            # A message that only repeats the code carries no detail to keep.
            detail = (
                cause.message
                if isinstance(cause, ApplicationError) and cause.message != error_code
                else None
            )
            await _activity(
                "dataset_mark_failed",
                DatasetFailureInput(
                    run_id=request.run_id,
                    definition_id=request.definition_id,
                    error_code=error_code,
                    error_detail=detail,
                ),
                type(None),
                _FINALIZER_RETRY_POLICY,
            )
            raise


__all__ = [
    "CatalogSyncResult",
    "CatalogSyncWorkflow",
    "ClassificationResult",
    "CurationResult",
    "DatasetCancellationInput",
    "DatasetFailureInput",
    "DatasetPublishWorkflow",
    "DatasetWorkflowInput",
    "DatasetWorkflowResult",
    "PublishResult",
]
