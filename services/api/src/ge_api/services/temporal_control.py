"""Thin Temporal client adapter used by the HTTP control plane."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from contextlib import suppress
from datetime import datetime
from typing import TYPE_CHECKING, Any, NamedTuple, cast
from uuid import UUID, uuid4

from temporalio.client import WorkflowExecutionStatus, WorkflowFailureError
from temporalio.common import WorkflowIDConflictPolicy, WorkflowIDReusePolicy
from temporalio.exceptions import ApplicationError, WorkflowAlreadyStartedError
from temporalio.service import RPCError, RPCStatusCode

from ge_api.services import dataset_queue
from ge_api.services.dataset_catalog import (
    CATALOG_CHECKOUT_REFUSED,
    CatalogCheckoutRefused,
)
from ge_api.services.dataset_images import CONNECTIVITY_ERRORS, ImagePublishError
from ge_api.services.dataset_pipelines import (
    PipelineWorkflowClosed,
    PipelineWorkflowDispatchFailed,
    PipelineWorkflowMissing,
    PipelineWorkflowRefused,
    SyncedCatalog,
)
from ge_api.temporal_client import RunnerPublicationClient
from ge_core.config import Settings, TemporalSettings
from ge_core.dataset_pipeline import DatasetPipelineDefinition
from ge_core.ports.gateway_cleanup import CleanupVersion
from ge_core.runner_images import (
    RUNNER_PREPARATION_DEADLINE,
    RunnerImageRequest,
    publication_from,
)
from ge_core.runner_publications import (
    public_key,
    publication_authority,
    verify_publication,
)

if TYPE_CHECKING:
    from ge_core.adapters.factory import Services


class StartedImages(NamedTuple):
    """The images workflow started (or found running) and the exact run to await,
    so `--wait` cannot follow a later reuse of the same workflow id (PR 230)."""

    workflow_id: str
    run_id: str | None


class ImagesPublishStatus(NamedTuple):
    """One non-blocking look at a started images publish (422)."""

    done: bool
    failed: bool
    error: str | None
    #: 458: an outage (`CONNECTIVITY_ERRORS`) the activity did not mark non-retryable.
    retryable: bool = False
    #: When a failed run closed, so a job can tell a failure from before it existed.
    closed_at: datetime | None = None
    #: When a finished run started; it may have inventoried before a later job's images.
    started_at: datetime | None = None


def _classified_cause(exc: BaseException) -> BaseException:
    """The first `ApplicationError` under Temporal's "Activity task failed" wrappers:
    the activity's own. Below it sits a synthetic copy of the Python cause."""
    seen: set[int] = set()
    cause: BaseException | None = exc
    last = exc
    while cause is not None and id(cause) not in seen:
        if isinstance(cause, ApplicationError):
            return cause
        seen.add(id(cause))
        last, cause = cause, cause.__cause__
    return last


#: One catalog sync at a time: a second click joins the running one.
CATALOG_SYNC_WORKFLOW_ID = "dataset-catalog-sync"
#: Answers to a start that Temporal gave on the request itself: it took nothing.
_REFUSED_START = frozenset(
    {
        RPCStatusCode.INVALID_ARGUMENT,
        RPCStatusCode.NOT_FOUND,
        RPCStatusCode.PERMISSION_DENIED,
    }
)
WAKE_WORKFLOW_DEADLINE_SECONDS = 10.0
logger = logging.getLogger(__name__)


def images_workflow_id(dataset: str, *, force: bool = False) -> str:
    """Mode is a path segment, so no dataset name can alias the other mode."""
    return f"dataset-images/{'force' if force else 'plain'}/{dataset}"


