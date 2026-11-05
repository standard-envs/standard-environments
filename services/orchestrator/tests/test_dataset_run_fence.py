"""A timed-out attempt's late run-row write must not undo what its retry recorded."""

from __future__ import annotations

import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from temporalio.exceptions import ApplicationError

import ge_api.testing as db_fixtures
from ge_api.db.tables import DatasetPipelineDefinition, DatasetPipelineRun
from ge_orchestrator.dataset_activities import _RUN_STAGES, DatasetActivities
from ge_orchestrator.dataset_workflow import (
    DatasetCancellationInput,
    DatasetFailureInput,
)

#: The API suite's migrated test database and user rows, shared rather than rebuilt.
database_url = db_fixtures.database_url
migrated_database = db_fixtures.migrated_database
engine = db_fixtures.engine
session = db_fixtures.session
users = db_fixtures.users


def _digest(text: str) -> str:
    """A digest in the shape the table's digest checks accept."""
    return f"sha256:{sha256(text.encode()).hexdigest()}"


async def _run_at(
    session: AsyncSession,
    users: dict[str, str],
    status: str,
    stage: str,
    error_code: str | None = None,
) -> UUID:
    """Insert a run that its latest attempt has left at `status` and `stage`."""
    definition = DatasetPipelineDefinition(
        definition_id=uuid4(),
        catalog_dataset_id="example/a",
        dataset_root="example/a",
        tasks_path="example/a/tasks",
        manifest_path="example/a/tasks/dataset.toml",
        task_index_path="example/a/task-index.json",
        source_id="example/source",
        source_revision="release-1",
        family="example",
        readiness="runnable",
        task_count=1,
        adapter_name="catalog-adoption",
        adapter_version="1",
        mapping_digest=_digest("mapping"),
        catalog_digest=_digest("catalog"),
        blocked_reasons=[],
    )
    session.add(definition)
    await session.flush()
    run_id = uuid4()
    session.add(
        DatasetPipelineRun(
            run_id=run_id,
            definition_id=definition.definition_id,
            workflow_id=f"dataset-publish-{run_id}",
            status=status,
            stage=stage,
            requested_by=users["admin"],
            conversion_identity=_digest(str(run_id)),
            error_code=error_code,
        )
    )
    await session.flush()
    return run_id


def _activities(
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    envelopes: Path | None = None,
) -> DatasetActivities:
    """Dataset activities whose run-row writes go to the test's own session; a
    pipeline activity also needs `envelopes`, where its run lock goes."""

    @asynccontextmanager
    async def test_session_scope(settings) -> AsyncIterator[AsyncSession]:
        """Hand out the rolled-back test session the way `session_scope` would."""
        del settings
        yield session
        await session.flush()

    monkeypatch.setattr(
        "ge_orchestrator.dataset_activities.session_scope", test_session_scope
    )
    return DatasetActivities(
        settings=SimpleNamespace(dataset_envelope_root=envelopes)  # type: ignore[arg-type]
    )


async def _status_and_stage(session: AsyncSession, run_id: UUID) -> tuple[str, str]:
    """The row as the database holds it, not as the session cached it."""
    row = (
        await session.execute(
            sa.select(DatasetPipelineRun.status, DatasetPipelineRun.stage).where(
                DatasetPipelineRun.run_id == run_id
            )
        )
    ).one()
    return row.status, row.stage


#: The order `DatasetPublishWorkflow.run` reaches the stages in; the fence ranks by it.
_WORKFLOW_ORDER = (
    "queued",
    "prepare",
    "convert",
    "curate",
    "classify",
    "publish",
    "verify",
    "replay",
    "cleanup",
    "complete",
)


def test_the_fence_ranks_stages_in_workflow_order() -> None:
    """The fence's order is the workflow's, over exactly the stages the table allows."""
    constraint = next(
        item
        for item in DatasetPipelineRun.__table__.constraints
        if isinstance(item, sa.CheckConstraint) and "stage_closed" in str(item.name)
    )
    allowed = re.findall(r"'([a-z]+)'", str(constraint.sqltext))

    assert _RUN_STAGES == _WORKFLOW_ORDER
    assert sorted(allowed) == sorted(_WORKFLOW_ORDER)


@pytest.mark.parametrize(
    ("earlier", "later"),
    list(zip(_WORKFLOW_ORDER[1:-1], _WORKFLOW_ORDER[2:], strict=True)),
    ids=lambda stage: stage,
)
async def test_a_late_write_never_moves_the_run_back_a_stage(
    session: AsyncSession,
    users: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    earlier: str,
    later: str,
) -> None:
    """At every boundary, a late write of the earlier stage leaves the run in place."""
    run_id = await _run_at(session, users, "running", later)
    activities = _activities(session, monkeypatch)

    with pytest.raises(ApplicationError) as caught:
        await activities._update(str(run_id), at_stage=earlier, stage=earlier)

    assert caught.value.type == "dataset_attempt_superseded"
    assert await _status_and_stage(session, run_id) == ("running", later)


