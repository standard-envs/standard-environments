from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from types import SimpleNamespace
from uuid import UUID

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from test_dataset_pipelines_api import _admitted_entry, _finish_run, _snapshot

from ge_api.db.tables import DatasetPipelineDefinition, DatasetPipelineRun
from ge_api.db.tables.dataset_pipelines import run_write_rule
from ge_api.services.dataset_pipelines import (
    PipelineCancellationDispatchFailed,
    PipelineWorkflowClosed,
    PipelineWorkflowDispatchFailed,
    PipelineWorkflowMissing,
    PipelineWorkflowRefused,
    replace_catalog_snapshot,
    request_cancel,
    start_run,
)
from ge_core.dataset_pipeline import (
    DatasetPipelineDefinition as PipelineContract,
)
from ge_orchestrator.dataset_activities import DatasetActivities
from ge_orchestrator.dataset_workflow import (
    DatasetCancellationInput,
    DatasetWorkflowInput,
)

#: A hook a fake Temporal call runs before it answers, given the run id.
Hook = Callable[[UUID], Awaitable[None]]


class ScriptedClient:
    """Answers each start, cancel and describe from its script, in order: None is a
    success, an exception is raised; a hook runs first, as a racing worker would."""

    def __init__(
        self,
        *,
        starts: list[Exception | None] | None = None,
        cancels: list[Exception | None] | None = None,
        closes: list[str | Exception | None] | None = None,
        on_start: Hook | None = None,
        on_cancel: Hook | None = None,
        session: AsyncSession | None = None,
    ) -> None:
        """Hold the scripted answers and hooks; record each call and whether a
        transaction was open on `session` at it."""
        self.starts = list(starts or [])
        self.cancels = list(cancels or [])
        self.closes = list(closes or [])
        self.on_start = on_start
        self.on_cancel = on_cancel
        self.session = session
        self.calls: list[str] = []
        self.open_at_call: list[bool] = []

    def _record(self, call: str) -> None:
        """Record the call, and the transaction state when a session is watched."""
        self.calls.append(call)
        if self.session is not None:
            self.open_at_call.append(self.session.in_transaction())

    async def start(
        self,
        *,
        run_id: UUID,
        definition_id: UUID,
        definition: PipelineContract,
    ) -> str:
        """Answer the next scripted start for the run's workflow."""
        del definition_id, definition
        self._record("start")
        if self.on_start is not None:
            await self.on_start(run_id)
        answer = self.starts.pop(0)
        if answer is not None:
            raise answer
        return f"dataset-publish-{run_id}"

    async def cancel(self, *, workflow_id: str) -> None:
        """Answer the next scripted cancel."""
        self._record("cancel")
        if self.on_cancel is not None:
            await self.on_cancel(UUID(workflow_id.removeprefix("dataset-publish-")))
        answer = self.cancels.pop(0)
        if answer is not None:
            raise answer

    async def closed_status(self, *, workflow_id: str) -> str | None:
        """Answer the next scripted describe: a close status, or None while running,
        which an unscripted describe also finds."""
        del workflow_id
        self._record("closed_status")
        answer = self.closes.pop(0) if self.closes else None
        if isinstance(answer, Exception):
            raise answer
        return answer


def _lost() -> RuntimeError:
    """A start or cancel whose reply never came back."""
    return RuntimeError("reply lost")


def _missing() -> PipelineWorkflowMissing:
    """Temporal's answer to a cancel when it holds no execution under the id."""
    return PipelineWorkflowMissing("dataset-publish-x")


def _closed() -> PipelineWorkflowClosed:
    """Temporal's answer to a start when the id's one execution has already closed."""
    return PipelineWorkflowClosed("dataset-publish-x")


async def _admitted_definition_id(session: AsyncSession) -> UUID:
    """Admit one runnable definition and return its id."""
    entry = _admitted_entry("example/ready", manifest="ready/tasks/dataset.toml")
    await replace_catalog_snapshot(session, _snapshot(entry))
    definition = await session.scalar(sa.select(DatasetPipelineDefinition))
    assert definition is not None
    return definition.definition_id


async def _only_run(session: AsyncSession) -> DatasetPipelineRun:
    """The one run the test made, read fresh."""
    run = await session.scalar(sa.select(DatasetPipelineRun))
    assert run is not None
    await session.refresh(run)
    return run