class TemporalDatasetWorkflowClient(RunnerPublicationClient):
    """Dataset and runner workflows over one lazily connected client."""

    async def start(
        self,
        *,
        run_id: UUID,
        definition_id: UUID,
        definition: DatasetPipelineDefinition,
        resume: dict[str, str | int] | None = None,
    ) -> str:
        """Start the run's one execution or attach to it; a closed one is never rerun
        (`PipelineWorkflowClosed`), and a refusal raises `PipelineWorkflowRefused`."""
        workflow_id = f"dataset-publish-{run_id}"
        client = await self._client()
        try:
            await client.start_workflow(
                "DatasetPublishWorkflow",
                {
                    "run_id": str(run_id),
                    "definition_id": str(definition_id),
                    "definition": definition.model_dump(mode="json"),
                    "auto_publish_images": self._settings.dataset_auto_publish_images,
                    "taxonomy_task_budget": definition.task_count,
                    **({"resume": resume} if resume is not None else {}),
                },
                id=workflow_id,
                task_queue=self._settings.dataset_task_queue,
                id_reuse_policy=WorkflowIDReusePolicy.REJECT_DUPLICATE,
                id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
            )
        except WorkflowAlreadyStartedError as exc:
            raise PipelineWorkflowClosed(workflow_id) from exc
        except RPCError as exc:
            # Shown-invalid finding: the SDK's retry of an accepted start attaches
            # (USE_EXISTING); a refusal there needs authz or the namespace to change
            # between attempts, and the failed row still stops that execution.
            if exc.status in _REFUSED_START:
                raise PipelineWorkflowRefused(str(exc)) from exc
            raise
        return workflow_id

    async def start_images(self, dataset: str, *, force: bool = False) -> StartedImages:
        workflow_id = images_workflow_id(dataset, force=force)
        client = await self._client()
        try:
            handle = await client.start_workflow(
                "DatasetImagesWorkflow",
                {"dataset": dataset, "force": force},
                id=workflow_id,
                task_queue=self._settings.dataset_task_queue,
            )
        except WorkflowAlreadyStartedError as exc:
            return StartedImages(workflow_id, exc.run_id)  # await the run already going
        return StartedImages(workflow_id, handle.result_run_id)

    async def start_runner_image(self, request: RunnerImageRequest) -> StartedImages:
        """Join a running build under the configured external signing authority."""
        if request.authority != publication_authority(public_key()):
            raise ValueError(
                "runner publication configuration: request authority differs"
            )
        client = await self._client()
        try:
            handle = await client.start_workflow(
                "RunnerImageWorkflow",
                request,
                id=request.workflow_id,
                task_queue=self._settings.runner_image_task_queue,
                execution_timeout=RUNNER_PREPARATION_DEADLINE,
                id_reuse_policy=WorkflowIDReusePolicy.ALLOW_DUPLICATE,
            )
        except WorkflowAlreadyStartedError as exc:
            return StartedImages(request.workflow_id, exc.run_id)
        return StartedImages(request.workflow_id, handle.result_run_id)

    async def runner_image_result(
        self, workflow_id: str, run_id: str | None
    ) -> str | None:
        """Return the exact preparation run's signed digest without waiting."""
        key = public_key()
        if not workflow_id.startswith(f"runner-image/v2/{publication_authority(key)}/"):
            raise ValueError(
                "runner preparation returned no authenticated build receipt"
            )
        client = await self._client()
        handle = client.get_workflow_handle(workflow_id, run_id=run_id)
        if (await handle.describe()).status is WorkflowExecutionStatus.RUNNING:
            return None
        publication = publication_from(await handle.result())
        if (
            publication is None
            or not verify_publication(publication, key)
            or publication.request.workflow_id != workflow_id
        ):
            raise ValueError(
                "runner preparation returned no authenticated build receipt"
            )
        return publication.digest

    async def await_runner_image(self, workflow_id: str, run_id: str) -> str:
        """Block until that exact build run ends; its signed digest, or the build's
        `WorkflowFailureError`. Unreachable Temporal raises as itself."""
        key = public_key()
        if not workflow_id.startswith(f"runner-image/v2/{publication_authority(key)}/"):
            raise ValueError(
                "runner preparation returned no authenticated build receipt"
            )
        client = await self._client()
        result = await client.get_workflow_handle(workflow_id, run_id=run_id).result()
        publication = publication_from(result)
        if (
            publication is None
            or not verify_publication(publication, key)
            or publication.request.workflow_id != workflow_id
        ):
            raise ValueError(
                "runner preparation returned no authenticated build receipt"
            )
        return publication.digest

    async def await_images(
        self,
        workflow_id: str,
        *,
        run_id: str | None = None,
        timeout: float | None = None,
    ) -> None:
        """Block until the images workflow (already started) finishes (179). Bound to
        `run_id` so a later reuse of the same workflow id is not awaited (PR 230)."""
        client = await self._client()
        result = client.get_workflow_handle(workflow_id, run_id=run_id).result()
        await (asyncio.wait_for(result, timeout) if timeout is not None else result)

    async def poll_images(
        self, workflow_id: str, *, run_id: str | None = None
    ) -> ImagesPublishStatus:
        """One RPC, never a wait: a held job's worker tick polls this instead
        of blocking a claim on `await_images` (422)."""
        client = await self._client()
        handle = client.get_workflow_handle(workflow_id, run_id=run_id)
        description = await handle.describe()
        if description.status is WorkflowExecutionStatus.RUNNING:
            return ImagesPublishStatus(done=False, failed=False, error=None)
        closed_at = description.close_time
        try:
            await handle.result()
        except WorkflowFailureError as exc:
            root = _classified_cause(exc)
            if not isinstance(root, ApplicationError):
                return ImagesPublishStatus(
                    done=True, failed=True, error=str(root), closed_at=closed_at
                )
            return ImagesPublishStatus(
                done=True,
                failed=True,
                error=f"{root.type}: {root.message}" if root.type else root.message,
                retryable=root.type in CONNECTIVITY_ERRORS and not root.non_retryable,
                closed_at=closed_at,
            )
        except Exception as exc:  # noqa: BLE001 -- any other terminal state fails closed
            return ImagesPublishStatus(
                done=True,
                failed=True,
                error=f"{type(exc).__name__}: {exc}",
                closed_at=closed_at,
            )
        return ImagesPublishStatus(
            done=True, failed=False, error=None, started_at=description.start_time
        )

    async def cancel(self, *, workflow_id: str) -> None:
        """Ask Temporal to cancel; NOT_FOUND raises `PipelineWorkflowMissing`."""
        client = await self._client()
        try:
            await client.get_workflow_handle(workflow_id).cancel()
        except RPCError as exc:
            if exc.status == RPCStatusCode.NOT_FOUND:
                raise PipelineWorkflowMissing(workflow_id) from exc
            raise

    async def closed_status(self, *, workflow_id: str) -> str | None:
        """One describe of the execution: its close status in lower case, or None while
        it runs."""
        client = await self._client()
        status = (await client.get_workflow_handle(workflow_id).describe()).status
        if status is None or status is WorkflowExecutionStatus.RUNNING:
            return None
        return status.name.lower()

    async def wake_workflow(self, *, workflow_id: str) -> None:
        """Signal a deleted row's workflow; reconcile retries a failed wake."""
        # polling-allowed: retry TemporalDatasetWorkflowClient.wake_workflow bounded
        # transient RPC retries end at the one-shot deadline.
        retry_wait = 1.0
        try:
            async with asyncio.timeout(WAKE_WORKFLOW_DEADLINE_SECONDS):
                while True:
                    try:
                        client = await self._client()
                        await client.get_workflow_handle(workflow_id).signal("wake")
                        return
                    except RPCError as exc:
                        if exc.status == RPCStatusCode.NOT_FOUND:
                            return
                        if exc.status not in {
                            RPCStatusCode.ABORTED,
                            RPCStatusCode.DEADLINE_EXCEEDED,
                            RPCStatusCode.INTERNAL,
                            RPCStatusCode.RESOURCE_EXHAUSTED,
                            RPCStatusCode.UNAVAILABLE,
                        }:
                            logger.warning(
                                "Temporal workflow wake failed (status=%s); "
                                "reconcile will retry workflow_id=%s",
                                exc.status,
                                workflow_id,
                            )
                            return
                        await asyncio.sleep(retry_wait)
                        retry_wait *= 2
                    except (OSError, RuntimeError) as exc:
                        logger.warning(
                            "Temporal workflow wake could not connect (%s); "
                            "reconcile will retry workflow_id=%s",
                            type(exc).__name__,
                            workflow_id,
                        )
                        return
        except TimeoutError:
            logger.warning(
                "Temporal workflow wake exceeded its %.1fs deadline; "
                "reconcile will retry workflow_id=%s",
                WAKE_WORKFLOW_DEADLINE_SECONDS,
                workflow_id,
            )

    async def sync_catalog(self) -> SyncedCatalog:
        """The catalog is read where the dataset worker runs (beast), which also
        writes the definitions; the report comes back to the caller (D7)."""
        try:
            client = await self._client()
            report = await client.execute_workflow(
                "CatalogSyncWorkflow",
                id=CATALOG_SYNC_WORKFLOW_ID,
                id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
                task_queue=self._settings.dataset_task_queue,
                execution_timeout=dataset_queue.CATALOG_SYNC_TIMEOUT,
                result_type=dict,
            )
        except WorkflowFailureError as exc:
            root = _classified_cause(exc)
            if (
                isinstance(root, ApplicationError)
                and root.type == CATALOG_CHECKOUT_REFUSED
            ):
                code, detail = (*root.details, None)[:2]
                raise CatalogCheckoutRefused(str(code), detail) from exc
            raise PipelineWorkflowDispatchFailed(str(root)) from exc
        except (RPCError, OSError, RuntimeError) as exc:
            # OSError covers ConnectionError and an unreadable TLS file alike.
            raise PipelineWorkflowDispatchFailed(str(exc)) from exc
        return SyncedCatalog(
            active=int(report["active"]),
            blocked=int(report["blocked"]),
            catalog_digest=str(report["catalog_digest"]),
        )

    async def probe_liveness(self, references: set[str]) -> set[str]:
        """The references the registry lacks, probed by the dataset worker; no
        poller, a timeout or a registry error raises, and callers fail open."""
        try:
            client = await self._client()
            dead = await client.execute_workflow(
                "ImageLivenessWorkflow",
                {"references": sorted(references)},
                id=f"image-liveness-{uuid4()}",
                task_queue=self._settings.dataset_task_queue,
                execution_timeout=dataset_queue.IMAGE_LIVENESS_TIMEOUT,
                result_type=list,
            )
        except (WorkflowFailureError, RPCError, OSError, RuntimeError) as exc:
            detail = str(_classified_cause(exc))[:300]
            raise ImagePublishError("registry_unreachable", detail) from exc
        return {str(reference) for reference in dead}

    async def start_repo_import(self, import_id: UUID) -> None:
        """Start reading an import's task folders on the import queue; starting the
        same import twice joins the first run."""
        client = await self._client()
        with suppress(WorkflowAlreadyStartedError):
            await client.start_workflow(
                "RepoImportWorkflow",
                str(import_id),
                id=f"repo-import-{import_id}",
                task_queue=self._settings.import_task_queue,
            )

    async def start_repo_snapshot(self, source_id: UUID) -> None:
        """Refresh one source's stored snapshot on the import queue; a running
        refresh for the same source gets this event's ask for one more pass."""
        client = await self._client()
        await client.start_workflow(
            "RepoSnapshotWorkflow",
            str(source_id),
            id=f"repo-snapshot-{source_id}",
            task_queue=self._settings.import_task_queue,
            id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
            start_signal="ask",
        )

    async def start_analyze_rebuild(
        self, kind: str, owner_id: UUID, run_finished: bool = False
    ) -> None:
        """Start an owner's Analyze board rebuild, or signal the running one for one
        more pass; a run's last job says so, which skips what is left of the gap."""
        client = await self._client()
        await client.start_workflow(
            "AnalyzeBoardRebuildWorkflow",
            {"kind": kind, "owner_id": str(owner_id)},
            id=f"analyze-rebuild-{kind}-{owner_id}",
            task_queue=self._settings.control_task_queue,
            id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
            start_signal="ask",
            start_signal_args=[True] if run_finished else [],
        )

    async def start_mcp_catalog_sync(self) -> Any:
        """Start the MCP catalogue sync on the dataset worker; a running sync gets
        this event's ask for one more pass, and the caller does not wait for it."""
        client = await self._client()
        # Review finding shown invalid: the SDK drops positional arguments a no-arg
        # workflow cannot take (verified with a no-arg workflow and a non-empty dict).
        return await client.start_workflow(
            "McpCatalogSyncWorkflow",
            {},
            id="mcp-catalog-sync",
            task_queue=self._settings.dataset_task_queue,
            id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
            start_signal="ask",
        )

    async def start_catalog_search_build(self) -> None:
        """Start the one catalog search build, or ask the running one for one more."""
        client = await self._client()
        await client.start_workflow(
            "CatalogSearchIndexWorkflow",
            {},
            id=self._settings.catalog_search_workflow_id,
            task_queue=self._settings.control_task_queue,
            id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
            start_signal="ask",
        )

    async def start_search_v2_build(self) -> None:
        """Signal the deployment's Search v2 builder, starting it if idle."""
        client = await self._client()
        await client.start_workflow(
            "SearchV2IndexWorkflow",
            id=f"search-v2/{self._settings.catalog_search_workflow_id}",
            task_queue=self._settings.control_task_queue,
            id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
            start_signal="ask",
        )

    async def start_score_drain(self) -> None:
        """Start the score drain on its own queue, or signal the running one for one
        more pass, so any number of commits cost one drain and none is missed."""
        client = await self._client()
        await client.start_workflow(
            "ScoreDrainWorkflow",
            {},
            id=self._settings.score_drain_workflow_id,
            task_queue=self._settings.score_task_queue,
            id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
            start_signal="ask",
        )

    async def start_gateway_cleanup(
        self, versions: Sequence[CleanupVersion] = ()
    ) -> None:
        """Start the deployment's gateway cleanup, or signal the running one for one
        more pass, so any number of commits cost one pass and none is missed."""
        # `discard` only stores: a worker from before it ignores it, and a run that
        # worker left open replays the same on this one. `ask` starts the pass.
        # Review (a death between the two strands the refs) does not hold: the next ask
        # takes them, and each API and worker start asks.
        if versions:
            await self._signal_gateway_cleanup("discard", list(versions))
        await self._signal_gateway_cleanup("ask")

    async def _signal_gateway_cleanup(self, signal: str, *args: object) -> None:
        """Send the deployment's cleanup *signal*, starting it when none runs."""
        client = await self._client()
        await client.start_workflow(
            "GatewayCleanupWorkflow",
            {},
            id=self._settings.gateway_cleanup_workflow_id,
            task_queue=self._settings.control_task_queue,
            id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
            start_signal=signal,
            start_signal_args=args,
        )

    async def start_round_registry(self) -> None:
        """Start the deployment's round registry, or signal the running one for one
        more pass, so any number of marking commits cost one pass and none is missed."""
        client = await self._client()
        await client.start_workflow(
            "RoundRegistryWorkflow",
            {},
            id=self._settings.round_registry_workflow_id,
            task_queue=self._settings.control_task_queue,
            id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
            start_signal="ask",
        )


