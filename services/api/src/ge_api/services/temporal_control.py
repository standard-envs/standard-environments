"""Thin Temporal client adapter used by the HTTP control plane."""

from __future__ import annotations

import asyncio
from uuid import UUID

from temporalio.client import Client
from temporalio.exceptions import WorkflowAlreadyStartedError

from ge_core.config import TemporalSettings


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
                self._connected = await Client.connect(
                    self._settings.endpoint,
                    namespace=self._settings.namespace,
                )
        return self._connected

    async def start(self, *, run_id: UUID, definition_id: UUID) -> str:
        workflow_id = f"dataset-publish-{run_id}"
        client = await self._client()
        await client.start_workflow(
            "DatasetPublishWorkflow",
            {"run_id": str(run_id), "definition_id": str(definition_id)},
            id=workflow_id,
            task_queue=self._settings.dataset_task_queue,
        )
        return workflow_id

    async def start_images(self, dataset: str, *, force: bool = False) -> str:
        """One publish workflow per dataset; a running one is reused, never doubled."""
        workflow_id = f"dataset-images-{dataset}"
        client = await asyncio.wait_for(self._client(), timeout=10)
        try:
            await client.start_workflow(
                "DatasetImagesWorkflow",
                {"dataset": dataset, "force": force},
                id=workflow_id,
                task_queue=self._settings.dataset_task_queue,
            )
        except WorkflowAlreadyStartedError:
            if force:
                raise RuntimeError(
                    f"{workflow_id} is already running without --force; "
                    "wait for it or cancel it first"
                ) from None
        return workflow_id

    async def cancel(self, *, workflow_id: str) -> None:
        client = await self._client()
        await client.get_workflow_handle(workflow_id).cancel()


__all__ = ["TemporalDatasetWorkflowClient"]