async def _worker_starts(session: AsyncSession, run_id: UUID) -> None:
    """Commit the worker's first stage write, keeping a recorded cancel like prepare."""
    await session.execute(
        sa.update(DatasetPipelineRun)
        .where(DatasetPipelineRun.run_id == run_id)
        .values(
            status=sa.case(
                (DatasetPipelineRun.status == "cancel_requested", "cancel_requested"),
                else_="running",
            ),
            stage="prepare",
            started_at=sa.func.now(),
        )
        .execution_options(synchronize_session=False)
    )
    await session.commit()


async def test_a_refused_start_fails_its_run_for_good(session, users) -> None:
    """A start Temporal refused has no execution and none can land: the run is failed,
    with no second start."""
    definition_id = await _admitted_definition_id(session)
    client = ScriptedClient(starts=[PipelineWorkflowRefused("invalid argument")])

    with pytest.raises(PipelineWorkflowDispatchFailed):
        await start_run(
            session, client, definition_id=definition_id, requested_by=users["admin"]
        )

    run = await _only_run(session)
    assert (run.status, run.stage, run.error_code) == (
        "failed",
        "queued",
        "workflow_dispatch_failed",
    )
    assert run.finished_at is not None
    assert client.calls == ["start"]


async def test_a_late_worker_write_after_a_refused_start_is_refused(
    session, users
) -> None:
    """A worker write that reaches a run whose start was refused finds it finished, so
    the row stays exactly as the failure left it."""
    definition_id = await _admitted_definition_id(session)
    with pytest.raises(PipelineWorkflowDispatchFailed):
        await start_run(
            session,
            ScriptedClient(starts=[PipelineWorkflowRefused("invalid argument")]),
            definition_id=definition_id,
            requested_by=users["admin"],
        )
    run = await _only_run(session)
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


async def test_a_lost_start_reply_is_resolved_by_the_same_start_attaching(
    session, users, caplog
) -> None:
    """The second start attaches to the execution the first one may have made, so the
    run is accepted, queued and unfinished, and never failed."""
    definition_id = await _admitted_definition_id(session)
    client = ScriptedClient(starts=[_lost(), None])

    with caplog.at_level(logging.WARNING):
        accepted = await start_run(
            session, client, definition_id=definition_id, requested_by=users["admin"]
        )

    run = await _only_run(session)
    assert run.run_id == accepted.run_id
    assert (run.status, run.stage, run.error_code, run.finished_at) == (
        "queued",
        "queued",
        None,
        None,
    )
    assert client.calls == ["start", "start"]
    assert str(run.run_id) in caplog.text


async def test_a_lost_reply_whose_second_start_is_refused_leaves_the_run_queued(
    session, users
) -> None:
    """A refused second start says nothing of the first, which may have landed: the run
    stays queued with no code, as when Temporal cannot answer."""
    definition_id = await _admitted_definition_id(session)
    client = ScriptedClient(
        starts=[_lost(), PipelineWorkflowRefused("permission denied")]
    )

    with pytest.raises(PipelineWorkflowDispatchFailed):
        await start_run(
            session, client, definition_id=definition_id, requested_by=users["admin"]
        )

    run = await _only_run(session)
    assert (run.status, run.error_code, run.finished_at) == ("queued", None, None)


async def test_a_run_the_worker_started_before_a_refused_second_start_is_accepted(
    session, users
) -> None:
    """The first start landed and the worker started the run, so a refused second start
    is no failure: the run is returned as accepted, with no code."""
    definition_id = await _admitted_definition_id(session)
    starts: list[UUID] = []

    async def worker_starts_on_second(run_id: UUID) -> None:
        """Start the run as the worker would, while the second start is in flight."""
        starts.append(run_id)
        if len(starts) == 2:
            await _worker_starts(session, run_id)

    client = ScriptedClient(
        starts=[_lost(), PipelineWorkflowRefused("permission denied")],
        on_start=worker_starts_on_second,
    )

    returned = await start_run(
        session, client, definition_id=definition_id, requested_by=users["admin"]
    )

    assert (returned.status, returned.error_code, returned.finished_at) == (
        "running",
        None,
        None,
    )