_CLIENTS: dict[str, TemporalDatasetWorkflowClient] = {}


def dataset_workflow_client(
    settings: TemporalSettings,
) -> TemporalDatasetWorkflowClient:
    """One lazily connected client per settings, for callers built per job."""
    return _CLIENTS.setdefault(
        settings.model_dump_json(), TemporalDatasetWorkflowClient(settings)
    )


def configure_runner_publications(services: Services) -> None:
    """Bind remote adoption to the deployment's existing trusted Temporal authority."""
    for runner in [
        services.runner,
        *services.runners.values(),
    ]:
        # VM adapters declare this capability as None; ordinary runners omit it.
        # False skips unsupported runners and preserves any supplied verifier.
        if getattr(runner, "publication_verifier", False) is None:
            cast(Any, runner).publication_verifier = runner_workflow_client(
                services.settings
            ).trusted_runner_publication


def runner_workflow_client(settings: Settings) -> TemporalDatasetWorkflowClient:
    """Runner requests and receipt checks can share production without sharing jobs."""
    # The opt-in connection uses trusted developer/operator credentials.
    # Its queue routes calls; the certificate retains production-wide authority.
    return dataset_workflow_client(
        settings.runner_publication.temporal or settings.temporal
    )


def build_attempt_is_ours(exc: BaseException) -> bool:
    """A build attempt that failed because of us (a timeout, or our worker, Temporal or
    a build host unreachable) restarts; one whose own steps failed does not."""
    root = _classified_cause(exc)
    if isinstance(root, ApplicationError):
        return root.type in CONNECTIVITY_ERRORS and not root.non_retryable
    return True


__all__ = [
    "CATALOG_SYNC_WORKFLOW_ID",
    "build_attempt_is_ours",
    "ImagesPublishStatus",
    "StartedImages",
    "TemporalDatasetWorkflowClient",
    "dataset_workflow_client",
    "images_workflow_id",
]
