"""Catalog-backed, admin-controlled dataset publication pipelines."""

from __future__ import annotations

import logging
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
from ge_api.db.tables.dataset_pipelines import DATASET_PIPELINE_STAGES, run_write_rule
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


async def test_catalog_sync_returns_the_dataset_workers_report(
    api_app, client, users
) -> None:
    workflow = SyncingWorkflowClient(
        SyncedCatalog(active=3, blocked=1, catalog_digest="sha256:" + "f" * 64)
    )
    api_app.state.dataset_workflow_client = workflow

    synced = await client.post(
        "/dataset-pipelines/sync",
        headers={"X-Dev-User": users["admin"]},
    )

    assert synced.status_code == 200, synced.text
    assert synced.json() == {
        "active": 3,
        "blocked": 1,
        "catalog_digest": "sha256:" + "f" * 64,
    }
    assert workflow.calls == 1


async def test_catalog_sync_keeps_the_checkout_refusal_body(
    api_app, client, users
) -> None:
    api_app.state.dataset_workflow_client = SyncingWorkflowClient(
        CatalogCheckoutRefused("catalog_invalid", "example/data: bad path")
    )

    refused = await client.post(
        "/dataset-pipelines/sync",
        headers={"X-Dev-User": users["admin"]},
    )

    assert refused.status_code == 409, refused.text
    assert refused.json()["detail"] == {
        "code": "catalog_invalid",
        "detail": "example/data: bad path",
    }


async def test_catalog_sync_without_a_dataset_worker_is_unavailable(
    api_app, client, users
) -> None:
    api_app.state.dataset_workflow_client = SyncingWorkflowClient(
        PipelineWorkflowDispatchFailed("no poller")
    )

    unavailable = await client.post(
        "/dataset-pipelines/sync",
        headers={"X-Dev-User": users["admin"]},
    )

    assert unavailable.status_code == 503, unavailable.text
    assert unavailable.json()["detail"] == {"code": "workflow_dispatch_failed"}


async def test_catalog_sync_is_admin_only(api_app, client, users) -> None:
    workflow = SyncingWorkflowClient(
        SyncedCatalog(active=0, blocked=0, catalog_digest="sha256:" + "f" * 64)
    )
    api_app.state.dataset_workflow_client = workflow

    refused = await client.post(
        "/dataset-pipelines/sync",
        headers={"X-Dev-User": users["contributor"]},
    )

    assert refused.status_code == 403, refused.text
    assert workflow.calls == 0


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
    assert all(row.catalog_commit is None for row in rows)
    assert all(row.plugin_commit is None for row in rows)


async def test_admission_identity_and_blockers_survive_sync_api_and_deactivation(
    client, session, users
) -> None:
    admitted = _entry(
        "example/admitted",
        manifest="admitted/tasks/dataset.toml",
        task_index="admitted/indexes/catalog-tasks.json",
        admission_path="admitted/admission.json",
        admission_digest="sha256:" + "d" * 64,
        admission_decision="blocked",
        blockers=("admission_receipt:digest_mismatch",),
    )
    await replace_catalog_snapshot(session, _snapshot(admitted))

    row = await session.scalar(
        sa.select(DatasetPipelineDefinition).where(
            DatasetPipelineDefinition.catalog_dataset_id == "example/admitted"
        )
    )
    assert row is not None
    assert row.task_index_path == "admitted/indexes/catalog-tasks.json"
    assert row.admission_path == "admitted/admission.json"
    assert row.admission_digest == "sha256:" + "d" * 64
    assert row.admission_decision == "blocked"
    assert row.blocked_reasons == ["admission_receipt:digest_mismatch"]

    response = await client.get(
        "/dataset-pipelines", headers={"X-Dev-User": users["admin"]}
    )
    assert response.status_code == 200, response.text
    item = response.json()["items"][0]
    assert item["task_index_path"] == "admitted/indexes/catalog-tasks.json"
    assert item["admission_path"] == "admitted/admission.json"
    assert item["admission_digest"] == "sha256:" + "d" * 64
    assert item["admission_decision"] == "blocked"
    assert item["blocked_reasons"] == ["admission_receipt:digest_mismatch"]

    replacement = _entry("example/current", manifest="current/tasks/dataset.toml")
    await replace_catalog_snapshot(session, _snapshot(replacement))
    await session.refresh(row)
    assert row.active is False
    assert row.task_index_path == "admitted/indexes/catalog-tasks.json"
    assert row.admission_path == "admitted/admission.json"
    assert row.admission_digest == "sha256:" + "d" * 64
    assert row.admission_decision == "blocked"
    assert row.blocked_reasons == ["admission_receipt:digest_mismatch"]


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

    async def workflow_exists(self, *, workflow_id: str) -> bool:
        """Report no workflow, so a start that errors was never accepted."""
        del workflow_id
        return False


