"""The dataset run's write rule, run through the activities on a copy of its table."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import asynccontextmanager
from types import SimpleNamespace
from uuid import uuid4

import pytest
import sqlalchemy as sa
from temporalio.exceptions import ApplicationError
from test_dataset_activities import _workflow_input

from ge_api.db.tables import DatasetPipelineRun
from ge_orchestrator.dataset_activities import (
    DatasetActivities,
    DatasetCancellationInput,
    DatasetFailureInput,
)
from ge_orchestrator.dataset_workflow import DatasetWorkflowInput, PublishResult


class _SqliteSession:
    """Runs the activities' run writes on an in-memory SQLite copy of the run table."""

    def __init__(self, connection: sa.Connection) -> None:
        """Hold the connection to the copy."""
        self.connection = connection

    async def execute(self, statement):
        """Run the statement on the copy."""
        return self.connection.execute(statement)

    async def scalar(self, statement):
        """Run the query on the copy and return its single value."""
        return self.connection.scalar(statement)


@pytest.fixture
def run_table(monkeypatch: pytest.MonkeyPatch):
    """Store one run in an in-memory SQLite copy of its table for the activities;
    Postgres re-checks a waiting UPDATE's WHERE on the new row under READ COMMITTED."""
    table = DatasetPipelineRun.__table__
    names = ("run_id", "stage", "status", "finished_at", "task_total")
    names += ("publication_dataset_id", "error_code", "error_detail")
    copy = sa.Table(
        table.name, sa.MetaData(), *(sa.Column(n, table.c[n].type) for n in names)
    )
    engine = sa.create_engine("sqlite://", poolclass=sa.pool.StaticPool)
    with engine.connect() as connection:
        copy.create(connection)

        @asynccontextmanager
        async def sqlite_session(settings):
            """Yield a session over the copy."""
            del settings
            yield _SqliteSession(connection)

        monkeypatch.setattr(
            "ge_orchestrator.dataset_activities.session_scope", sqlite_session
        )

        def store(**row: object) -> Callable[[], dict[str, object]]:
            """Insert the run and return a reader for it."""
            connection.execute(sa.insert(copy).values(**row))
            return lambda: dict(connection.execute(sa.select(copy)).mappings().one())

        yield store
    engine.dispose()


async def test_a_late_earlier_stage_write_never_moves_an_open_run_back(
    run_table,
) -> None:
    """A late attempt of a stage the open run has passed fails non-retryably, and the
    run keeps its stage and the facts written with it."""
    run_id = uuid4()
    stored = run_table(
        run_id=run_id, stage="publish", status="running", finished_at=None
    )
    activities = DatasetActivities(settings=SimpleNamespace())  # type: ignore[arg-type]

    with pytest.raises(ApplicationError) as raised:
        await activities._update(str(run_id), stage="classify", task_total=1)

    assert raised.value.type == "pipeline_run_stage_passed"
    assert raised.value.non_retryable
    assert (stored()["stage"], stored()["task_total"]) == ("publish", None)


async def test_a_retry_of_the_current_stage_still_writes(run_table) -> None:
    """A stage may write again, as a retry or a second write does, and move forward."""
    run_id = uuid4()
    stored = run_table(
        run_id=run_id, stage="curate", status="running", finished_at=None
    )
    activities = DatasetActivities(settings=SimpleNamespace())  # type: ignore[arg-type]

    await activities._update(str(run_id), stage="curate", task_total=2)
    assert (stored()["stage"], stored()["task_total"]) == ("curate", 2)
    await activities._update(str(run_id), stage="classify")
    assert stored()["stage"] == "classify"


@pytest.mark.parametrize(
    ("status", "kept"),
    [("queued", "running"), ("cancel_requested", "cancel_requested")],
)
async def test_the_first_write_on_a_new_run_lands(
    run_table, status: str, kept: str
) -> None:
    """Prepare's write moves a queued run to its first stage and keeps a cancel the
    run already asked for."""
    run_id = uuid4()
    stored = run_table(run_id=run_id, stage="queued", status=status, finished_at=None)
    activities = DatasetActivities(settings=SimpleNamespace())  # type: ignore[arg-type]

    await activities._update(
        str(run_id),
        status="running",
        stage="prepare",
        preserve_cancel_requested=True,
    )

    assert (stored()["stage"], stored()["status"]) == ("prepare", kept)


async def test_a_late_stage_write_never_moves_a_finished_run(run_table) -> None:
    """Once cleanup finishes a run, a stage write a late attempt sends fails
    non-retryably and the run keeps its complete stage and succeeded status."""
    run_id = uuid4()
    stored = run_table(
        run_id=run_id, stage="replay", status="running", finished_at=None
    )
    activities = DatasetActivities(settings=SimpleNamespace())  # type: ignore[arg-type]
    request = _workflow_input(run_id=str(run_id), definition_id=str(uuid4()))
    await activities.cleanup(request)
    assert (stored()["stage"], stored()["status"]) == ("complete", "succeeded")

    with pytest.raises(ApplicationError) as caught:
        await activities._update(str(run_id), stage="curate", task_total=1)

    assert caught.value.type == "pipeline_run_finished"
    assert caught.value.non_retryable
    assert (stored()["stage"], stored()["status"]) == ("complete", "succeeded")


