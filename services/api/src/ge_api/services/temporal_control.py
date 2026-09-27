"""Thin Temporal client adapter used by the HTTP control plane."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from pathlib import Path
from typing import NamedTuple
from uuid import UUID

from temporalio.client import Client, WorkflowExecutionStatus, WorkflowFailureError
from temporalio.exceptions import ApplicationError, WorkflowAlreadyStartedError
from temporalio.service import TLSConfig

from ge_api.services.dataset_images import CONNECTIVITY_ERRORS
from ge_core.config import TemporalSettings
from ge_core.dataset_pipeline import DatasetPipelineDefinition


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


#: The singleton `JobDispatcherWorkflow` in `ge_worker`.
JOB_DISPATCHER_WORKFLOW_ID = "job-dispatcher"


def images_workflow_id(dataset: str, *, force: bool = False) -> str:
    """Mode is a path segment, so no dataset name can alias the other mode."""
    return f"dataset-images/{'force' if force else 'plain'}/{dataset}"


async def connect_temporal(settings: TemporalSettings, *, lazy: bool = False) -> Client:
    """Every process's Temporal client, presenting its certificate when TLS is set."""
    tls: TLSConfig | bool = False
    if settings.tls_ca_file or settings.tls_cert_file:
        tls = TLSConfig(
            server_root_ca_cert=_read(settings.tls_ca_file),
            domain=settings.tls_server_name,
            client_cert=_read(settings.tls_cert_file),
            client_private_key=_read(settings.tls_key_file),
        )
    return await Client.connect(
        settings.endpoint, namespace=settings.namespace, tls=tls, lazy=lazy
    )


def _read(path: Path | None) -> bytes | None:
    return path.read_bytes() if path else None


class TemporalDatasetWorkflowClient:
    def __init__(
        self, settings: TemporalSettings, *, client: Client | None = None
    ) -> None:
        self._settings = settings
        self._connected = client
        self._connecting: asyncio.Task[Client] | None = None
        self._connect_lock = asyncio.Lock()

    async def _connect(self) -> Client:
        candidate = await connect_temporal(self._settings, lazy=True)
        healthy = await candidate.service_client.check_health(
            timeout=timedelta(seconds=3)
        )
        if not healthy:
            raise ConnectionError(
                f"Temporal at {self._settings.endpoint} failed its health check"
            )
        self._connected = candidate
        return candidate

    def _connection_finished(self, task: asyncio.Task[Client]) -> None:
        if self._connecting is task:
            self._connecting = None
        if not task.cancelled():
            task.exception()

    async def _client(self) -> Client:
        if self._connected is not None:
            return self._connected
        async with self._connect_lock:
            if self._connected is not None:
                return self._connected
            if self._connecting is None:
                self._connecting = asyncio.create_task(self._connect())
                self._connecting.add_done_callback(self._connection_finished)
            connecting = self._connecting
        return await asyncio.shield(connecting)

    async def start(
        self,
        *,
        run_id: UUID,
        definition_id: UUID,
        definition: DatasetPipelineDefinition,
    ) -> str:
        workflow_id = f"dataset-publish-{run_id}"
        client = await self._client()
        await client.start_workflow(
            "DatasetPublishWorkflow",
            {
                "run_id": str(run_id),
                "definition_id": str(definition_id),
                "definition": definition.model_dump(mode="json"),
                "auto_publish_images": self._settings.dataset_auto_publish_images,
                "taxonomy_task_budget": definition.task_count,
            },
            id=workflow_id,
            task_queue=self._settings.dataset_task_queue,
        )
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
        try:
            await handle.result()
        except WorkflowFailureError as exc:
            root = _classified_cause(exc)
            if not isinstance(root, ApplicationError):
                return ImagesPublishStatus(done=True, failed=True, error=str(root))
            return ImagesPublishStatus(
                done=True,
                failed=True,
                error=f"{root.type}: {root.message}" if root.type else root.message,
                retryable=root.type in CONNECTIVITY_ERRORS and not root.non_retryable,
            )
        except Exception as exc:  # noqa: BLE001 -- any other terminal state fails closed
            return ImagesPublishStatus(
                done=True, failed=True, error=f"{type(exc).__name__}: {exc}"
            )
        return ImagesPublishStatus(done=True, failed=False, error=None)

    async def cancel(self, *, workflow_id: str) -> None:
        client = await self._client()
        await client.get_workflow_handle(workflow_id).cancel()

    async def wake_dispatcher(self) -> None:
        """Ask the job dispatcher for a pass now (a row was added or changed)."""
        client = await self._client()
        await client.get_workflow_handle(JOB_DISPATCHER_WORKFLOW_ID).signal("wake")


__all__ = [
    "JOB_DISPATCHER_WORKFLOW_ID",
    "ImagesPublishStatus",
    "StartedImages",
    "TemporalDatasetWorkflowClient",
    "images_workflow_id",
]
