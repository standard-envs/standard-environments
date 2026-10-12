"""Catalog sync and image liveness run on the dataset worker (D7): the API's
`TemporalDatasetWorkflowClient` against the real workflows and activities."""

from __future__ import annotations

import hashlib
import json
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from ge_api.services import temporal_control
from ge_api.services.dataset_catalog import CatalogCheckoutRefused
from ge_api.services.dataset_images import ImagePublishError, ShellResult
from ge_api.services.dataset_pipelines import (
    CatalogSyncReport,
    PipelineWorkflowDispatchFailed,
    SyncedCatalog,
)
from ge_api.services.temporal_control import TemporalDatasetWorkflowClient
from ge_core.config import Settings, TemporalSettings
from ge_orchestrator.dataset_activities import DatasetActivities
from ge_orchestrator.dataset_workflow import CatalogSyncWorkflow
from ge_orchestrator.image_activities import ImageActivities
from ge_orchestrator.image_workflow import ImageLivenessWorkflow

REGISTRY = "us-east1-docker.pkg.dev/general-envs-poc-20260824/ge/images"
LIVE = f"{REGISTRY}/live@sha256:" + "a" * 64
GONE = f"{REGISTRY}/gone@sha256:" + "b" * 64


def _catalog(root: Path) -> bytes:
    """The catalog.json shape beast's checkout carries (schema 1.0)."""
    raw = json.dumps(
        {
            "schema_version": "1.0",
            "datasets": [
                {
                    "apps": [],
                    "family": "compose-gym",
                    "id": "example/data",
                    "images": [],
                    "manifest_path": "example/tasks/dataset.toml",
                    "path": "example",
                    "readiness": "runnable",
                    "source": {"id": "ServiceNow/BrowserGym", "revision": "a" * 40},
                    "task_count": 4,
                    "task_index": "example/task-index.json",
                    "tasks_path": "example/tasks",
                }
            ],
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode()
    root.mkdir(parents=True, exist_ok=True)
    (root / "catalog.json").write_bytes(raw)
    return raw


@asynccontextmanager
async def _worker(
    queue: str, workflows: list[type], activities: list[Callable[..., Any]]
) -> AsyncIterator[TemporalDatasetWorkflowClient]:
    async with (
        await WorkflowEnvironment.start_time_skipping() as env,
        Worker(
            env.client, task_queue=queue, workflows=workflows, activities=activities
        ),
    ):
        yield TemporalDatasetWorkflowClient(
            TemporalSettings(dataset_task_queue=queue), client=env.client
        )


async def test_catalog_sync_reports_what_beast_wrote(tmp_path, monkeypatch) -> None:
    raw = _catalog(tmp_path / "catalog")
    written: list[object] = []

    @asynccontextmanager
    async def fake_session_scope(settings):
        del settings
        yield SimpleNamespace()

    async def replace(session, snapshot):
        written.append(snapshot)
        return CatalogSyncReport(active=1, blocked=1)

    monkeypatch.setattr(
        "ge_orchestrator.dataset_activities.session_scope", fake_session_scope
    )
    monkeypatch.setattr(
        "ge_orchestrator.dataset_activities.replace_catalog_snapshot", replace
    )
    activities = DatasetActivities(
        settings=SimpleNamespace(dataset_catalog_root=tmp_path / "catalog")  # type: ignore[arg-type]
    )

    async with _worker(
        f"sync-{uuid4()}", [CatalogSyncWorkflow], [activities.catalog_sync]
    ) as control:
        synced = await control.sync_catalog()

    digest = f"sha256:{hashlib.sha256(raw).hexdigest()}"
    assert synced == SyncedCatalog(active=1, blocked=1, catalog_digest=digest)
    assert [snapshot.catalog_digest for snapshot in written] == [digest]  # type: ignore[attr-defined]


@pytest.mark.parametrize(
    ("catalog", "code"),
    [(None, "catalog_unreadable"), (b"{not json", "catalog_invalid")],
)
async def test_a_refused_checkout_reaches_the_api_as_the_same_refusal(
    tmp_path, catalog: bytes | None, code: str
) -> None:
    root = tmp_path / "catalog"
    root.mkdir()
    if catalog is not None:
        (root / "catalog.json").write_bytes(catalog)
    activities = DatasetActivities(
        settings=SimpleNamespace(dataset_catalog_root=root)  # type: ignore[arg-type]
    )

    async with _worker(
        f"sync-{uuid4()}", [CatalogSyncWorkflow], [activities.catalog_sync]
    ) as control:
        with pytest.raises(CatalogCheckoutRefused) as refused:
            await control.sync_catalog()

    assert refused.value.code == code
    if catalog is None:
        assert refused.value.detail is None
    else:
        assert refused.value.detail


async def test_catalog_sync_with_no_dataset_worker_is_a_dispatch_failure(
    monkeypatch,
) -> None:
    # Time skipping needs a worker, so the real 90 s would be waited out.
    monkeypatch.setattr(
        temporal_control.dataset_queue, "CATALOG_SYNC_TIMEOUT", timedelta(seconds=1)
    )
    async with await WorkflowEnvironment.start_time_skipping() as env:
        control = TemporalDatasetWorkflowClient(
            TemporalSettings(dataset_task_queue=f"nobody-{uuid4()}"), client=env.client
        )
        with pytest.raises(PipelineWorkflowDispatchFailed):
            await control.sync_catalog()


class RegistryShell:
    """`docker buildx imagetools inspect` as the registry answers it."""

    def __init__(self, *, down: bool = False) -> None:
        self.down = down

    async def run(self, command: str, *, timeout: float = 600) -> ShellResult:
        if self.down:
            return ShellResult(1, "", "dial tcp: i/o timeout")
        if "/gone@" in command:
            return ShellResult(1, "", f"ERROR: {GONE}: not found")
        return ShellResult(0, "sha256:" + "a" * 64 + "\n", "")


def _image_activities(shell: RegistryShell) -> ImageActivities:
    return ImageActivities(
        SimpleNamespace(  # type: ignore[arg-type]
            image_registry=REGISTRY,
            dataset_catalog_root="/catalog",
            image_build_host=None,
        ),
        Settings(),
        build_shell=shell,
    )


async def test_liveness_returns_only_the_images_the_registry_lacks() -> None:
    activities = _image_activities(RegistryShell())

    async with _worker(
        f"live-{uuid4()}", [ImageLivenessWorkflow], [activities.liveness]
    ) as control:
        dead = await control.probe_liveness({LIVE, GONE})

    assert dead == {GONE}


async def test_a_registry_outage_on_beast_raises_so_the_caller_fails_open() -> None:
    activities = _image_activities(RegistryShell(down=True))

    async with _worker(
        f"live-{uuid4()}", [ImageLivenessWorkflow], [activities.liveness]
    ) as control:
        with pytest.raises(ImagePublishError) as failed:
            await control.probe_liveness({LIVE})

    assert failed.value.code == "registry_unreachable"


class StallingShell:
    """A registry that never answers: every lookup times out."""

    def __init__(self) -> None:
        self.lookups = 0

    async def run(self, command: str, *, timeout: float = 600) -> ShellResult:
        self.lookups += 1
        raise ImagePublishError("command_timeout", command[:60])


async def test_the_liveness_probe_makes_one_lookup_and_does_not_retry() -> None:
    """The workflow cuts the probe off at 30 s, so a stalled lookup is not retried."""
    shell = StallingShell()
    activities = _image_activities(shell)  # type: ignore[arg-type]

    async with _worker(
        f"live-{uuid4()}", [ImageLivenessWorkflow], [activities.liveness]
    ) as control:
        with pytest.raises(ImagePublishError) as failed:
            await control.probe_liveness({LIVE})

    assert failed.value.code == "registry_unreachable"
    assert shell.lookups == 1


async def test_liveness_with_no_dataset_worker_raises_within_its_timeout(
    monkeypatch,
) -> None:
    monkeypatch.setattr(
        temporal_control.dataset_queue, "IMAGE_LIVENESS_TIMEOUT", timedelta(seconds=1)
    )
    async with await WorkflowEnvironment.start_time_skipping() as env:
        control = TemporalDatasetWorkflowClient(
            TemporalSettings(dataset_task_queue=f"nobody-{uuid4()}"), client=env.client
        )
        with pytest.raises(ImagePublishError):
            await control.probe_liveness({LIVE})