async def test_a_lost_reply_whose_execution_already_closed_is_accepted(
    session, users
) -> None:
    """The second start finds the run's one execution closed: the start landed and ran,
    so the run is accepted with no 503 and no write."""
    definition_id = await _admitted_definition_id(session)

    returned = await start_run(
        session,
        ScriptedClient(starts=[_lost(), _closed()]),
        definition_id=definition_id,
        requested_by=users["admin"],
    )

    assert (returned.status, returned.error_code, returned.finished_at) == (
        "queued",
        None,
        None,
    )


async def test_a_first_start_that_finds_the_execution_closed_is_accepted(
    session, users
) -> None:
    """A cancel's own start made and closed the run's execution before this start: the
    start is accepted at once, with no second start and no 503."""
    definition_id = await _admitted_definition_id(session)
    client = ScriptedClient(starts=[_closed(), _lost()])

    returned = await start_run(
        session, client, definition_id=definition_id, requested_by=users["admin"]
    )

    assert client.calls == ["start"]
    assert (returned.run_id, returned.error_code) == (
        (await _only_run(session)).run_id,
        None,
    )


async def test_a_mismatched_workflow_whose_cancel_fails_still_fails_the_run(
    session, users
) -> None:
    """The run is failed before the stray workflow is cancelled, so a failing cancel
    cannot leave it queued."""
    definition_id = await _admitted_definition_id(session)

    class StrayStart(ScriptedClient):
        """Starts a workflow under another id, then cannot cancel it."""

        async def start(
            self, *, run_id: UUID, definition_id: UUID, definition: PipelineContract
        ) -> str:
            """Answer with a workflow id that is not the run's."""
            del run_id, definition_id, definition
            return "unexpected-workflow"

    with pytest.raises(RuntimeError, match="reply lost"):
        await start_run(
            session,
            StrayStart(cancels=[_lost()]),
            definition_id=definition_id,
            requested_by=users["admin"],
        )

    run = await _only_run(session)
    assert (run.status, run.error_code) == ("failed", "workflow_dispatch_failed")


async def test_a_start_whose_second_start_fails_leaves_a_queued_run_with_no_code(
    session, users
) -> None:
    """When Temporal cannot answer either start, the run stays queued with no code: the
    row an API crash after commit leaves, which a cancel can still finish."""
    definition_id = await _admitted_definition_id(session)

    with pytest.raises(PipelineWorkflowDispatchFailed):
        await start_run(
            session,
            ScriptedClient(starts=[_lost(), _lost()]),
            definition_id=definition_id,
            requested_by=users["admin"],
        )

    run = await _only_run(session)
    assert (run.status, run.stage, run.error_code, run.finished_at) == (
        "queued",
        "queued",
        None,
        None,
    )


async def test_a_started_run_is_accepted_and_gains_no_code_when_both_starts_fail(
    session, users
) -> None:
    """A worker that started the run before both starts failed has proven the start
    landed: the run is returned as accepted, with no 503 and no write."""
    definition_id = await _admitted_definition_id(session)
    started: list[UUID] = []

    async def worker_starts_once(run_id: UUID) -> None:
        """Start the run as the worker's prepare does, on the first start only."""
        if not started:
            started.append(run_id)
            await _worker_starts(session, run_id)

    returned = await start_run(
        session,
        ScriptedClient(starts=[_lost(), _lost()], on_start=worker_starts_once),
        definition_id=definition_id,
        requested_by=users["admin"],
    )

    assert returned.status == "running"
    run = await _only_run(session)
    assert (run.status, run.error_code) == ("running", None)


async def test_a_finished_run_keeps_its_own_failure_when_both_starts_fail(
    session, users
) -> None:
    """A worker that finishes the run before both starts fail keeps its own failure."""
    definition_id = await _admitted_definition_id(session)

    async def worker_fails(run_id: UUID) -> None:
        """Finish the run as the worker's mark_failed would."""
        await _finish_run(
            session,
            run_id,
            status="failed",
            error_code="catalog_task_count_drift",
            error_detail="drift",
        )

    with pytest.raises(PipelineWorkflowDispatchFailed):
        await start_run(
            session,
            ScriptedClient(starts=[_lost(), _lost()], on_start=worker_fails),
            definition_id=definition_id,
            requested_by=users["admin"],
        )

    run = await _only_run(session)
    assert (run.status, run.error_code, run.error_detail) == (
        "failed",
        "catalog_task_count_drift",
        "drift",
    )