async def test_start_run_dispatches_exact_admitted_definition_snapshot(
    session, users
) -> None:
    entry = _admitted_entry("example/ready", manifest="ready/tasks/dataset.toml")
    await replace_catalog_snapshot(session, _snapshot(entry))
    definition = await session.scalar(sa.select(DatasetPipelineDefinition))
    assert definition is not None

    snapshots: list[PipelineContract] = []

    class CatalogChangingWorkflowClient:
        async def start(
            self,
            *,
            run_id: UUID,
            definition_id: UUID,
            definition: PipelineContract,
        ) -> str:
            snapshots.append(definition)
            changed = CatalogPipelineEntry(
                definition=entry.definition.model_copy(
                    update={"source_revision": "b" * 40}
                ),
                blockers=(),
            )
            await replace_catalog_snapshot(session, _snapshot(changed))
            await session.commit()
            return f"dataset-publish-{run_id}"

        async def cancel(self, *, workflow_id: str) -> None:
            raise AssertionError(f"unexpected cancellation of {workflow_id}")

    await start_run(
        session,
        CatalogChangingWorkflowClient(),
        definition_id=definition.definition_id,
        requested_by=users["admin"],
    )

    assert snapshots == [entry.definition]
    assert snapshots[0].readiness == "runnable"
    assert snapshots[0].admission_path == PurePosixPath("ready/admission.json")
    assert snapshots[0].admission_digest == "sha256:" + "d" * 64
    assert snapshots[0].source_revision == "a" * 40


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


async def test_cancel_persists_intent_before_temporal_and_reissues_safely(
    session, users
) -> None:
    run = await _started_run(session, users["admin"])
    workflow = CancellingWorkflowClient(session=session)

    first = await request_cancel(session, workflow, run_id=run.run_id)
    second = await request_cancel(session, workflow, run_id=run.run_id)

    assert first.status == second.status == "cancel_requested"
    assert workflow.cancelled == [run.workflow_id, run.workflow_id]


async def test_cancel_dispatch_failure_retains_retryable_intent(session, users) -> None:
    run = await _started_run(session, users["admin"])
    workflow = CancellingWorkflowClient(session=session, fail_cancel=True)

    with pytest.raises(PipelineCancellationDispatchFailed):
        await request_cancel(session, workflow, run_id=run.run_id)

    await session.refresh(run)
    assert run.status == "cancel_requested"
    assert run.error_code == "cancellation_dispatch_failed"
    assert run.error_detail == "Temporal cancellation could not be dispatched"


async def test_cancel_service_refuses_missing_and_terminal_runs(session, users) -> None:
    with pytest.raises(PipelineRunNotFound):
        await request_cancel(
            session,
            CancellingWorkflowClient(session=session),
            run_id=uuid4(),
        )

    run = await _started_run(session, users["admin"])
    run.status = "succeeded"
    run.stage = "complete"
    await session.commit()

    with pytest.raises(PipelineRunTerminal) as caught:
        await request_cancel(
            session,
            CancellingWorkflowClient(session=session),
            run_id=run.run_id,
        )

    assert caught.value.status == "succeeded"


async def _finish_run(session: AsyncSession, run_id: UUID, **values: object) -> None:
    """Commit a finishing write on the run, as a worker racing the API would."""
    await session.execute(
        sa.update(DatasetPipelineRun)
        .where(DatasetPipelineRun.run_id == run_id)
        .values(**{"finished_at": sa.func.now(), **values})
        .execution_options(synchronize_session=False)
    )
    await session.commit()


async def test_a_cancel_racing_a_finishing_run_leaves_its_result(
    session, users, monkeypatch
) -> None:
    """When cleanup lands between the cancel's read and its write, the cancel is refused
    as for any finished run, and the run keeps its result."""
    run = await _started_run(session, users["admin"])
    real_get = session.get

    async def get_then_finish(entity, ident, **kwargs):
        """Read the run, then write cleanup's result before the cancel writes."""
        found = await real_get(entity, ident, **kwargs)
        await _finish_run(session, ident, status="succeeded", stage="complete")
        return found

    monkeypatch.setattr(session, "get", get_then_finish)

    with pytest.raises(PipelineRunTerminal) as caught:
        await request_cancel(
            session, CancellingWorkflowClient(session=session), run_id=run.run_id
        )

    assert caught.value.status == "succeeded"
    await session.refresh(run)
    assert (run.status, run.stage) == ("succeeded", "complete")
    assert run.finished_at is not None


