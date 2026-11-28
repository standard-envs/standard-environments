from __future__ import annotations

import logging
from dataclasses import dataclass
from uuid import UUID

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from test_dataset_pipelines_api import _admitted_entry, _finish_run, _snapshot

from ge_api.db.tables import DatasetPipelineDefinition, DatasetPipelineRun
from ge_api.db.tables.dataset_pipelines import run_write_rule
from ge_api.services.dataset_pipelines import (
    PipelineCancellationDispatchFailed,
    PipelineWorkflowDispatchFailed,
    replace_catalog_snapshot,
    request_cancel,
    start_run,
)
from ge_core.dataset_pipeline import (
    DatasetPipelineDefinition as PipelineContract,
)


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


async def test_cancelling_an_orphan_whose_workflow_is_alive_stays_cancel_requested(
    session, users
) -> None:
    """When Temporal still has the workflow, a failed cancel is not a never-started run:
    the run stays cancel_requested with the dispatch failure, not cancelled."""
    run_id = await _orphaned_queued_run(session, users)

    with pytest.raises(PipelineCancellationDispatchFailed):
        await request_cancel(session, MissingWorkflowClient(exists=True), run_id=run_id)

    run = await session.scalar(sa.select(DatasetPipelineRun))
    assert run is not None
    assert (run.status, run.error_code, run.finished_at) == (
        "cancel_requested",
        "cancellation_dispatch_failed",
        None,
    )


class StartedInTheGapClient(LostStartReplyClient):
    """Loses the start reply; the worker starts the run before the failed write."""

    def __init__(self, session: AsyncSession) -> None:
        """Hold the session the worker writes through."""
        super().__init__(exists=False)
        self.session = session
        self.asked: list[str] = []

    async def workflow_exists(self, *, workflow_id: str) -> bool:
        """Answer no workflow, then land the worker's first running write."""
        self.asked.append(workflow_id)
        await self.session.execute(
            sa.update(DatasetPipelineRun)
            .where(DatasetPipelineRun.workflow_id == workflow_id)
            .values(status="running", stage="prepare", started_at=sa.func.now())
            .execution_options(synchronize_session=False)
        )
        await self.session.commit()
        return False


async def test_a_run_the_worker_starts_before_the_failed_write_is_accepted(
    session, users
) -> None:
    """Temporal answers no workflow, then the worker starts the run: the start is
    accepted, keeps the worker's state, and is never failed."""
    definition_id = await _admitted_definition_id(session)
    client = StartedInTheGapClient(session)

    returned = await start_run(
        session, client, definition_id=definition_id, requested_by=users["admin"]
    )

    assert (returned.status, returned.stage, returned.error_code) == (
        "running",
        "prepare",
        None,
    )
    assert returned.finished_at is None
    assert client.asked == [f"dataset-publish-{returned.run_id}"]


class TransactionProbeClient(LostStartReplyClient):
    """Fails both calls, and records whether a transaction is open at each check."""

    def __init__(self, session: AsyncSession) -> None:
        """Hold the session whose transaction state is recorded."""
        super().__init__(exists=False)
        self.session = session
        self.open_at_check: list[bool] = []

    async def cancel(self, *, workflow_id: str) -> None:
        """Fail the cancel, so each path asks the existence check."""
        raise RuntimeError(f"cancel of {workflow_id} unavailable")

    async def workflow_exists(self, *, workflow_id: str) -> bool:
        """Record whether a transaction is open, then answer no workflow."""
        del workflow_id
        self.open_at_check.append(self.session.in_transaction())
        return False


async def test_no_transaction_is_open_while_a_start_checks_for_its_workflow(
    session, users
) -> None:
    """The start's existence check runs with no database transaction open."""
    definition_id = await _admitted_definition_id(session)
    client = TransactionProbeClient(session)

    with pytest.raises(PipelineWorkflowDispatchFailed):
        await start_run(
            session, client, definition_id=definition_id, requested_by=users["admin"]
        )

    assert client.open_at_check == [False]


async def test_no_transaction_is_open_while_a_cancel_checks_for_its_workflow(
    session, users
) -> None:
    """The cancel's existence check runs with no database transaction open."""
    run_id = await _orphaned_queued_run(session, users)
    client = TransactionProbeClient(session)

    returned = await request_cancel(session, client, run_id=run_id)

    assert returned.status == "cancelled"
    assert client.open_at_check == [False]
