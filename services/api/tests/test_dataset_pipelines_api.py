"""Catalog-backed, admin-controlled dataset publication pipelines."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Literal
from uuid import UUID, uuid4

import httpx
import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import DatasetPipelineDefinition, DatasetPipelineRun
from ge_api.db.tables.dataset_pipelines import DATASET_PIPELINE_STAGES
from ge_api.services.dataset_catalog import (
    CatalogCheckoutRefused,
    CatalogPipelineEntry,
    ParsedCatalogSnapshot,
)
from ge_api.services.dataset_pipelines import (
    PipelineBlocked,
    PipelineCancellationDispatchFailed,
    PipelineRunNotFound,
    PipelineRunTerminal,
    PipelineWorkflowDispatchFailed,
    PipelineWorkflowRefused,
    SyncedCatalog,
    list_definitions,
    replace_catalog_snapshot,
    request_cancel,
    start_run,
)
from ge_core.dataset_pipeline import (
    DatasetPipelineDefinition as PipelineContract,
)


def _entry(
    catalog_id: str,
    *,
    manifest: str,
    blockers: tuple[str, ...] = (),
    readiness: str = "runnable",
    admission_path: str | None = None,
    admission_digest: str | None = None,
    admission_decision: Literal["pass", "blocked"] | None = None,
    task_index: str | None = None,
    task_count: int = 2,
) -> CatalogPipelineEntry:
    manifest_path = PurePosixPath(manifest)
    return CatalogPipelineEntry(
        definition=PipelineContract(
            catalog_dataset_id=catalog_id,
            dataset_root=PurePosixPath(manifest_path.parts[0]),
            tasks_path=manifest_path.parent,
            manifest_path=manifest_path,
            task_index_path=PurePosixPath(
                task_index or f"{manifest_path.parts[0]}/task-index.json"
            ),
            source_id="example/source",
            source_revision="a" * 40,
            family="test-family",
            readiness=readiness,
            task_count=task_count,
            adapter_name="catalog-adoption",
            adapter_version="1",
            mapping_digest="sha256:" + "c" * 64,
            admission_path=(
                None if admission_path is None else PurePosixPath(admission_path)
            ),
            admission_digest=admission_digest,
            admission_decision=admission_decision,
        ),
        blockers=blockers,
    )


def _admitted_entry(
    catalog_id: str,
    *,
    manifest: str,
    blockers: tuple[str, ...] = (),
    readiness: str = "runnable",
    task_count: int = 2,
) -> CatalogPipelineEntry:
    root = PurePosixPath(manifest).parts[0]
    return _entry(
        catalog_id,
        manifest=manifest,
        blockers=blockers,
        readiness=readiness,
        task_count=task_count,
        admission_path=f"{root}/admission.json",
        admission_digest="sha256:" + "d" * 64,
        admission_decision="pass",
    )


def _snapshot(*entries: CatalogPipelineEntry) -> ParsedCatalogSnapshot:
    return ParsedCatalogSnapshot(
        catalog_digest="sha256:" + "f" * 64,
        entries=entries,
    )


class SyncingWorkflowClient:
    """The dataset worker's side of `/sync` (D7): a report, a refusal or no worker."""

    def __init__(self, outcome: SyncedCatalog | Exception) -> None:
        self.outcome = outcome
        self.calls = 0

    async def sync_catalog(self) -> SyncedCatalog:
        self.calls += 1
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome
















@dataclass
class RecordingWorkflowClient:
    starts: list[tuple[UUID, UUID]] = field(default_factory=list)

    async def start(
        self,
        *,
        run_id: UUID,
        definition_id: UUID,
        definition: PipelineContract,
    ) -> str:
        del definition
        self.starts.append((run_id, definition_id))
        return f"dataset-publish-{run_id}"

    async def cancel(self, *, workflow_id: str) -> None:
        raise AssertionError(f"unexpected cancellation of {workflow_id}")




async def _started_run(session: AsyncSession, requested_by: str) -> DatasetPipelineRun:
    entry = _admitted_entry("example/ready", manifest="ready/tasks/dataset.toml")
    await replace_catalog_snapshot(session, _snapshot(entry))
    definition = await session.scalar(sa.select(DatasetPipelineDefinition))
    assert definition is not None
    return await start_run(
        session,
        RecordingWorkflowClient(),
        definition_id=definition.definition_id,
        requested_by=requested_by,
    )


@dataclass
class CancellingWorkflowClient:
    session: AsyncSession
    cancelled: list[str] = field(default_factory=list)
    fail_cancel: bool = False

    async def start(
        self,
        *,
        run_id: UUID,
        definition_id: UUID,
        definition: PipelineContract,
    ) -> str:
        del definition_id, definition
        return f"dataset-publish-{run_id}"

    async def cancel(self, *, workflow_id: str) -> None:
        run = await self.session.scalar(
            sa.select(DatasetPipelineRun).where(
                DatasetPipelineRun.workflow_id == workflow_id
            )
        )
        assert run is not None
        assert run.status == "cancel_requested"
        self.cancelled.append(workflow_id)
        if self.fail_cancel:
            raise RuntimeError("temporal unavailable")

    async def closed_status(self, *, workflow_id: str) -> str | None:
        """The cancelled execution is still running, so its worker finishes the run."""
        del workflow_id
        return None








async def _finish_run(session: AsyncSession, run_id: UUID, **values: object) -> None:
    """Commit a finishing write on the run, as a worker racing the API would."""
    await session.execute(
        sa.update(DatasetPipelineRun)
        .where(DatasetPipelineRun.run_id == run_id)
        .values(**{"finished_at": sa.func.now(), **values})
        .execution_options(synchronize_session=False)
    )
    await session.commit()
































def test_the_web_parses_every_stage_the_server_stores() -> None:
    """Recent runs parses each run's stage with `runStageSchema`, and one stage it lacks
    fails the whole page, so its list is `DATASET_PIPELINE_STAGES`."""
    root = Path(__file__).resolve().parents[3]
    client = (root / "web/src/data/dataset-pipeline-client.ts").read_text()
    block = re.search(r"const runStageSchema = z\.enum\(\[(.*?)\]\);", client, re.S)
    assert block is not None, "runStageSchema moved"
    assert tuple(re.findall(r'"(\w+)"', block.group(1))) == DATASET_PIPELINE_STAGES
