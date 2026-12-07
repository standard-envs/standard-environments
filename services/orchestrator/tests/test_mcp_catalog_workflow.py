"""McpCatalogSyncWorkflow runs the MCP ingest activity on the dataset queue."""

from __future__ import annotations

import asyncio
from uuid import uuid4

import pytest
from temporalio import activity
from temporalio.client import WorkflowFailureError
from temporalio.exceptions import ApplicationError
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


async def test_a_second_start_asks_the_running_sync_for_one_more_pass() -> None:
    """A trigger during a run is not dropped; the running workflow runs again."""
    calls: list[bool] = []
    first_started = asyncio.Event()
    release = asyncio.Event()

    @activity.defn(name="mcp_catalog_sync")
    async def sync() -> dict:
        """Hold the first pass until the second start has been signalled."""
        calls.append(True)
        if len(calls) == 1:
            first_started.set()
            await release.wait()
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
        await asyncio.wait_for(first_started.wait(), timeout=10)
        await client.start_mcp_catalog_sync()
        release.set()
        result = await handle.result()

    assert result == RESULT
    assert calls == [True, True]


async def test_a_failed_pass_runs_the_ask_that_arrived_during_it() -> None:
    """A failed pass that was asked for another does not drop the event."""
    calls: list[bool] = []
    first_started = asyncio.Event()
    release = asyncio.Event()

    @activity.defn(name="mcp_catalog_sync")
    async def sync() -> dict:
        """Fail the held first pass, then return the tally on the asked pass."""
        calls.append(True)
        if len(calls) == 1:
            first_started.set()
            await release.wait()
            raise ApplicationError("store down", non_retryable=True)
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
        await asyncio.wait_for(first_started.wait(), timeout=10)
        await client.start_mcp_catalog_sync()
        release.set()
        result = await handle.result()

    assert result == RESULT
    assert calls == [True, True]


async def test_a_failed_pass_with_no_ask_fails_the_workflow() -> None:
    """A failed pass with no event waiting fails the workflow."""

    @activity.defn(name="mcp_catalog_sync")
    async def sync() -> dict:
        """Fail every pass."""
        raise ApplicationError("store down", non_retryable=True)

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
        with pytest.raises(WorkflowFailureError):
            await env.client.execute_workflow(
                "McpCatalogSyncWorkflow", {}, id=f"mcp-{uuid4()}", task_queue=queue
            )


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


async def test_the_activity_fails_when_a_server_failed(monkeypatch, tmp_path) -> None:
    """A failed server fails the workflow instead of returning a clean-looking tally."""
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

    async def sync(root, **kwargs):
        """Return a tally naming one failed server."""
        return SyncTally(stored=1, failed=(("g-b", "store down"),))

    monkeypatch.setattr(module, "sync_catalog", sync)
    activity = module.DatasetActivities(settings=SimpleNamespace())
    with pytest.raises(ApplicationError, match="store down"):
        await activity.mcp_catalog_sync()
