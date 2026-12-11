"""Temporal connection and runner-publication receipts, a leaf of the API package.

The runner image builder imports this, never `ge_api.services`, so it skips litellm.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta
from pathlib import Path

from temporalio.api.enums.v1 import EventType
from temporalio.client import Client
from temporalio.exceptions import WorkflowAlreadyStartedError
from temporalio.service import RPCError, TLSConfig
from temporalio.worker.workflow_sandbox import (
    SandboxedWorkflowRunner,
    SandboxRestrictions,
)

from ge_core.config import TemporalSettings
from ge_core.runner_images import (
    RunnerImagePublication,
    RunnerImageRequest,
    publication_from,
)
from ge_core.runner_publications import (
    public_key,
    publication_authority,
    verify_publication,
)

# Libraries and settings, not workflow code: re-importing them per run held the loop
# past Temporal's 2 s deadlock timer (#1075).
WORKFLOW_RUNNER = SandboxedWorkflowRunner(
    restrictions=SandboxRestrictions.default.with_passthrough_modules(
        "ge_cli_core",
        "ge_core",
        "ge_worker.settings",
        "pydantic",
        "pydantic_core",
        "pydantic_settings",
        "dotenv",
        "annotated_types",
        "typing_inspection",
        "typing_extensions",
    )
)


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
    """TLS material from an optional configured file."""
    return path.read_bytes() if path else None


class RunnerPublicationClient:
    """Signed runner-image receipts over one lazily connected Temporal client."""

    def __init__(
        self, settings: TemporalSettings, *, client: Client | None = None
    ) -> None:
        """Connect on first use, or reuse an already connected client."""
        self._settings = settings
        self._connected = client
        self._connecting: asyncio.Task[Client] | None = None
        self._connect_lock = asyncio.Lock()
        self._health_check: asyncio.Task[bool] | None = None

    async def _check_health(self) -> bool:
        """Check the shared client within the health probe's deadline.
        A connection opened for this probe already passed its health RPC."""
        # Review finding shown invalid: this is a one-shot deadline, a wait
        # under Code rule 11, not a size, count, length, or rate cap. The
        # connect-time health RPC already uses the same three seconds.
        try:
            async with asyncio.timeout(3):
                connected = self._connected is not None
                client = await self._client()
                if not connected:
                    return True
                return await client.service_client.check_health(
                    timeout=timedelta(seconds=3)
                )
        except Exception:  # noqa: BLE001 -- a failed probe is degraded
            return False

    def _health_finished(self, task: asyncio.Task[bool]) -> None:
        """Forget a completed check and observe any otherwise unhandled exception."""
        if self._health_check is task:
            self._health_check = None
        if not task.cancelled():
            task.exception()

    async def check_health(self) -> bool:
        """Share concurrent probes without retaining a completed health result."""
        if self._health_check is None or self._health_check.done():
            self._health_check = asyncio.create_task(self._check_health())
            self._health_check.add_done_callback(self._health_finished)
        return await asyncio.shield(self._health_check)

    async def _connect(self) -> Client:
        """Connect lazily and refuse a frontend that fails its health check."""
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
        """Forget a finished attempt and observe its error so none is lost."""
        if self._connecting is task:
            self._connecting = None
        if not task.cancelled():
            task.exception()

    async def _client(self) -> Client:
        """One shared connection attempt per client, safe under concurrent callers."""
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

    @staticmethod
    async def _retained_receipt(
        client: Client, workflow_id: str
    ) -> RunnerImagePublication | None:
        """The receipt a publication workflow holds, replayed from its history so
        reading it needs only the Temporal server, never a worker on its queue."""
        receipt: RunnerImagePublication | None = None
        # Review finding shown invalid: all 69 open receipt workflows held 4 events
        # and no `record` signals on 2026-11-09 (at most 125 ms to read), since a
        # contract is built once; a query on a cold worker replays this history anyway.
        async for event in client.get_workflow_handle(
            workflow_id
        ).fetch_history_events():
            if event.event_type == EventType.EVENT_TYPE_WORKFLOW_EXECUTION_STARTED:
                stored = event.workflow_execution_started_event_attributes.input
            elif (
                event.event_type == EventType.EVENT_TYPE_WORKFLOW_EXECUTION_SIGNALED
                and event.workflow_execution_signaled_event_attributes.signal_name
                == "record"
            ):
                stored = event.workflow_execution_signaled_event_attributes.input
            else:
                continue
            try:
                decoded = await client.data_converter.decode(
                    list(stored.payloads), [RunnerImagePublication]
                )
            except (KeyError, RuntimeError, TypeError, ValueError):
                continue
            candidate = publication_from(decoded[0]) if decoded else None
            if (
                candidate is not None
                and candidate.request.publication_workflow_id == workflow_id
            ):
                receipt = candidate
        return receipt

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
                publication = await self._retained_receipt(
                    client, request.publication_workflow_id
                )
            except RPCError as exc:
                from temporalio.service import RPCStatusCode

                if exc.status == RPCStatusCode.NOT_FOUND:
                    return None
                raise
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
