"""Thin Temporal client adapter used by the HTTP control plane."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from datetime import timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple, cast
from uuid import UUID, uuid4

from temporalio.client import Client, WorkflowExecutionStatus, WorkflowFailureError
from temporalio.common import WorkflowIDConflictPolicy, WorkflowIDReusePolicy
from temporalio.exceptions import ApplicationError, WorkflowAlreadyStartedError
from temporalio.service import RPCError, TLSConfig

from ge_api.services import dataset_queue
from ge_api.services.dataset_catalog import (
    CATALOG_CHECKOUT_REFUSED,
    CatalogCheckoutRefused,
)
from ge_api.services.dataset_images import CONNECTIVITY_ERRORS, ImagePublishError
from ge_api.services.dataset_pipelines import (
    PipelineWorkflowDispatchFailed,
    SyncedCatalog,
)
from ge_core.config import Settings, TemporalSettings
from ge_core.dataset_pipeline import DatasetPipelineDefinition
from ge_core.runner_images import (
    RUNNER_PREPARATION_DEADLINE,
    RunnerImagePublication,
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

    async def runner_publication(
        self, provider: str, repository: str, contract: str, digest: str
    ) -> RunnerImagePublication | None:
        """Verify the builder signature before trusting namespace-controlled data."""
        key = public_key()
        request = RunnerImageRequest(
            provider, repository, contract, "0" * 40, publication_authority(key)
        )
        async with asyncio.timeout(10):
            client = await self._client()
            try:
                value = await client.get_workflow_handle(
                    request.publication_workflow_id
                ).query("publication")
            except RPCError as exc:
                from temporalio.service import RPCStatusCode

                if exc.status == RPCStatusCode.NOT_FOUND:
                    return None
                raise
            publication = publication_from(value)
            if (
                publication is not None
                and verify_publication(publication, key)
                and (
                    publication.request.provider,
                    publication.request.repository,
                    publication.request.contract,
                    publication.digest,
                )
                == (provider, repository, contract, digest)
            ):
                return publication
        return None

    async def record_runner_publication(
        self, publication: RunnerImagePublication
    ) -> None:
        """Store a signed receipt; storage alone never authenticates its contents."""
        if not verify_publication(publication, public_key()):
            raise ValueError("runner publication has no authenticated build receipt")
        client = await self._client()
        try:
            await client.start_workflow(
                "RunnerPublicationWorkflow",
                publication,
                id=publication.request.publication_workflow_id,
                task_queue=self._settings.dataset_task_queue,
            )
        except WorkflowAlreadyStartedError as exc:
            await client.get_workflow_handle(
                publication.request.publication_workflow_id, run_id=exc.run_id
            ).signal("record", publication)

    async def trusted_runner_publication(
        self, provider: str, repository: str, contract: str, digest: str
    ) -> bool:
        """Require a trusted receipt before adopting a publication."""
        return (
            await self.runner_publication(provider, repository, contract, digest)
            is not None
        )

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
        """Start reading an import's task folders on the control queue; starting the
        same import twice joins the first run."""
        client = await self._client()
        with suppress(WorkflowAlreadyStartedError):
            await client.start_workflow(
                "RepoImportWorkflow",
                str(import_id),
                id=f"repo-import-{import_id}",
                task_queue=self._settings.control_task_queue,
            )

    async def wake_dispatcher(self) -> None:
        """Ask the job dispatcher for a pass now (a row was added or changed)."""
        client = await self._client()
        await client.get_workflow_handle(self._settings.dispatcher_workflow_id).signal(
            "wake"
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
        *getattr(services, "kind_runners", {}).values(),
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


__all__ = [
    "CATALOG_SYNC_WORKFLOW_ID",
    "ImagesPublishStatus",
    "StartedImages",
    "TemporalDatasetWorkflowClient",
    "dataset_workflow_client",
    "images_workflow_id",
]