@pytest.mark.parametrize("finished", [True, False])
async def test_a_cancel_whose_dispatch_fails_after_the_run_failed_returns_it(
    session, users, finished
) -> None:
    """A run that failed while the cancel was in flight keeps its failure, whether the
    worker finished it or a failed dispatch left it without `finished_at`."""
    run = await _started_run(session, users["admin"])

    class FailingThenRefusingClient(CancellingWorkflowClient):
        """Fails the run, then fails the cancel's dispatch."""

        async def cancel(self, *, workflow_id: str) -> None:
            """Commit the run's failure, then raise as Temporal would."""
            await _finish_run(
                self.session,
                run.run_id,
                status="failed",
                error_code="workflow_dispatch_failed",
                finished_at=sa.func.now() if finished else None,
            )
            raise RuntimeError("temporal unavailable")

    returned = await request_cancel(
        session, FailingThenRefusingClient(session=session), run_id=run.run_id
    )

    assert (returned.status, returned.error_code) == (
        "failed",
        "workflow_dispatch_failed",
    )


async def test_a_dispatch_failure_after_the_run_finished_leaves_its_result(
    session, users
) -> None:
    """A start whose reply fails after the worker finished the run keeps that result."""
    entry = _admitted_entry("example/ready", manifest="ready/tasks/dataset.toml")
    await replace_catalog_snapshot(session, _snapshot(entry))
    definition = await session.scalar(sa.select(DatasetPipelineDefinition))
    assert definition is not None

    class FinishingThenFailingClient(RecordingWorkflowClient):
        """Finishes the run, then fails the start's reply."""

        async def start(self, *, run_id: UUID, **kwargs: object) -> str:
            """Commit the run's success, then raise as a late Temporal reply would."""
            await _finish_run(session, run_id, status="succeeded", stage="complete")
            raise RuntimeError("temporal answered too late")

    with pytest.raises(PipelineWorkflowDispatchFailed):
        await start_run(
            session,
            FinishingThenFailingClient(),
            definition_id=definition.definition_id,
            requested_by=users["admin"],
        )

    run = await session.scalar(sa.select(DatasetPipelineRun))
    assert run is not None
    assert (run.status, run.stage, run.error_code) == ("succeeded", "complete", None)


async def test_only_admin_can_cancel_an_active_pipeline(
    client, api_app, session, users
) -> None:
    run = await _started_run(session, users["admin"])
    workflow = CancellingWorkflowClient(session=session)
    api_app.state.dataset_workflow_client = workflow

    forbidden = await client.post(
        f"/dataset-pipelines/runs/{run.run_id}/cancel",
        headers={"X-Dev-User": users["contributor"]},
    )
    accepted = await client.post(
        f"/dataset-pipelines/runs/{run.run_id}/cancel",
        headers={"X-Dev-User": users["admin"]},
    )

    assert forbidden.status_code == 403
    assert accepted.status_code == 202
    assert accepted.json()["status"] == "cancel_requested"


async def test_cancel_route_reports_missing_and_terminal_runs(
    client, api_app, session, users
) -> None:
    api_app.state.dataset_workflow_client = CancellingWorkflowClient(session=session)
    missing = await client.post(
        f"/dataset-pipelines/runs/{uuid4()}/cancel",
        headers={"X-Dev-User": users["admin"]},
    )
    assert missing.status_code == 404
    assert missing.json()["detail"]["code"] == "pipeline_run_not_found"

    run = await _started_run(session, users["admin"])
    run.status = "succeeded"
    run.stage = "complete"
    await session.commit()
    terminal = await client.post(
        f"/dataset-pipelines/runs/{run.run_id}/cancel",
        headers={"X-Dev-User": users["admin"]},
    )
    assert terminal.status_code == 409
    assert terminal.json()["detail"] == {
        "code": "pipeline_run_terminal",
        "status": "succeeded",
    }