async def test_a_worker_start_landing_during_the_second_start_is_accepted(
    session, users
) -> None:
    """The first reply is lost and the worker starts the run while the second start is
    in flight: the run is accepted with the worker's state, never failed."""
    definition_id = await _admitted_definition_id(session)
    calls: list[UUID] = []

    async def worker_starts_on_second(run_id: UUID) -> None:
        """Land the worker's first stage write during the second start."""
        calls.append(run_id)
        if len(calls) == 2:
            await _worker_starts(session, run_id)

    returned = await start_run(
        session,
        ScriptedClient(starts=[_lost(), None], on_start=worker_starts_on_second),
        definition_id=definition_id,
        requested_by=users["admin"],
    )

    run = await _only_run(session)
    assert run.run_id == returned.run_id
    assert (run.status, run.stage, run.error_code, run.finished_at) == (
        "running",
        "prepare",
        None,
        None,
    )


async def _orphaned_queued_run(session: AsyncSession, users) -> UUID:
    """Start a run whose two starts both fail, as an API crash after commit leaves it;
    return its id."""
    definition_id = await _admitted_definition_id(session)
    with pytest.raises(PipelineWorkflowDispatchFailed):
        await start_run(
            session,
            ScriptedClient(starts=[_lost(), _lost()]),
            definition_id=definition_id,
            requested_by=users["admin"],
        )
    run = await _only_run(session)
    assert run.status == "queued"
    return run.run_id


def _worker_activities(session: AsyncSession, monkeypatch) -> DatasetActivities:
    """The dataset worker's activities, writing through the test session."""

    @asynccontextmanager
    async def test_session_scope(settings):
        """Yield the test session and commit, as production's scope does."""
        del settings
        yield session
        await session.commit()

    monkeypatch.setattr(
        "ge_orchestrator.dataset_activities.session_scope", test_session_scope
    )
    return DatasetActivities(settings=SimpleNamespace())  # type: ignore[arg-type]


def _workflow_input(run_id: UUID) -> DatasetWorkflowInput:
    """The part of the workflow input the cancel check and finaliser read."""
    return DatasetWorkflowInput(run_id=str(run_id), definition_id=str(run_id))


async def test_cancelling_a_run_with_no_execution_starts_one_that_cancels_itself(
    session, users, monkeypatch
) -> None:
    """Temporal holds no execution, so the cancel starts the run's one execution and
    cancels it; that execution reads the cancel from the row and finishes cancelled."""
    run_id = await _orphaned_queued_run(session, users)
    activities = _worker_activities(session, monkeypatch)
    seen: list[bool] = []

    async def execution_begins(started: UUID) -> None:
        """Run the execution's first step: the cancel check, then the finaliser."""
        seen.append(await activities.stop_before_prepare(_workflow_input(started)))
        if seen[-1]:
            await activities.mark_cancelled(
                DatasetCancellationInput(run_id=str(started))
            )

    client = ScriptedClient(
        starts=[None], cancels=[_missing(), None], on_start=execution_begins
    )

    returned = await request_cancel(session, client, run_id=run_id)

    assert client.calls == ["cancel", "start", "cancel"]
    assert seen == [True]
    run = await _only_run(session)
    assert returned.run_id == run.run_id
    assert (run.status, run.stage, run.error_code) == ("cancelled", "complete", None)
    assert run.finished_at is not None


async def test_a_finished_run_stops_an_execution_that_lands_late(
    session, users, monkeypatch
) -> None:
    """A run already finished, here by a refused start, stops any execution that lands
    afterwards before its first stage, and the finaliser leaves its result."""
    definition_id = await _admitted_definition_id(session)
    with pytest.raises(PipelineWorkflowDispatchFailed):
        await start_run(
            session,
            ScriptedClient(starts=[PipelineWorkflowRefused("permission denied")]),
            definition_id=definition_id,
            requested_by=users["admin"],
        )
    run = await _only_run(session)
    activities = _worker_activities(session, monkeypatch)

    assert await activities.stop_before_prepare(_workflow_input(run.run_id)) is True
    await activities.mark_cancelled(DatasetCancellationInput(run_id=str(run.run_id)))
    run = await _only_run(session)
    assert (run.status, run.error_code) == ("failed", "workflow_dispatch_failed")