@pytest.mark.parametrize(
    ("status", "stage", "at_stage", "late_write"),
    [
        # A late prepare must not reopen a run its retry finished.
        (
            "succeeded",
            "complete",
            "prepare",
            {
                "preserve_cancel_requested": True,
                "status": "running",
                "stage": "prepare",
            },
        ),
        # A late curate must not move a run back from the stage its retry reached.
        (
            "running",
            "classify",
            "curate",
            {"stage": "curate", "manifest_digest": _digest("m")},
        ),
        # A late write naming no stage still cannot touch a finished run.
        ("failed", "publish", "publish", {"publication_dataset_id": None}),
        # Nor an unfinished run its retry moved past the writer's stage.
        ("running", "verify", "publish", {"publication_dataset_id": None}),
        ("running", "replay", "publish", {"publication_dataset_id": None}),
        ("running", "classify", "curate", {"admission_report": None}),
        # A late cleanup must not turn a cancelled run into a succeeded one.
        (
            "cancelled",
            "complete",
            "cleanup",
            {"stage": "complete", "status": "succeeded"},
        ),
    ],
)
async def test_a_timed_out_attempts_late_write_is_refused(
    session: AsyncSession,
    users: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    status: str,
    stage: str,
    at_stage: str,
    late_write: dict[str, object],
) -> None:
    """The retry already moved the run on, so the stale attempt's write is refused."""
    run_id = await _run_at(session, users, status, stage)
    activities = _activities(session, monkeypatch)

    with pytest.raises(ApplicationError) as caught:
        await activities._update(str(run_id), at_stage=at_stage, **late_write)  # type: ignore[arg-type]

    assert caught.value.type == "dataset_attempt_superseded"
    assert caught.value.non_retryable is True
    assert await _status_and_stage(session, run_id) == (status, stage)


@pytest.mark.parametrize(
    ("status", "stage", "at_stage", "write", "after"),
    [
        # A retry of the current stage rewrites it.
        ("running", "curate", "curate", {"stage": "curate"}, ("running", "curate")),
        # The next stage moves the run on.
        (
            "running",
            "curate",
            "classify",
            {"stage": "classify"},
            ("running", "classify"),
        ),
        # A stage-less write from the run's own stage lands.
        (
            "running",
            "publish",
            "publish",
            {"publication_dataset_id": None},
            ("running", "publish"),
        ),
        # A cancel requested mid-publish is still finalized.
        (
            "cancel_requested",
            "publish",
            None,
            {"stage": "complete", "status": "cancelled"},
            ("cancelled", "complete"),
        ),
    ],
)
async def test_the_current_attempt_still_writes(
    session: AsyncSession,
    users: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    status: str,
    stage: str,
    at_stage: str | None,
    write: dict[str, object],
    after: tuple[str, str],
) -> None:
    """The fence refuses only an attempt the run has moved past."""
    run_id = await _run_at(session, users, status, stage)
    activities = _activities(session, monkeypatch)

    await activities._update(str(run_id), at_stage=at_stage, **write)

    assert await _status_and_stage(session, run_id) == after


@pytest.mark.parametrize(
    ("status", "finalizer"),
    [
        ("cancelled", "mark_failed"),
        ("failed", "mark_cancelled"),
        # A retried finalizer whose first attempt landed finds nothing to do.
        ("failed", "mark_failed"),
        ("succeeded", "cleanup"),
    ],
)
async def test_a_finalizer_keeps_the_status_a_run_already_finished_with(
    session: AsyncSession,
    users: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    status: str,
    finalizer: str,
) -> None:
    """A run finished another way stays so, and the finalizer does not raise."""
    run_id = await _run_at(session, users, status, "complete")
    activities = _activities(session, monkeypatch, tmp_path)

    if finalizer == "mark_failed":
        await activities.mark_failed(
            DatasetFailureInput(
                run_id=str(run_id), definition_id=str(uuid4()), error_code="late"
            )
        )
    elif finalizer == "cleanup":
        await activities.cleanup(SimpleNamespace(run_id=str(run_id)))  # type: ignore[arg-type]
    else:
        await activities.mark_cancelled(DatasetCancellationInput(run_id=str(run_id)))

    assert await _status_and_stage(session, run_id) == (status, "complete")


async def test_a_finalizer_never_replaces_a_finished_runs_error_code(
    session: AsyncSession, users: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A dispatch failure the API recorded survives the late workflow's own failure."""
    run_id = await _run_at(
        session, users, "failed", "queued", error_code="workflow_dispatch_failed"
    )
    activities = _activities(session, monkeypatch)

    await activities.mark_failed(
        DatasetFailureInput(
            run_id=str(run_id),
            definition_id=str(uuid4()),
            error_code="dataset_attempt_superseded",
        )
    )

    error_code = await session.scalar(
        sa.select(DatasetPipelineRun.error_code).where(
            DatasetPipelineRun.run_id == run_id
        )
    )
    assert error_code == "workflow_dispatch_failed"


async def test_a_write_to_a_missing_run_is_still_named_missing(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A run that does not exist is not reported as a superseded attempt."""
    activities = _activities(session, monkeypatch)

    with pytest.raises(ApplicationError) as caught:
        await activities._update(str(uuid4()), at_stage="curate", stage="curate")

    assert caught.value.type == "pipeline_run_missing"