async def test_cancel_route_dispatch_failure_is_stable_and_retryable(
    client, api_app, session, users
) -> None:
    run = await _started_run(session, users["admin"])
    api_app.state.dataset_workflow_client = CancellingWorkflowClient(
        session=session,
        fail_cancel=True,
    )

    response = await client.post(
        f"/dataset-pipelines/runs/{run.run_id}/cancel",
        headers={"X-Dev-User": users["admin"]},
    )

    assert response.status_code == 503
    assert response.json()["detail"] == {"code": "cancellation_dispatch_failed"}
    await session.refresh(run)
    assert run.status == "cancel_requested"
    assert run.error_code == "cancellation_dispatch_failed"


async def test_dispatch_identity_mismatch_cancels_the_started_workflow(
    session, users
) -> None:
    entry = _admitted_entry("example/ready", manifest="ready/tasks/dataset.toml")
    await replace_catalog_snapshot(session, _snapshot(entry))
    definition = await session.scalar(sa.select(DatasetPipelineDefinition))
    assert definition is not None

    class MismatchedWorkflowClient:
        cancelled: list[str] = []

        async def start(
            self,
            *,
            run_id: UUID,
            definition_id: UUID,
            definition: PipelineContract,
        ) -> str:
            del run_id, definition_id, definition
            return "unexpected-workflow"

        async def cancel(self, *, workflow_id: str) -> None:
            self.cancelled.append(workflow_id)

        async def workflow_exists(self, *, workflow_id: str) -> bool:
            """Report no workflow under the id the run was given."""
            del workflow_id
            return False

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


async def test_start_route_dispatch_failure_returns_stable_service_error(
    api_app, session, users
) -> None:
    entry = _admitted_entry("example/ready", manifest="ready/tasks/dataset.toml")
    await replace_catalog_snapshot(session, _snapshot(entry))
    definition = await session.scalar(sa.select(DatasetPipelineDefinition))
    assert definition is not None

    class FailingWorkflowClient:
        async def start(
            self,
            *,
            run_id: UUID,
            definition_id: UUID,
            definition: PipelineContract,
        ) -> str:
            del run_id, definition_id, definition
            raise RuntimeError("temporal unavailable")

        async def cancel(self, *, workflow_id: str) -> None:
            raise AssertionError(f"unexpected cancellation of {workflow_id}")

        async def workflow_exists(self, *, workflow_id: str) -> bool:
            """Report no workflow, so the refused start was never accepted."""
            del workflow_id
            return False

    api_app.state.dataset_workflow_client = FailingWorkflowClient()
    transport = httpx.ASGITransport(app=api_app, raise_app_exceptions=False)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver"
    ) as client:
        response = await client.post(
            f"/dataset-pipelines/{definition.definition_id}/runs",
            headers={"X-Dev-User": users["admin"]},
        )

    assert response.status_code == 503
    assert response.json()["detail"] == {"code": "workflow_dispatch_failed"}
    run = await session.scalar(sa.select(DatasetPipelineRun))
    assert run is not None
    assert run.status == "failed"
    assert run.error_code == "workflow_dispatch_failed"
    with pytest.raises(PipelineRunTerminal):
        await request_cancel(
            session, CancellingWorkflowClient(session=session), run_id=run.run_id
        )