async def test_the_finaliser_clears_a_cancel_dispatch_failure(
    session, users, monkeypatch
) -> None:
    """Once the execution finishes the run cancelled, the cancel reached it, so the
    earlier dispatch failure no longer shows on the run."""
    run_id = await _orphaned_queued_run(session, users)
    with pytest.raises(PipelineCancellationDispatchFailed):
        await request_cancel(session, ScriptedClient(cancels=[_lost()]), run_id=run_id)
    activities = _worker_activities(session, monkeypatch)

    await activities.mark_cancelled(DatasetCancellationInput(run_id=str(run_id)))

    run = await _only_run(session)
    assert (run.status, run.error_code, run.error_detail) == ("cancelled", None, None)


async def test_a_cancel_of_a_run_whose_execution_was_cancelled_finishes_it_cancelled(
    session, users
) -> None:
    """The run's one execution closed cancelled without finishing the row, so none ever
    will: the cancel finishes the started run cancelled."""
    run_id = await _orphaned_queued_run(session, users)
    await _worker_starts(session, run_id)
    client = ScriptedClient(
        starts=[_closed()], cancels=[_missing()], closes=["canceled"]
    )

    returned = await request_cancel(session, client, run_id=run_id)

    assert client.calls == ["cancel", "start", "closed_status"]
    assert (returned.status, returned.stage, returned.error_code) == (
        "cancelled",
        "complete",
        None,
    )
    assert returned.finished_at is not None


@pytest.mark.parametrize("closed", ["failed", "terminated", "timed_out", "completed"])
async def test_a_cancel_of_a_run_whose_execution_closed_otherwise_finishes_it_failed(
    session, users, closed: str
) -> None:
    """An execution that closed any way but cancelled, with the row unfinished, ends the
    run failed with that close as its code, as after an accepted cancel."""
    run_id = await _orphaned_queued_run(session, users)
    await _worker_starts(session, run_id)
    client = ScriptedClient(starts=[_closed()], cancels=[_missing()], closes=[closed])

    returned = await request_cancel(session, client, run_id=run_id)

    assert (returned.status, returned.error_code) == ("failed", f"workflow_{closed}")
    assert returned.finished_at is not None
    assert client.calls == ["cancel", "start", "closed_status"]


@pytest.mark.parametrize("answer", [_lost(), None], ids=["describe-fails", "no-close"])
async def test_a_cancel_whose_closed_execution_cannot_be_read_keeps_the_failure(
    session, users, answer: Exception | None
) -> None:
    """A describe that fails or finds no close leaves the run `cancel_requested` with
    the dispatch failure, so the cancel can be retried."""
    run_id = await _orphaned_queued_run(session, users)
    await _worker_starts(session, run_id)
    client = ScriptedClient(starts=[_closed()], cancels=[_missing()], closes=[answer])

    with pytest.raises(PipelineCancellationDispatchFailed):
        await request_cancel(session, client, run_id=run_id)

    assert client.calls == ["cancel", "start", "closed_status"]
    run = await _only_run(session)
    assert (run.status, run.error_code) == (
        "cancel_requested",
        "cancellation_dispatch_failed",
    )


async def test_a_cancel_outage_reads_no_definition(session, users, monkeypatch) -> None:
    """Only a missing execution needs the definition, so an outage never reads it and
    still records the dispatch failure."""
    run_id = await _orphaned_queued_run(session, users)

    def unreadable(definition: object) -> None:
        """Stand in for a stored definition that no longer validates."""
        raise ValueError("definition no longer validates")

    monkeypatch.setattr(
        "ge_api.services.dataset_pipelines._definition_contract", unreadable
    )

    with pytest.raises(PipelineCancellationDispatchFailed):
        await request_cancel(session, ScriptedClient(cancels=[_lost()]), run_id=run_id)

    run = await _only_run(session)
    assert (run.status, run.error_code) == (
        "cancel_requested",
        "cancellation_dispatch_failed",
    )


async def test_a_queued_run_reads_no_cancel_before_one_is_requested(
    session, users, monkeypatch
) -> None:
    """The cancel check is false for a run nobody cancelled, so its stages run."""
    run_id = await _orphaned_queued_run(session, users)
    activities = _worker_activities(session, monkeypatch)

    assert await activities.stop_before_prepare(_workflow_input(run_id)) is False


