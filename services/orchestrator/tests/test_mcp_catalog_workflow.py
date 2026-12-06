"""McpCatalogSyncWorkflow runs the MCP ingest activity on the dataset queue."""

from __future__ import annotations

from uuid import uuid4

from temporalio import activity
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from ge_api.services.temporal_control import TemporalDatasetWorkflowClient
from ge_core.config import TemporalSettings
from ge_orchestrator.dataset_workflow import McpCatalogSyncWorkflow

RESULT = {"stored": 2, "unchanged": 1, "refused": [], "failed": []}


async def test_the_workflow_runs_the_mcp_activity() -> None:
    """The workflow asks for mcp_catalog_sync once and returns its tally."""
    calls: list[bool] = []

    @activity.defn(name="mcp_catalog_sync")
    async def sync() -> dict:
        """Record the activity invocation and return the tally."""
        calls.append(True)
        return RESULT

    queue = f"mcp-{uuid4()}"
    async with (
        await WorkflowEnvironment.start_time_skipping() as env,
        Worker(
            env.client,
            task_queue=queue,
            workflows=[McpCatalogSyncWorkflow],
            activities=[sync],
        ),
    ):
        result = await env.client.execute_workflow(
            "McpCatalogSyncWorkflow", {}, id=f"mcp-{uuid4()}", task_queue=queue
        )

    assert result == RESULT
    assert calls == [True]


async def test_the_client_starts_the_workflow() -> None:
    """The API start method names the workflow and uses the dataset queue."""

    @activity.defn(name="mcp_catalog_sync")
    async def sync() -> dict:
        """Return the fixed tally."""
        return RESULT

    queue = f"mcp-{uuid4()}"
    async with (
        await WorkflowEnvironment.start_time_skipping() as env,
        Worker(
            env.client,
            task_queue=queue,
            workflows=[McpCatalogSyncWorkflow],
            activities=[sync],
        ),
    ):
        client = TemporalDatasetWorkflowClient(
            TemporalSettings(dataset_task_queue=queue), client=env.client
        )
        handle = await client.start_mcp_catalog_sync()
        assert handle.id == "mcp-catalog-sync"
        assert await handle.result() == RESULT


async def test_the_activity_reads_the_configured_root(monkeypatch, tmp_path) -> None:
    """The activity uses the beast setting and returns the service tally."""
    from types import SimpleNamespace

    from ge_api.services.mcp_catalog import SyncTally
    from ge_orchestrator import dataset_activities as module

    monkeypatch.setattr(
        module,
        "get_api_settings",
        lambda: SimpleNamespace(mcp_catalog_index_root=tmp_path),
    )
    monkeypatch.setattr(
        module,
        "get_settings",
        lambda: SimpleNamespace(identity=SimpleNamespace(api_key_prefix="ge-sk-")),
    )
    monkeypatch.setattr(module, "build_object_storage", lambda core: object())
    seen = []

    async def sync(root, **kwargs):
        """Record the configured root and return a stored server."""
        seen.append(root)
        return SyncTally(stored=1)

    monkeypatch.setattr(module, "sync_catalog", sync)
    activity = module.DatasetActivities(settings=SimpleNamespace())
    result = await activity.mcp_catalog_sync()

    assert seen == [tmp_path]
    assert result == {"stored": 1, "unchanged": 0, "refused": [], "failed": []}
