"""Deterministic orchestration for one registered dataset publication."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from dataclasses import dataclass, field, replace
from datetime import timedelta
from typing import Any, Literal

from temporalio import workflow
from temporalio.common import RetryPolicy, WorkflowIDReusePolicy
from temporalio.exceptions import (
    ActivityError,
    ApplicationError,
    CancelledError,
    WorkflowAlreadyStartedError,
    is_cancelled_exception,
)
from temporalio.workflow import ParentClosePolicy

with workflow.unsafe.imports_passed_through():
    from ge_api.services import dataset_queue

_ACTIVITY_TIMEOUT = timedelta(hours=24)
# The long stages pulse while they run, so a dead worker's stage retries after this
# instead of at start-to-close (run 711463c3 held a 24 h timeout after a reboot).
_HEARTBEAT_TIMEOUT = timedelta(minutes=10)
PULSED_ACTIVITIES = frozenset(
    {
        "dataset_prepare",
        "dataset_cli_run_followup",
        "dataset_curate",
        "dataset_classify",
        "dataset_publish",
        "dataset_replay",
    }
)
_FINALIZER_TIMEOUT = timedelta(seconds=30)
# Matches ge-cli-run-followup.service TimeoutStartSec=2h; the activity timeout
# sits 5 m above so local killpg finishes before Temporal can schedule a retry.
CLI_RUN_FOLLOWUP_SUBPROCESS_TIMEOUT = timedelta(hours=2)
_CLI_RUN_FOLLOWUP_ACTIVITY_TIMEOUT = CLI_RUN_FOLLOWUP_SUBPROCESS_TIMEOUT + timedelta(
    minutes=5
)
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
    # Frozen in Temporal history at dispatch. None supports replay of histories
    # created before controlled taxonomy, and fails closed before classification.
    taxonomy_task_budget: int | None = None
    # Off by default: the auto image build runs a dataset's build.sh on the
    # build host, so it stays explicit until isolated workers land (ticket 175).
    auto_publish_images: bool = False
    resume: dict[str, str | int] | None = None


@dataclass(frozen=True)
class DatasetCancellationInput:
    run_id: str


@dataclass(frozen=True)
class DatasetFailureInput:
    run_id: str
    definition_id: str
    error_code: str
    error_detail: str | None = None
    retry_at: float | None = None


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


async def _activity(name: str, request: object, result_type: type):
    """Let a separate timer own a deferred upload after local attempts drain."""
    policy = _RETRY_POLICY
    if name == "dataset_publish" and workflow.patched("dataset-defer-upload-v1"):
        policy = replace(
            _RETRY_POLICY, non_retryable_error_types=["dataset_upload_deferred"]
        )
    return await workflow.execute_activity(
        name,
        request,
        start_to_close_timeout=_ACTIVITY_TIMEOUT,
        heartbeat_timeout=_HEARTBEAT_TIMEOUT if name in PULSED_ACTIVITIES else None,
        retry_policy=policy,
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


async def _start_followup_child(request: DatasetWorkflowInput) -> None:
    """Start the one follow-up child; a closed one can be started again."""
    await workflow.start_child_workflow(
        "DatasetCliRunFollowupWorkflow",
        request.run_id,
        id="dataset-cli-run-followup",
        task_queue=workflow.info().task_queue,
        parent_close_policy=ParentClosePolicy.ABANDON,
        id_reuse_policy=WorkflowIDReusePolicy.ALLOW_DUPLICATE,
    )


async def _start_cli_run_followup(request: DatasetWorkflowInput) -> None:
    """Start the follow-up import once publication has finished. A start that
    fails, or a child that fails, leaves the completed publication succeeded."""
    if not workflow.patched("dataset-cli-run-followup-v1"):
        return
    try:
        await _start_followup_child(request)
    except WorkflowAlreadyStartedError:
        await _ask_running_followup(request)
    except Exception as exc:
        workflow.logger.warning(
            "cli run follow-up did not start for %s: %s", request.run_id, exc
        )


async def _ask_running_followup(request: DatasetWorkflowInput) -> None:
    """Ask the open follow-up for another pass; start once more if it just closed."""
    try:
        await workflow.get_external_workflow_handle("dataset-cli-run-followup").signal(
            "ask"
        )
    except ApplicationError as exc:
        if exc.type != "ExternalWorkflowExecutionNotFound":
            workflow.logger.warning(
                "cli run follow-up ask failed for %s: %s", request.run_id, exc
            )
            return
        try:
            await _start_followup_child(request)
        except Exception as start_exc:
            workflow.logger.warning(
                "cli run follow-up did not start for %s: %s", request.run_id, start_exc
            )


async def _start_image_publish(request: DatasetWorkflowInput, dataset_id: str) -> None:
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
    child_id = (
        f"dataset-images/auto/{dataset_id}"
        if workflow.patched("dataset-auto-image-publish-revision")
        else f"dataset-images/plain/{dataset}"
    )
    try:
        await workflow.start_child_workflow(
            "DatasetImagesWorkflow",
            {"dataset": dataset, "force": False},
            id=child_id,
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
class McpCatalogSyncWorkflow:
    """Runs the MCP catalogue ingest on the dataset worker; one attempt per pass."""

    def __init__(self) -> None:
        """No event has asked for another pass yet."""
        self.asked = False

    @workflow.signal
    def ask(self) -> None:
        """Run the ingest again after this pass: the extract changed during it."""
        self.asked = True

    @workflow.run
    async def run(self) -> dict:
        """Run the ingest until no event asked for another pass; a failed pass still
        runs the pass an event asked for, and fails only if that pass fails too."""
        while True:
            self.asked = False
            try:
                tally = await workflow.execute_activity(
                    "mcp_catalog_sync",
                    start_to_close_timeout=dataset_queue.MCP_CATALOG_SYNC_ACTIVITY_TIMEOUT,
                    retry_policy=RetryPolicy(maximum_attempts=1),
                    result_type=dict,
                )
            except ActivityError:
                if not self.asked:
                    raise
                continue
            if not self.asked:
                return tally


@dataclass(frozen=True)
class DatasetRetry:
    """A one-shot timer bound to one failed run."""

    run_id: str
    retry_at: float


def _retry_delay(attempt: int) -> float:
    """Wait at least two minutes and spread later retries over up to an hour."""
    ceiling = min(3600, 120 * 2 ** min(5, attempt))
    return 120 + workflow.random().uniform(0, ceiling)


@workflow.defn
class DatasetRetryWorkflow:
    """Wait outside the deploy-protected publishing workflow and its worker."""

    @workflow.run
    async def run(self, request: DatasetRetry) -> None:
        """Temporal persists both the timer and the activity delivery."""
        delay = request.retry_at - workflow.now().timestamp()
        if delay > 0:
            await workflow.sleep(delay)
        await workflow.execute_activity(
            "dataset_resume_upload",
            request.run_id,
            start_to_close_timeout=timedelta(minutes=2),
            retry_policy=RetryPolicy(
                initial_interval=timedelta(seconds=5),
                maximum_interval=timedelta(minutes=5),
            ),
            result_type=type(None),
        )


@workflow.defn
class DatasetCliRunFollowupWorkflow:
    """Import retained runs after a publication has completed; one attempt a pass."""

    def __init__(self) -> None:
        """No publication has asked for another pass yet."""
        self.asked = False

    @workflow.signal
    def ask(self) -> None:
        """Run the import again after this pass: another publication finished."""
        self.asked = True

    @workflow.run
    async def run(self, run_id: str) -> None:
        """Run until no publication asked during a pass; a failed pass still runs
        the pass a publication asked for, and fails only if that pass fails too."""
        while True:
            self.asked = False
            try:
                await workflow.execute_activity(
                    "dataset_cli_run_followup",
                    run_id,
                    start_to_close_timeout=_CLI_RUN_FOLLOWUP_ACTIVITY_TIMEOUT,
                    heartbeat_timeout=_HEARTBEAT_TIMEOUT,
                    # Permanent script failures raise non_retryable ApplicationError
                    # and stop; worker shutdown and heartbeat loss stay retryable.
                    retry_policy=RetryPolicy(
                        initial_interval=timedelta(seconds=5),
                        maximum_interval=timedelta(minutes=5),
                    ),
                    result_type=type(None),
                )
            except ActivityError:
                if not self.asked:
                    raise
                continue
            if not self.asked:
                return


@workflow.defn
class DatasetPublishWorkflow:
    @workflow.run
    async def run(self, request: DatasetWorkflowInput) -> DatasetWorkflowResult:
        try:
            if workflow.patched(
                "dataset-stop-before-prepare"
            ) and await workflow.execute_activity(
                "dataset_stop_before_prepare",
                request,
                start_to_close_timeout=_FINALIZER_TIMEOUT,
                retry_policy=_RETRY_POLICY,
                result_type=bool,
            ):
                # A cancel or a finish reached the row first, so no stage runs.
                # The CancelledError is temporalio's; the asyncio handler skips it.
                await _finalize_cancel(request)
                raise CancelledError("cancel_requested")
            if request.resume is not None:
                curated = CurationResult(
                    manifest_digest=str(request.resume["manifest_digest"]),
                    task_total=int(request.resume["task_total"]),
                    failure_total=0,
                )
            else:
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
                if workflow.patched("dataset-controlled-taxonomy-v1"):
                    classified = await _activity(
                        "dataset_classify", request, ClassificationResult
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
                        )
                        raise ApplicationError(
                            "taxonomy_classification_incomplete",
                            non_retryable=True,
                            type="taxonomy_classification_incomplete",
                        )
            published = await _activity("dataset_publish", request, PublishResult)
            await _activity("dataset_verify", request, type(None))
            await _start_image_publish(request, published.dataset_id)
            await _activity("dataset_replay", request, type(None))
            await _activity("dataset_cleanup", request, type(None))
            await _start_cli_run_followup(request)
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
            retry_at = None
            if error_code == "dataset_upload_deferred" and workflow.patched(
                "dataset-defer-upload-v1"
            ):
                attempt = int((request.resume or {}).get("attempt", 0))
                # TestPrism 2026-12-21 exhausted retries during a multi-hour outage.
                retry_at = workflow.now().timestamp() + _retry_delay(attempt)
            await _activity(
                "dataset_mark_failed",
                DatasetFailureInput(
                    run_id=request.run_id,
                    definition_id=request.definition_id,
                    error_code=error_code,
                    error_detail=detail,
                    retry_at=retry_at,
                ),
                type(None),
            )
            if retry_at is not None:
                with suppress(WorkflowAlreadyStartedError):
                    await workflow.start_child_workflow(
                        DatasetRetryWorkflow.run,
                        DatasetRetry(request.run_id, retry_at),
                        id=f"dataset-retry-{request.run_id}",
                        parent_close_policy=ParentClosePolicy.ABANDON,
                        id_reuse_policy=WorkflowIDReusePolicy.REJECT_DUPLICATE,
                    )
            raise


__all__ = [
    "CLI_RUN_FOLLOWUP_SUBPROCESS_TIMEOUT",
    "CatalogSyncResult",
    "CatalogSyncWorkflow",
    "McpCatalogSyncWorkflow",
    "ClassificationResult",
    "CurationResult",
    "DatasetCancellationInput",
    "DatasetFailureInput",
    "DatasetCliRunFollowupWorkflow",
    "DatasetPublishWorkflow",
    "DatasetWorkflowInput",
    "DatasetWorkflowResult",
    "PublishResult",
]