async def test_a_refused_cancel_start_on_a_started_run_still_sends_the_cancel(
    session, users
) -> None:
    """The worker started the run before the cancel's start was refused: an execution
    took the run, so the cancel goes to it and the run stays open."""
    run_id = await _orphaned_queued_run(session, users)

    async def worker_starts(started: UUID) -> None:
        """The worker picks up the execution and starts the run."""
        await _worker_starts(session, started)

    client = ScriptedClient(
        starts=[PipelineWorkflowRefused("permission denied")],
        cancels=[_missing(), None],
        on_start=worker_starts,
    )

    returned = await request_cancel(session, client, run_id=run_id)

    assert client.calls == ["cancel", "start", "cancel"]
    run = await _only_run(session)
    assert returned.run_id == run.run_id
    assert (run.status, run.stage, run.error_code, run.finished_at) == (
        "cancel_requested",
        "prepare",
        None,
        None,
    )


async def test_a_worker_start_landing_during_the_cancels_start_gets_the_cancel(
    session, users
) -> None:
    """The late start lands and the worker starts the run while the cancel's own start
    is in flight: the cancel still reaches that execution, and the run stays open."""
    run_id = await _orphaned_queued_run(session, users)

    async def worker_starts(started: UUID) -> None:
        """The worker picks up the execution and starts the run."""
        await _worker_starts(session, started)

    client = ScriptedClient(
        starts=[None], cancels=[_missing(), None], on_start=worker_starts
    )

    returned = await request_cancel(session, client, run_id=run_id)

    assert client.calls == ["cancel", "start", "cancel"]
    run = await _only_run(session)
    assert returned.run_id == run.run_id
    assert (run.status, run.stage, run.error_code, run.finished_at) == (
        "cancel_requested",
        "prepare",
        None,
        None,
    )


async def test_a_second_cancel_that_fails_keeps_the_dispatch_failure(
    session, users
) -> None:
    """When the cancel after the start fails too, the run keeps the dispatch failure."""
    run_id = await _orphaned_queued_run(session, users)
    client = ScriptedClient(starts=[None], cancels=[_missing(), _lost()])

    with pytest.raises(PipelineCancellationDispatchFailed):
        await request_cancel(session, client, run_id=run_id)

    run = await _only_run(session)
    assert run.run_id == run_id
    assert (run.status, run.error_code, run.finished_at) == (
        "cancel_requested",
        "cancellation_dispatch_failed",
        None,
    )


async def test_a_run_its_execution_finished_before_the_second_cancel_keeps_its_result(
    session, users
) -> None:
    """When the execution finishes the run before the second cancel lands, the cancel's
    failure is not an error: the run keeps the execution's result."""
    run_id = await _orphaned_queued_run(session, users)
    cancels: list[UUID] = []

    async def finished_first(cancelled: UUID) -> None:
        """Finish the run as the execution's finaliser would, before the next cancel."""
        cancels.append(cancelled)
        if len(cancels) == 2:
            await _finish_run(session, cancelled, status="cancelled", stage="complete")

    client = ScriptedClient(
        starts=[None], cancels=[_missing(), _lost()], on_cancel=finished_first
    )

    returned = await request_cancel(session, client, run_id=run_id)

    assert (returned.status, returned.error_code) == ("cancelled", None)


async def test_a_cancel_whose_start_is_refused_finishes_the_run_cancelled(
    session, users
) -> None:
    """Temporal refuses the start, so no execution can ever take the run: the cancel
    finishes the never-started run itself."""
    run_id = await _orphaned_queued_run(session, users)
    client = ScriptedClient(
        starts=[PipelineWorkflowRefused("invalid argument")], cancels=[_missing()]
    )

    returned = await request_cancel(session, client, run_id=run_id)

    assert client.calls == ["cancel", "start"]
    assert (returned.status, returned.error_code) == ("cancelled", None)
    assert returned.finished_at is not None