async def test_a_late_forward_write_never_moves_a_failed_run(run_table) -> None:
    """A failed run keeps the stage it failed in, so a late attempt's forward stage
    write passes the stage order; the finished-run guard still refuses it."""
    run_id = uuid4()
    stored = run_table(
        run_id=run_id, stage="classify", status="running", finished_at=None
    )
    activities = DatasetActivities(settings=SimpleNamespace())  # type: ignore[arg-type]
    await activities.mark_failed(
        DatasetFailureInput(
            run_id=str(run_id),
            definition_id=str(uuid4()),
            error_code="classify_failed",
            error_detail="failed",
        )
    )

    with pytest.raises(ApplicationError) as caught:
        await activities._update(str(run_id), stage="publish")

    assert caught.value.type == "pipeline_run_finished"
    assert (stored()["stage"], stored()["status"]) == ("classify", "failed")


async def test_a_cancel_after_cleanup_leaves_the_run_succeeded(run_table) -> None:
    """The first terminal write wins: a cancel finalized after cleanup does nothing."""
    run_id = uuid4()
    stored = run_table(
        run_id=run_id, stage="replay", status="running", finished_at=None
    )
    activities = DatasetActivities(settings=SimpleNamespace())  # type: ignore[arg-type]
    await activities.cleanup(
        _workflow_input(run_id=str(run_id), definition_id=str(uuid4()))
    )
    finished = stored()["finished_at"]

    await activities.mark_cancelled(DatasetCancellationInput(run_id=str(run_id)))

    assert (stored()["status"], stored()["finished_at"]) == ("succeeded", finished)


async def test_a_failure_marked_after_success_leaves_the_run_succeeded(
    run_table,
) -> None:
    """A reset that replays a succeeded run ends in mark_failed, which leaves the run's
    result and its error fields as they were."""
    run_id = uuid4()
    stored = run_table(
        run_id=run_id, stage="replay", status="running", finished_at=None
    )
    activities = DatasetActivities(settings=SimpleNamespace())  # type: ignore[arg-type]
    await activities.cleanup(
        _workflow_input(run_id=str(run_id), definition_id=str(uuid4()))
    )

    await activities.mark_failed(
        DatasetFailureInput(
            run_id=str(run_id),
            definition_id=str(uuid4()),
            error_code="pipeline_run_finished",
        )
    )

    assert (stored()["status"], stored()["error_code"]) == ("succeeded", None)


async def test_a_retried_cleanup_is_a_no_op(run_table) -> None:
    """A cleanup retried after its write landed succeeds and keeps the first write."""
    run_id = uuid4()
    stored = run_table(
        run_id=run_id, stage="replay", status="running", finished_at=None
    )
    activities = DatasetActivities(settings=SimpleNamespace())  # type: ignore[arg-type]
    request = _workflow_input(run_id=str(run_id), definition_id=str(uuid4()))
    await activities.cleanup(request)
    finished = stored()["finished_at"]

    await activities.cleanup(request)

    assert (stored()["status"], stored()["finished_at"]) == ("succeeded", finished)


async def test_a_cancel_during_publish_keeps_the_publication_link(
    monkeypatch: pytest.MonkeyPatch, run_table
) -> None:
    """A cancel finalized while publish commits leaves the run cancelled and still
    linked to the publication it made: a write of facts alone is not refused."""
    run_id = uuid4()
    dataset_id = uuid4()
    stored = run_table(
        run_id=run_id, stage="classify", status="running", finished_at=None
    )
    activities = DatasetActivities(settings=SimpleNamespace())  # type: ignore[arg-type]

    async def context(request: DatasetWorkflowInput) -> SimpleNamespace:
        """The publish stage's context; publication is stubbed below."""
        del request
        return SimpleNamespace()

    async def publish_once(context: object, run: str) -> PublishResult:
        """Commit the publication after the cancel has finished the run."""
        del context
        await activities.mark_cancelled(DatasetCancellationInput(run_id=run))
        return PublishResult(status="accepted", dataset_id=str(dataset_id))

    monkeypatch.setattr(activities, "_context", context)
    monkeypatch.setattr(activities, "_publish_once", publish_once)
    request = _workflow_input(run_id=str(run_id), definition_id=str(uuid4()))

    await activities.publish(request)

    assert (stored()["stage"], stored()["status"]) == ("complete", "cancelled")
    assert stored()["publication_dataset_id"] == dataset_id


async def test_the_first_running_write_clears_dispatch_unknown(run_table) -> None:
    """The worker's first running write proves the start landed, so it clears the
    `dispatch_unknown` a lost start reply left on the run."""
    run_id = uuid4()
    stored = run_table(
        run_id=run_id,
        stage="queued",
        status="queued",
        finished_at=None,
        error_code="dispatch_unknown",
    )
    activities = DatasetActivities(settings=SimpleNamespace())  # type: ignore[arg-type]

    await activities._update(
        str(run_id), preserve_cancel_requested=True, status="running", stage="prepare"
    )

    row = stored()
    assert (row["status"], row["stage"], row["error_code"]) == (
        "running",
        "prepare",
        None,
    )


async def test_the_first_running_write_keeps_any_other_code(run_table) -> None:
    """Only `dispatch_unknown` is cleared; another code on the run stays."""
    run_id = uuid4()
    stored = run_table(
        run_id=run_id,
        stage="queued",
        status="queued",
        finished_at=None,
        error_code="cancellation_dispatch_failed",
    )
    activities = DatasetActivities(settings=SimpleNamespace())  # type: ignore[arg-type]

    await activities._update(
        str(run_id), preserve_cancel_requested=True, status="running", stage="prepare"
    )

    assert stored()["error_code"] == "cancellation_dispatch_failed"
