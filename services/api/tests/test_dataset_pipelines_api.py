"""Catalog-backed, admin-controlled dataset publication pipelines."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import PurePosixPath
from uuid import UUID

import pytest
import sqlalchemy as sa

from ge_api.db.tables import DatasetPipelineDefinition, DatasetPipelineRun
from ge_api.services.dataset_catalog import CatalogPipelineEntry, ParsedCatalogSnapshot
from ge_api.services.dataset_pipelines import (
    list_definitions,
    replace_catalog_snapshot,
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
) -> CatalogPipelineEntry:
    manifest_path = PurePosixPath(manifest)
    return CatalogPipelineEntry(
        definition=PipelineContract(
            catalog_dataset_id=catalog_id,
            dataset_root=PurePosixPath(manifest_path.parts[0]),
            tasks_path=manifest_path.parent,
            manifest_path=manifest_path,
            source_id="example/source",
            source_revision="a" * 40,
            family="test-family",
            readiness="runnable",
            task_count=2,
            adapter_name="test-adapter",
            adapter_version="plugin@" + "b" * 40,
            mapping_digest="sha256:" + "c" * 64,
        ),
        blockers=blockers,
    )


def _snapshot(*entries: CatalogPipelineEntry) -> ParsedCatalogSnapshot:
    return ParsedCatalogSnapshot(
        catalog_commit="d" * 40,
        catalog_digest="sha256:" + "f" * 64,
        plugin_commit="e" * 40,
        entries=entries,
    )


async def test_catalog_sync_preserves_logical_variants_and_deactivates_absent_rows(
    session,
) -> None:
    first = _entry("enterpriseops/full", manifest="enterpriseops/full/dataset.toml")
    second = _entry("enterpriseops/rag", manifest="enterpriseops/rag/dataset.toml")

    report = await replace_catalog_snapshot(session, _snapshot(first, second))
    assert report.active == 2
    assert report.blocked == 0

    await replace_catalog_snapshot(session, _snapshot(second))
    rows = (
        await session.scalars(
            sa.select(DatasetPipelineDefinition).order_by(
                DatasetPipelineDefinition.catalog_dataset_id
            )
        )
    ).all()
    assert [(row.catalog_dataset_id, row.active) for row in rows] == [
        ("enterpriseops/full", False),
        ("enterpriseops/rag", True),
    ]


async def test_definition_pages_are_stable_across_logical_variants(session) -> None:
    later = _entry("enterpriseops", manifest="enterpriseops/z/dataset.toml")
    earlier = _entry("enterpriseops", manifest="enterpriseops/a/dataset.toml")
    await replace_catalog_snapshot(session, _snapshot(later, earlier))

    first, total = await list_definitions(session, limit=1, offset=0)
    second, _ = await list_definitions(session, limit=1, offset=1)

    assert total == 2
    assert [first[0].manifest_path, second[0].manifest_path] == [
        "enterpriseops/a/dataset.toml",
        "enterpriseops/z/dataset.toml",
    ]


@dataclass
class RecordingWorkflowClient:
    starts: list[tuple[UUID, UUID]] = field(default_factory=list)

    async def start(self, *, run_id: UUID, definition_id: UUID) -> str:
        self.starts.append((run_id, definition_id))
        return f"dataset-publish-{run_id}"

    async def cancel(self, *, workflow_id: str) -> None:
        raise AssertionError(f"unexpected cancellation of {workflow_id}")


async def test_dispatch_identity_mismatch_cancels_the_started_workflow(
    session, users
) -> None:
    entry = _entry("example/ready", manifest="ready/tasks/dataset.toml")
    await replace_catalog_snapshot(session, _snapshot(entry))
    definition = await session.scalar(sa.select(DatasetPipelineDefinition))
    assert definition is not None

    class MismatchedWorkflowClient:
        cancelled: list[str] = []

        async def start(self, *, run_id: UUID, definition_id: UUID) -> str:
            del run_id, definition_id
            return "unexpected-workflow"

        async def cancel(self, *, workflow_id: str) -> None:
            self.cancelled.append(workflow_id)

    workflow = MismatchedWorkflowClient()
    with pytest.raises(RuntimeError, match="workflow identity mismatch"):
        await start_run(
            session,
            workflow,
            definition_id=definition.definition_id,
            requested_by=users["admin"],
        )

    assert workflow.cancelled == ["unexpected-workflow"]
    run = await session.scalar(sa.select(DatasetPipelineRun))
    assert run is not None
    assert run.status == "failed"
    assert run.error_code == "workflow_dispatch_failed"


async def test_admin_can_list_and_start_a_pipeline_without_host_data_in_dispatch(
    client, api_app, session, users
) -> None:
    entry = _entry("example/ready", manifest="ready/tasks/dataset.toml")
    await replace_catalog_snapshot(session, _snapshot(entry))
    await session.flush()

    class InspectingWorkflowClient(RecordingWorkflowClient):
        async def start(self, *, run_id: UUID, definition_id: UUID) -> str:
            persisted = await session.get(DatasetPipelineRun, run_id)
            assert persisted is not None
            assert persisted.status == "queued"
            assert persisted.workflow_id == f"dataset-publish-{run_id}"
            return await super().start(run_id=run_id, definition_id=definition_id)

    workflow = InspectingWorkflowClient()
    api_app.state.dataset_workflow_client = workflow

    listed = await client.get(
        "/dataset-pipelines", headers={"X-Dev-User": users["admin"]}
    )
    assert listed.status_code == 200, listed.text
    assert listed.headers["cache-control"] == "private, no-store"
    item = listed.json()["items"][0]
    assert item["catalog_dataset_id"] == "example/ready"
    assert item["blocked_reasons"] == []

    started = await client.post(
        f"/dataset-pipelines/{item['definition_id']}/runs",
        headers={"X-Dev-User": users["admin"]},
    )
    assert started.status_code == 202, started.text
    assert started.headers["cache-control"] == "private, no-store"
    body = started.json()
    assert body["status"] == "queued"
    assert body["workflow_id"].startswith("dataset-publish-")
    assert workflow.starts == [(UUID(body["run_id"]), UUID(item["definition_id"]))]

    persisted = await session.get(DatasetPipelineRun, UUID(body["run_id"]))
    assert persisted is not None
    assert persisted.requested_by == users["admin"]


async def test_non_admin_cannot_start_and_blocked_definition_refuses_admin(
    client, api_app, session, users
) -> None:
    blocked = _entry(
        "example/too-large",
        manifest="too-large/tasks/dataset.toml",
        blockers=("resource_limit:max_tasks:25000",),
    )
    await replace_catalog_snapshot(session, _snapshot(blocked))
    row = await session.scalar(sa.select(DatasetPipelineDefinition))
    assert row is not None
    api_app.state.dataset_workflow_client = RecordingWorkflowClient()

    forbidden = await client.post(
        f"/dataset-pipelines/{row.definition_id}/runs",
        headers={"X-Dev-User": users["contributor"]},
    )
    assert forbidden.status_code == 403

    refused = await client.post(
        f"/dataset-pipelines/{row.definition_id}/runs",
        headers={"X-Dev-User": users["admin"]},
    )
    assert refused.status_code == 409
    assert refused.json()["detail"]["code"] == "pipeline_blocked"
    assert refused.json()["detail"]["reasons"] == ["resource_limit:max_tasks:25000"]