async def test_a_worker_write_after_a_refused_cancel_start_is_refused(
    session, users
) -> None:
    """Once the cancel finishes the run, the worker's first stage write is refused and
    the row stays as the cancel left it."""
    run_id = await _orphaned_queued_run(session, users)
    await request_cancel(
        session,
        ScriptedClient(
            starts=[PipelineWorkflowRefused("invalid argument")], cancels=[_missing()]
        ),
        run_id=run_id,
    )
    run = await _only_run(session)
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


async def test_a_cancel_whose_start_cannot_reach_temporal_keeps_the_failure(
    session, users
) -> None:
    """When the cancel's start fails and the cancel after it still finds no execution,
    the run keeps the dispatch failure."""
    run_id = await _orphaned_queued_run(session, users)
    client = ScriptedClient(starts=[_lost()], cancels=[_missing(), _missing()])

    with pytest.raises(PipelineCancellationDispatchFailed):
        await request_cancel(session, client, run_id=run_id)

    assert client.calls == ["cancel", "start", "cancel"]

    run = await _only_run(session)
    assert (run.status, run.error_code, run.finished_at) == (
        "cancel_requested",
        "cancellation_dispatch_failed",
        None,
    )


async def test_a_cancel_whose_start_reply_is_lost_still_sends_the_cancel(
    session, users
) -> None:
    """The cancel's start may have landed though its reply was lost, so the cancel is
    sent anyway and reaches that execution, even on a worker with no row check."""
    run_id = await _orphaned_queued_run(session, users)
    started: list[UUID] = []
    cancelled: list[UUID] = []

    async def lands(run: UUID) -> None:
        """The start makes the execution in Temporal, then its reply is lost."""
        started.append(run)

    async def names(run: UUID) -> None:
        """Record which run's execution each cancel names."""
        cancelled.append(run)

    client = ScriptedClient(
        starts=[_lost()], cancels=[_missing(), None], on_start=lands, on_cancel=names
    )

    returned = await request_cancel(session, client, run_id=run_id)

    assert client.calls == ["cancel", "start", "cancel"]
    assert (started, cancelled) == ([run_id], [run_id, run_id])
    assert (returned.status, returned.error_code, returned.finished_at) == (
        "cancel_requested",
        None,
        None,
    )


async def test_a_cancel_outage_starts_nothing_and_keeps_the_failure(
    session, users
) -> None:
    """A cancel that fails for any reason but a missing execution starts nothing."""
    run_id = await _orphaned_queued_run(session, users)
    client = ScriptedClient(cancels=[_lost()])

    with pytest.raises(PipelineCancellationDispatchFailed):
        await request_cancel(session, client, run_id=run_id)

    assert client.calls == ["cancel"]
    run = await _only_run(session)
    assert (run.status, run.error_code) == (
        "cancel_requested",
        "cancellation_dispatch_failed",
    )


async def test_a_cancel_retry_after_an_outage_reaches_the_runs_execution(
    session, users
) -> None:
    """A cancel that fails while Temporal is down keeps the run cancel_requested; the
    retry starts the run's execution and cancels it, and the failure code clears."""
    run_id = await _orphaned_queued_run(session, users)
    client = ScriptedClient(starts=[None], cancels=[_lost(), _missing(), None])

    with pytest.raises(PipelineCancellationDispatchFailed):
        await request_cancel(session, client, run_id=run_id)
    returned = await request_cancel(session, client, run_id=run_id)

    assert client.calls == ["cancel", "cancel", "start", "cancel"]
    assert (returned.status, returned.error_code, returned.finished_at) == (
        "cancel_requested",
        None,
        None,
    )


async def test_no_transaction_is_open_while_a_start_asks_temporal_again(
    session, users
) -> None:
    """Neither start runs with a database transaction open."""
    definition_id = await _admitted_definition_id(session)
    client = ScriptedClient(starts=[_lost(), None], session=session)

    await start_run(
        session, client, definition_id=definition_id, requested_by=users["admin"]
    )

    assert client.open_at_call == [False, False]


async def test_no_transaction_is_open_while_a_cancel_starts_and_cancels(
    session, users
) -> None:
    """The cancel's start and both cancels run with no database transaction open."""
    run_id = await _orphaned_queued_run(session, users)
    client = ScriptedClient(starts=[None], cancels=[_missing(), None], session=session)

    await request_cancel(session, client, run_id=run_id)

    assert client.calls == ["cancel", "start", "cancel"]
    assert client.open_at_call == [False, False, False]