async def test_admin_can_list_and_start_a_pipeline_without_host_data_in_dispatch(
    client, api_app, session, users
) -> None:
    entry = _admitted_entry("example/ready", manifest="ready/tasks/dataset.toml")
    await replace_catalog_snapshot(session, _snapshot(entry))
    await session.flush()

    class InspectingWorkflowClient(RecordingWorkflowClient):
        async def start(
            self,
            *,
            run_id: UUID,
            definition_id: UUID,
            definition: PipelineContract,
        ) -> str:
            persisted = await session.get(DatasetPipelineRun, run_id)
            assert persisted is not None
            assert persisted.status == "queued"
            assert persisted.workflow_id == f"dataset-publish-{run_id}"
            return await super().start(
                run_id=run_id,
                definition_id=definition_id,
                definition=definition,
            )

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
    assert "catalog_commit" not in item
    assert "plugin_commit" not in item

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
    blocked = _admitted_entry(
        "example/blocked",
        manifest="blocked/tasks/dataset.toml",
        blockers=("catalog_readiness:blocked",),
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
    assert refused.json()["detail"]["reasons"] == ["catalog_readiness:blocked"]


async def test_admin_can_force_add_a_blocked_pipeline(
    client, api_app, session, users
) -> None:
    blocked = _admitted_entry(
        "example/blocked",
        manifest="blocked/tasks/dataset.toml",
        blockers=("execution_evidence:oracle_incomplete",),
    )
    await replace_catalog_snapshot(session, _snapshot(blocked))
    row = await session.scalar(sa.select(DatasetPipelineDefinition))
    assert row is not None
    workflow = RecordingWorkflowClient()
    api_app.state.dataset_workflow_client = workflow

    started = await client.post(
        f"/dataset-pipelines/{row.definition_id}/runs",
        headers={"X-Dev-User": users["admin"]},
        json={"force_add": True},
    )

    assert started.status_code == 202, started.text
    assert started.json()["force_add"] is True
    run = await session.get(DatasetPipelineRun, UUID(started.json()["run_id"]))
    assert run is not None
    assert run.force_add is True
    assert workflow.starts == [(run.run_id, row.definition_id)]


async def test_start_run_refuses_generated_definition_without_persisted_blocker(
    session, users
) -> None:
    generated = _admitted_entry(
        "example/generated",
        manifest="generated/tasks/dataset.toml",
        readiness="generated",
    )
    await replace_catalog_snapshot(session, _snapshot(generated))
    definition = await session.scalar(sa.select(DatasetPipelineDefinition))
    assert definition is not None
    definition.blocked_reasons = []
    await session.commit()
    workflow = RecordingWorkflowClient()

    with pytest.raises(PipelineBlocked) as caught:
        await start_run(
            session,
            workflow,
            definition_id=definition.definition_id,
            requested_by=users["admin"],
        )

    assert caught.value.reasons == ["catalog_readiness:generated"]
    assert workflow.starts == []


async def test_start_run_dispatches_a_dataset_of_any_task_count(session, users) -> None:
    entry = _admitted_entry(
        "example/large",
        manifest="large/tasks/dataset.toml",
        task_count=35_855,
    )
    await replace_catalog_snapshot(session, _snapshot(entry))
    definition = await session.scalar(sa.select(DatasetPipelineDefinition))
    assert definition is not None
    workflow = RecordingWorkflowClient()

    run = await start_run(
        session,
        workflow,
        definition_id=definition.definition_id,
        requested_by=users["admin"],
    )

    assert workflow.starts == [(run.run_id, definition.definition_id)]


@pytest.mark.parametrize(
    ("admission_path", "admission_digest", "admission_decision", "expected"),
    [
        (None, None, None, "admission_receipt:missing"),
        (
            "ready/admission.json",
            "sha256:" + "d" * 64,
            "blocked",
            "admission_receipt:identity_mismatch",
        ),
    ],
)
async def test_start_run_requires_passing_admission_independent_of_blockers(
    session,
    users,
    admission_path: str | None,
    admission_digest: str | None,
    admission_decision: Literal["pass", "blocked"] | None,
    expected: str,
) -> None:
    entry = _entry(
        "example/ready",
        manifest="ready/tasks/dataset.toml",
        admission_path=admission_path,
        admission_digest=admission_digest,
        admission_decision=admission_decision,
    )
    await replace_catalog_snapshot(session, _snapshot(entry))
    definition = await session.scalar(sa.select(DatasetPipelineDefinition))
    assert definition is not None
    assert definition.blocked_reasons == []
    workflow = RecordingWorkflowClient()

    with pytest.raises(PipelineBlocked) as caught:
        await start_run(
            session,
            workflow,
            definition_id=definition.definition_id,
            requested_by=users["admin"],
        )

    assert caught.value.reasons == [expected]
    assert workflow.starts == []


async def test_only_the_owner_starts_a_pipeline_when_identities_are_real(
    client, api_app, session, users
) -> None:
    """Second review P1: classification spends the owner's taxonomy key."""
    from dataclasses import replace

    from ge_api.services.owner_key_spend import OWNER_KEYS_SPEND_REFUSAL

    await replace_catalog_snapshot(
        session,
        _snapshot(
            _admitted_entry("example/ready", manifest="ready/tasks/dataset.toml")
        ),
    )
    row = await session.scalar(sa.select(DatasetPipelineDefinition))
    assert row is not None
    workflow = RecordingWorkflowClient()
    api_app.state.dataset_workflow_client = workflow
    api_app.state.services = replace(
        api_app.state.services,
        settings=api_app.state.services.settings.model_copy(
            update={"environment_name": "dev-hosted"}
        ),
    )

    dev = await client.post(
        f"/dataset-pipelines/{row.definition_id}/runs",
        headers={"X-Dev-User": users["dev"]},
    )
    owner = await client.post(
        f"/dataset-pipelines/{row.definition_id}/runs",
        headers={"X-Dev-User": users["admin"]},
    )

    assert (dev.status_code, dev.json()["detail"]) == (403, OWNER_KEYS_SPEND_REFUSAL)
    assert owner.status_code == 202, owner.text
    assert len(workflow.starts) == 1


def test_the_web_parses_every_stage_the_server_stores() -> None:
    """Recent runs parses each run's stage with `runStageSchema`, and one stage it lacks
    fails the whole page, so its list is `DATASET_PIPELINE_STAGES`."""
    root = Path(__file__).resolve().parents[3]
    client = (root / "web/src/data/dataset-pipeline-client.ts").read_text()
    block = re.search(r"const runStageSchema = z\.enum\(\[(.*?)\]\);", client, re.S)
    assert block is not None, "runStageSchema moved"
    assert tuple(re.findall(r'"(\w+)"', block.group(1))) == DATASET_PIPELINE_STAGES


@dataclass
class LostStartReplyClient:
    """Loses the start reply; `exists` is the describe answer, or the error to raise."""

    exists: bool | Exception

    async def start(
        self,
        *,
        run_id: UUID,
        definition_id: UUID,
        definition: PipelineContract,
    ) -> str:
        """Fail the reply as a lost Temporal response would."""
        del run_id, definition_id, definition
        raise RuntimeError("start reply lost")

    async def cancel(self, *, workflow_id: str) -> None:
        """Refuse any cancellation: these starts never reach the cancel path."""
        raise AssertionError(f"unexpected cancellation of {workflow_id}")

    async def workflow_exists(self, *, workflow_id: str) -> bool:
        """Answer the describe as configured."""
        del workflow_id
        if isinstance(self.exists, Exception):
            raise self.exists
        return self.exists


async def _admitted_definition_id(session: AsyncSession) -> UUID:
    """Admit one runnable definition and return its id."""
    entry = _admitted_entry("example/ready", manifest="ready/tasks/dataset.toml")
    await replace_catalog_snapshot(session, _snapshot(entry))
    definition = await session.scalar(sa.select(DatasetPipelineDefinition))
    assert definition is not None
    return definition.definition_id


async def test_a_start_with_no_workflow_fails_its_run_for_good(session, users) -> None:
    """A lost start reply with no workflow behind it is final: the run is failed."""
    definition_id = await _admitted_definition_id(session)

    with pytest.raises(PipelineWorkflowDispatchFailed):
        await start_run(
            session,
            LostStartReplyClient(exists=False),
            definition_id=definition_id,
            requested_by=users["admin"],
        )

    run = await session.scalar(sa.select(DatasetPipelineRun))
    assert run is not None
    assert (run.status, run.stage, run.error_code) == (
        "failed",
        "queued",
        "workflow_dispatch_failed",
    )
    assert run.finished_at is not None


async def test_a_late_worker_write_after_a_final_failure_is_refused(
    session, users
) -> None:
    """A start that lands after the failed reply finds its row finished, so the worker's
    first stage write is refused and the row stays exactly as the failure left it."""
    definition_id = await _admitted_definition_id(session)
    with pytest.raises(PipelineWorkflowDispatchFailed):
        await start_run(
            session,
            LostStartReplyClient(exists=False),
            definition_id=definition_id,
            requested_by=users["admin"],
        )
    run = await session.scalar(sa.select(DatasetPipelineRun))
    assert run is not None
    before = (run.status, run.stage, run.error_code, run.finished_at)

    # The worker's own projection write, under the rule its `_update` applies.
    late = await session.execute(
        sa.update(DatasetPipelineRun)
        .where(
            DatasetPipelineRun.run_id == run.run_id,
            run_write_rule({"stage": "prepare"}),
        )
        .values(stage="prepare")
        .execution_options(synchronize_session=False)
    )
    await session.commit()
    await session.refresh(run)

    assert late.rowcount == 0
    assert (run.status, run.stage, run.error_code, run.finished_at) == before


async def test_a_start_whose_workflow_exists_is_accepted(
    session, users, caplog
) -> None:
    """A lost start reply with a workflow behind it is an accepted start: the run is
    returned queued, unfinished, and logged once."""
    definition_id = await _admitted_definition_id(session)

    with caplog.at_level(logging.WARNING):
        accepted = await start_run(
            session,
            LostStartReplyClient(exists=True),
            definition_id=definition_id,
            requested_by=users["admin"],
        )

    run = await session.scalar(sa.select(DatasetPipelineRun))
    assert run is not None
    assert run.run_id == accepted.run_id
    assert (run.status, run.stage, run.error_code, run.finished_at) == (
        "queued",
        "queued",
        None,
        None,
    )
    assert str(run.run_id) in caplog.text


async def test_a_start_whose_existence_check_fails_leaves_a_queued_run_with_no_code(
    session, users
) -> None:
    """When Temporal cannot answer either, the run stays queued with no code: the row
    an API crash after commit leaves, which a cancel can still finish."""
    definition_id = await _admitted_definition_id(session)
    unreachable = LostStartReplyClient(exists=RuntimeError("temporal unreachable"))

    with pytest.raises(PipelineWorkflowDispatchFailed):
        await start_run(
            session,
            unreachable,
            definition_id=definition_id,
            requested_by=users["admin"],
        )

    run = await session.scalar(sa.select(DatasetPipelineRun))
    assert run is not None
    assert (run.status, run.stage, run.error_code, run.finished_at) == (
        "queued",
        "queued",
        None,
        None,
    )


async def test_a_started_run_is_accepted_and_gains_no_code_when_the_check_fails(
    session, users
) -> None:
    """A worker that started the run before the existence check fails has proven the
    start landed: the run is returned as accepted, with no 503 and no write."""
    definition_id = await _admitted_definition_id(session)

    class StartedThenUnreachableClient(LostStartReplyClient):
        """Starts the run as the worker's prepare does, then loses the reply."""

        async def start(
            self,
            *,
            run_id: UUID,
            definition_id: UUID,
            definition: PipelineContract,
        ) -> str:
            """Let the worker start the run, then lose the reply."""
            del definition_id, definition
            await session.execute(
                sa.update(DatasetPipelineRun)
                .where(DatasetPipelineRun.run_id == run_id)
                .values(status="running", stage="prepare", started_at=sa.func.now())
                .execution_options(synchronize_session=False)
            )
            await session.commit()
            raise RuntimeError("start reply lost")

    returned = await start_run(
        session,
        StartedThenUnreachableClient(exists=RuntimeError("temporal unreachable")),
        definition_id=definition_id,
        requested_by=users["admin"],
    )

    assert returned.status == "running"
    run = await session.scalar(sa.select(DatasetPipelineRun))
    assert run is not None
    assert (run.status, run.error_code) == ("running", None)


async def test_a_finished_run_keeps_its_own_failure_when_the_check_fails(
    session, users
) -> None:
    """A worker that finishes the run before the existence check fails keeps its own
    failure; the unknown-start fact does not replace it."""
    definition_id = await _admitted_definition_id(session)

    class FinishingThenUnreachableClient(LostStartReplyClient):
        """Finishes the run as the worker would, then loses the reply."""

        async def start(
            self,
            *,
            run_id: UUID,
            definition_id: UUID,
            definition: PipelineContract,
        ) -> str:
            """Let the worker finish the run, then lose the reply."""
            del definition_id, definition
            await _finish_run(
                session,
                run_id,
                status="failed",
                error_code="catalog_task_count_drift",
                error_detail="drift",
            )
            raise RuntimeError("start reply lost")

    with pytest.raises(PipelineWorkflowDispatchFailed):
        await start_run(
            session,
            FinishingThenUnreachableClient(exists=RuntimeError("temporal unreachable")),
            definition_id=definition_id,
            requested_by=users["admin"],
        )

    run = await session.scalar(sa.select(DatasetPipelineRun))
    assert run is not None
    assert (run.status, run.error_code, run.error_detail) == (
        "failed",
        "catalog_task_count_drift",
        "drift",
    )


class MissingWorkflowClient(LostStartReplyClient):
    """Refuses cancellation as Temporal does for a workflow that never started."""

    async def cancel(self, *, workflow_id: str) -> None:
        """Fail the cancel with Temporal's not-found answer."""
        raise RuntimeError(f"workflow {workflow_id} not found")


class OutageThenMissingClient(LostStartReplyClient):
    """Refuses cancels; the first existence check fails and the next finds nothing."""

    def __init__(self) -> None:
        """Start with no existence check answered yet."""
        super().__init__(exists=False)
        self.checks = 0

    async def cancel(self, *, workflow_id: str) -> None:
        """Fail the cancel as a Temporal outage would."""
        raise RuntimeError(f"cancel of {workflow_id} unavailable")

    async def workflow_exists(self, *, workflow_id: str) -> bool:
        """Fail the first check, then find no workflow."""
        del workflow_id
        self.checks += 1
        if self.checks == 1:
            raise RuntimeError("temporal unreachable")
        return False


async def _orphaned_queued_run(session: AsyncSession, users) -> UUID:
    """Start a run whose reply and existence check both fail, as an API crash after
    commit leaves it; return its id."""
    definition_id = await _admitted_definition_id(session)
    with pytest.raises(PipelineWorkflowDispatchFailed):
        await start_run(
            session,
            LostStartReplyClient(exists=RuntimeError("temporal unreachable")),
            definition_id=definition_id,
            requested_by=users["admin"],
        )
    run = await session.scalar(sa.select(DatasetPipelineRun))
    assert run is not None
    assert run.status == "queued"
    return run.run_id


async def test_cancelling_an_orphaned_queued_run_ends_it_cancelled(
    session, users
) -> None:
    """Temporal has no workflow for the lost start, so cancelling finishes the run as
    cancelled instead of asking for a retry that can never succeed."""
    run_id = await _orphaned_queued_run(session, users)

    returned = await request_cancel(
        session, MissingWorkflowClient(exists=False), run_id=run_id
    )

    assert (returned.status, returned.error_code) == ("cancelled", None)
    assert returned.finished_at is not None


async def test_a_worker_write_after_a_cancelled_orphan_is_refused(
    session, users
) -> None:
    """Once the cancel finishes the run, the worker's first stage write is refused and
    the row stays as the cancel left it."""
    run_id = await _orphaned_queued_run(session, users)
    await request_cancel(session, MissingWorkflowClient(exists=False), run_id=run_id)
    run = await session.scalar(sa.select(DatasetPipelineRun))
    assert run is not None
    before = (run.status, run.stage, run.error_code, run.finished_at)

    late = await session.execute(
        sa.update(DatasetPipelineRun)
        .where(
            DatasetPipelineRun.run_id == run.run_id,
            run_write_rule({"stage": "prepare"}),
        )
        .values(stage="prepare")
        .execution_options(synchronize_session=False)
    )
    await session.commit()
    await session.refresh(run)

    assert late.rowcount == 0
    assert (run.status, run.stage, run.error_code, run.finished_at) == before


async def test_cancelling_an_orphan_whose_check_fails_keeps_the_failure(
    session, users
) -> None:
    """When the existence check fails too, cancel keeps its dispatch-failure result."""
    run_id = await _orphaned_queued_run(session, users)

    with pytest.raises(PipelineCancellationDispatchFailed):
        await request_cancel(
            session,
            MissingWorkflowClient(exists=RuntimeError("temporal unreachable")),
            run_id=run_id,
        )

    run = await session.scalar(sa.select(DatasetPipelineRun))
    assert run is not None
    assert (run.status, run.error_code) == (
        "cancel_requested",
        "cancellation_dispatch_failed",
    )


async def test_a_cancel_retry_after_a_transient_failure_still_ends_the_orphan_cancelled(
    session, users
) -> None:
    """A cancel that fails while Temporal is down keeps the run cancel_requested; the
    retry asks Temporal again and finishes the never-started run as cancelled."""
    run_id = await _orphaned_queued_run(session, users)
    client = OutageThenMissingClient()

    with pytest.raises(PipelineCancellationDispatchFailed):
        await request_cancel(session, client, run_id=run_id)
    run = await session.scalar(sa.select(DatasetPipelineRun))
    assert run is not None
    assert (run.status, run.error_code) == (
        "cancel_requested",
        "cancellation_dispatch_failed",
    )

    returned = await request_cancel(session, client, run_id=run_id)

    assert (returned.status, returned.error_code) == ("cancelled", None)
    assert client.checks == 2


async def test_cancelling_a_started_run_whose_workflow_is_missing_does_not_finish_it(
    session, users
) -> None:
    """A run the worker has started is never finished as cancelled, even when Temporal
    reports no workflow; the cancel failure surfaces as it does for any run."""
    run_id = await _orphaned_queued_run(session, users)
    await session.execute(
        sa.update(DatasetPipelineRun)
        .where(DatasetPipelineRun.run_id == run_id)
        .values(status="running", stage="prepare", started_at=sa.func.now())
        .execution_options(synchronize_session=False)
    )
    await session.commit()

    with pytest.raises(PipelineCancellationDispatchFailed):
        await request_cancel(
            session, MissingWorkflowClient(exists=False), run_id=run_id
        )

    run = await session.scalar(sa.select(DatasetPipelineRun))
    assert run is not None
    assert (run.status, run.finished_at) == ("cancel_requested", None)
