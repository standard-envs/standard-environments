"""Thin Temporal client adapter used by the HTTP control plane."""

from __future__ import annotations

import asyncio
import contextlib
from datetime import timedelta
from uuid import UUID

from temporalio.client import Client
from temporalio.exceptions import WorkflowAlreadyStartedError

from ge_core.config import TemporalSettings
from ge_core.dataset_pipeline import DatasetPipelineDefinition


class TemporalDatasetWorkflowClient:
    def __init__(
        self, settings: TemporalSettings, *, client: Client | None = None
    ) -> None:
        self._settings = settings
        self._connected = client
        self._connect_lock = asyncio.Lock()

    async def _client(self) -> Client:
        if self._connected is not None:
            return self._connected
        async with self._connect_lock:
            if self._connected is None:
                candidate = await Client.connect(
                    self._settings.endpoint,
                    namespace=self._settings.namespace,
                    lazy=True,
                )
                healthy = await candidate.service_client.check_health(
                    timeout=timedelta(seconds=3)
                )
                if not healthy:
                    raise ConnectionError(
                        f"Temporal at {self._settings.endpoint} failed its health check"
                    )
                self._connected = candidate
        return self._connected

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
            },
            id=workflow_id,
            task_queue=self._settings.dataset_task_queue,
        )
        return workflow_id

    async def start_images(self, dataset: str, *, force: bool = False) -> str:
        """Mode is a path segment, so no dataset name can alias the other mode."""
        workflow_id = f"dataset-images/{'force' if force else 'plain'}/{dataset}"
        client = await self._client()
        with contextlib.suppress(WorkflowAlreadyStartedError):
            await client.start_workflow(
                "DatasetImagesWorkflow",
                {"dataset": dataset, "force": force},
                id=workflow_id,
                task_queue=self._settings.dataset_task_queue,
            )
        return workflow_id

    async def cancel(self, *, workflow_id: str) -> None:
        client = await self._client()
        await client.get_workflow_handle(workflow_id).cancel()


__all__ = ["TemporalDatasetWorkflowClient"]
