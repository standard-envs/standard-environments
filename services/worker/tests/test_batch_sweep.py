"""Held Batch rows retry one per run group, a placement passes the turn on, and the
reconcile, never the sweep, wakes rows whose Batch job moved without an event (U6)."""

from __future__ import annotations

import itertools
import logging
import re
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from harbor_fixtures import job_result
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from temporalio.exceptions import ApplicationError
from test_job_submission import CollectCountingRunner, make_service
from test_look_at import _Client
from test_run_group_concurrency import _seed_capped_group

from ge_api.db.tables import (
    Analysis,
    JobSubmission,
    RunGroupAttemptCurrentExecution,
    RunGroupAttemptExecution,
    RunGroupJob,
)
from ge_api.services import pass_timing
from ge_core.adapters.gcp_batch_runner import ReconcileReport
from ge_core.config import TemporalSettings
from ge_core.gcp_batch.handle import BatchPhase, GcpBatchHandle
from ge_core.gcp_batch.testing import Harness, batch_settings
from ge_core.ports.runner import RunHandle, RunStatus
from ge_worker import service as service_module
from ge_worker.activities import JobActivities, job_workflow_id
from ge_worker.service import JobService
from ge_worker.settings import WorkerSettings

DEPLOYMENT = "sweep-test"
RUN = "run-1"


BATCH_SUBSCRIPTION = (
    "projects/general-envs-poc-20260824/subscriptions/ge-batch-events-prod"
)


def _service(
    session: AsyncSession,
    runners: dict[str, Any] | None = None,
    subscription: str | None = BATCH_SUBSCRIPTION,
) -> Any:
    """The real service methods over the test's savepoint-bound connection, on a stack
    that reads *subscription* (prod's shape by default)."""
    service: Any = JobService.__new__(JobService)
    service._sessionmaker = async_sessionmaker(
        bind=session.bind,
        expire_on_commit=False,
        join_transaction_mode="create_savepoint",
    )
    service._settings = WorkerSettings(
        _env_file=None,  # type: ignore[call-arg]
        poll_interval_seconds=10.0,
        reconcile_interval_seconds=300,
        batch_events_subscription=subscription,
    )
    service._services = SimpleNamespace(
        settings=SimpleNamespace(
            deployment=DEPLOYMENT,
            runner=SimpleNamespace(environment=SimpleNamespace(value="docker")),
        ),
        runner=None,
        runners=runners or {},
    )
    return service


def _running(job: JobSubmission, held_at: datetime | None = None) -> None:
    """Make a seeded sibling a running row this deployment owns."""
    job.status = RunStatus.RUNNING
    job.deployment = DEPLOYMENT
    job.workflow_run_id = RUN
    job.placement_held_at = held_at


def _ungrouped(**values: Any) -> JobSubmission:
    """A running gcpbatch row that belongs to no run group."""
    values.setdefault("job_id", uuid4())
    values.setdefault("kind", "harbor_run")
    return JobSubmission(
        status=RunStatus.RUNNING,
        environment="gcpbatch",
        harbor_job_config={"n_attempts": 1, "agents": [{"name": "nop"}]},
        max_attempts=3,
        deployment=DEPLOYMENT,
        workflow_run_id=RUN,
        **values,
    )


@pytest.fixture
async def held(session: AsyncSession, users: dict[str, str]) -> SimpleNamespace:
    """One run group with two held rows and one placed, plus a held row of no group."""
    now = datetime.now(UTC)
    _group, (first, second, placed) = await _seed_capped_group(
        session, submitted_by=users["contributor"], max_concurrency=3, count=3
    )
    _running(first, now - timedelta(minutes=5))
    _running(second, now - timedelta(minutes=2))
    _running(placed)
    alone = _ungrouped(placement_held_at=now - timedelta(minutes=1))
    session.add(alone)
    await session.flush()
    return SimpleNamespace(first=first, second=second, placed=placed, alone=alone)


async def _row(session: AsyncSession, job_id: UUID) -> JobSubmission:
    """The row as committed, not as this session last saw it."""
    row = await session.get(JobSubmission, job_id, populate_existing=True)
    assert row is not None
    return row


async def test_only_the_oldest_held_row_of_each_group_is_retried(
    session: AsyncSession, held: SimpleNamespace
) -> None:
    """Covers SC5: held rows cost nothing until their group's head moves."""
    heads = await _service(session).held_heads()
    assert sorted(heads) == sorted([held.first.job_id, held.alone.job_id])


async def test_a_head_that_places_wakes_the_next_held_row_of_its_group(
    session: AsyncSession, held: SimpleNamespace
) -> None:
    """A head that places drops its hold and wakes the next held row."""
    woken: list[UUID] = []
    placed = RunHandle(job_id=held.first.job_id, status=RunStatus.RUNNING)
    await _service(session)._arm_poll(held.first.job_id, RUN, placed, woken)
    assert woken == [held.second.job_id]
    first = await _row(session, held.first.job_id)
    assert first.placement_held_at is None and first.due_at is None
    assert (await _row(session, held.second.job_id)).look_at is not None
    assert (await _row(session, held.alone.job_id)).look_at is None
    heads = await _service(session).held_heads()
    assert sorted(heads) == sorted([held.second.job_id, held.alone.job_id])


@pytest.fixture
async def ending(
    session: AsyncSession, users: dict[str, str], bundle_storage: Any, tmp_path: Path
) -> SimpleNamespace:
    """A group's two held rows over the whole service, for the older one to end."""
    runner = CollectCountingRunner(job_result([]))
    service = make_service(
        session, runner, data_dir=tmp_path / "data", storage=bundle_storage
    )
    service._services = replace(service._services, runners={"gcpbatch": runner})
    _group, (older, newer, _) = await _seed_capped_group(
        session, submitted_by=users["contributor"], max_concurrency=3, count=3
    )
    now = datetime.now(UTC)
    harness = Harness(tmp_path)
    for job, minutes in ((older, 5), (newer, 2)):
        _running(job, now - timedelta(minutes=minutes))
        job.deployment = service.deployment
        handle = await harness.launch(harness.spec(job.job_id))
        job.external_ref = handle.external_ref
    await session.commit()
    # The look_at trigger marked the seed writes; every row starts unmarked.
    await session.execute(sa.update(JobSubmission).values(look_at=None))
    await session.commit()
    return SimpleNamespace(service=service, runner=runner, older=older, newer=newer)


async def _end(session: AsyncSession, case: SimpleNamespace, how: str) -> None:
    """End the older row by the workflow's own steps, up to its `finish`."""
    job_id = case.older.job_id
    if how == "cancelled":
        case.older.cancel_requested_at = datetime.now(UTC)
        await session.commit()
        await case.service.cancel(job_id, RUN)
    else:
        case.runner.status_value = RunStatus.FAILED
        await case.service.poll_once(job_id, RUN, arm=True, woken=[])
    await case.service.terminalize(job_id, RUN)


@pytest.mark.parametrize("held", [True, False], ids=["held", "placed"])
@pytest.mark.parametrize("how", ["cancelled", "failed"])
async def test_a_held_row_that_ends_wakes_the_next_held_row_of_its_group(
    session: AsyncSession,
    ending: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    how: str,
    held: bool,
) -> None:
    """A held row's cancel or failure wakes the next held row; a placed row's not."""
    if not held:
        ending.older.placement_held_at = None
        await session.commit()
    await _end(session, ending, how)
    wakes: list[object] = []
    monkeypatch.setattr(service_module, "wake_dispatcher_on_commit", wakes.append)
    await ending.service.finish(ending.older.job_id, RUN)
    assert (await _row(session, ending.older.job_id)).status.value == how
    assert ((await _row(session, ending.newer.job_id)).look_at is not None) is held
    assert bool(wakes) is held


async def test_a_retry_that_takes_the_slot_first_leaves_the_next_held_row_its_wake(
    session: AsyncSession, ending: SimpleNamespace
) -> None:
    """The next held row wakes though a retry took the slot before `finish`."""
    await _end(session, ending, "failed")
    execution = (
        await session.scalars(
            sa.select(RunGroupAttemptExecution).where(
                RunGroupAttemptExecution.job_id == ending.older.job_id
            )
        )
    ).one()
    retry = _ungrouped()
    session.add(retry)
    await session.flush()
    session.add(
        RunGroupAttemptExecution(
            slot_id=execution.slot_id,
            attempt_number=1,
            group_id=execution.group_id,
            task_id=execution.task_id,
            job_id=retry.job_id,
            predecessor_attempt_number=0,
            predecessor_job_id=ending.older.job_id,
        )
    )
    await session.flush()
    await session.execute(
        sa.update(RunGroupAttemptCurrentExecution)
        .where(RunGroupAttemptCurrentExecution.slot_id == execution.slot_id)
        .values(attempt_number=1, job_id=retry.job_id)
    )
    await session.commit()
    await ending.service.finish(ending.older.job_id, RUN)
    assert (await _row(session, ending.newer.job_id)).look_at is not None


async def test_a_held_row_keeps_its_hold_time_and_records_its_ceiling(
    session: AsyncSession, held: SimpleNamespace
) -> None:
    """A row still held keeps its first hold time and arms the new ceiling."""
    before = (await _row(session, held.second.job_id)).placement_held_at
    ceiling = datetime.now(UTC) + timedelta(hours=4)
    still = RunHandle(
        job_id=held.second.job_id,
        status=RunStatus.RUNNING,
        next_look_at=ceiling,
        placement_held=True,
    )
    woken: list[UUID] = []
    await _service(session)._arm_poll(held.second.job_id, RUN, still, woken)
    row = await _row(session, held.second.job_id)
    assert (row.placement_held_at, row.due_at, woken) == (before, ceiling, [])


async def test_a_runner_that_did_not_answer_is_looked_at_after_one_interval(
    session: AsyncSession, held: SimpleNamespace
) -> None:
    """No answer from the runner arms one poll interval as the next look."""
    await _service(session)._arm_poll(held.placed.job_id, RUN, None, [])
    row = await _row(session, held.placed.job_id)
    assert row.due_at is not None
    wait = row.due_at - datetime.now(UTC)
    assert timedelta(seconds=5) < wait <= timedelta(seconds=10)


@pytest.fixture
async def batch(session: AsyncSession, tmp_path: Path) -> SimpleNamespace:
    """Two running rows whose Batch jobs succeeded: one before the previous
    reconcile pass, one after it; handles as the runner writes them."""
    h = Harness(tmp_path)
    jobs = []
    for _ in range(2):
        spec = h.spec()
        handle = await h.launch(spec)
        session.add(_ungrouped(job_id=spec.job_id, external_ref=handle.external_ref))
        jobs.append(spec.job_id)
    await session.flush()
    now = datetime.now(UTC)
    old, fresh = jobs
    h.batch.set_state(
        h.job_name(old, BatchPhase.AGENT), "SUCCEEDED", at=now - timedelta(minutes=10)
    )
    h.batch.set_state(
        h.job_name(fresh, BatchPhase.AGENT),
        "SUCCEEDED",
        at=now - timedelta(seconds=30),
    )
    return SimpleNamespace(h=h, runner=h.runner, old=old, fresh=fresh)


# Review finding (no service-level status-only case) shown invalid: `mark_batch_looks`
# leaves the call to `batch_look`, whose test_gcp_batch_events.py test holds that case.
async def test_the_sweep_reads_no_batch_job(
    session: AsyncSession, batch: SimpleNamespace
) -> None:
    """The sweep reads no running row's Batch job; the job's messages and the
    reconcile's look bring each change."""
    service = _service(session, {"gcpbatch": batch.runner})
    service._services.runner = None
    service._services.settings.runner = SimpleNamespace(
        environment=SimpleNamespace(value="local")
    )
    activities = JobActivities(service, _Client(), TemporalSettings(), host_queue=None)
    batch.h.batch.got.clear()
    await activities.sweep_batch_status()
    assert batch.h.batch.got == []


async def test_the_reconcile_wakes_ended_jobs_and_logs_only_a_late_event(
    session: AsyncSession, batch: SimpleNamespace, caplog: pytest.LogCaptureFixture
) -> None:
    """Covers R5: a change older than the previous pass with no wake is a missed
    event; a newer one may still be in flight."""
    service = _service(session, {"gcpbatch": batch.runner})
    with caplog.at_level(logging.WARNING, logger="ge_worker.service"):
        due = await service.mark_batch_looks()
    assert sorted(due) == sorted([batch.old, batch.fresh])
    missed = [r.getMessage() for r in caplog.records if "batch event missed" in r.msg]
    assert len(missed) == 1 and str(batch.old) in missed[0]
    rows = await session.scalars(
        sa.select(JobSubmission.look_at).where(JobSubmission.job_id.in_(due))
    )
    assert all(look is not None for look in rows)


async def test_a_change_past_event_delivery_logs_as_missed_within_one_pass(
    session: AsyncSession, batch: SimpleNamespace, caplog: pytest.LogCaptureFixture
) -> None:
    """A lost event is first seen by the pass after it, so it is younger than the pass
    interval: the miss has to fire well inside 300 s or the alert never would."""
    now = datetime.now(UTC)
    batch.h.batch.set_state(
        batch.h.job_name(batch.fresh, BatchPhase.AGENT),
        "SUCCEEDED",
        at=now - timedelta(minutes=3),
    )
    service = _service(session, {"gcpbatch": batch.runner})
    with caplog.at_level(logging.WARNING, logger="ge_worker.service"):
        await service.mark_batch_looks()
    missed = [r.getMessage() for r in caplog.records if "batch event missed" in r.msg]
    assert any(str(batch.fresh) in line for line in missed)


async def test_a_status_only_event_wakes_its_row_and_logs_no_miss(
    session: AsyncSession, batch: SimpleNamespace, caplog: pytest.LogCaptureFixture
) -> None:
    """Batch publishes only state changes, so a status event that keeps the state (a
    quota delay) had no message to lose: its row wakes, and no miss is logged."""
    spec = batch.h.spec()
    handle = await batch.h.launch(spec)
    session.add(_ungrouped(job_id=spec.job_id, external_ref=handle.external_ref))
    await session.flush()
    batch.h.batch.set_state(
        batch.h.job_name(spec.job_id, BatchPhase.AGENT),
        "QUEUED",
        at=datetime.now(UTC) - timedelta(minutes=3),
        description="Quota checking process decided to delay scheduling for the job",
    )
    service = _service(session, {"gcpbatch": batch.runner})
    with caplog.at_level(logging.WARNING, logger="ge_worker.service"):
        due = await service.mark_batch_looks()
    assert spec.job_id in due
    missed = [r.getMessage() for r in caplog.records if "batch event missed" in r.msg]
    assert not any(str(spec.job_id) in line for line in missed)


async def test_the_look_reads_only_the_jobs_this_stacks_running_rows_name(
    session: AsyncSession, tmp_path: Path
) -> None:
    """The look lists nothing and reads by name only the jobs of this stack's running
    rows, never a finished row's job or another stack's."""
    h = Harness(tmp_path)
    now = datetime.now(UTC)
    seeded: dict[str, list[UUID]] = {}
    for kind, count in (("finished", 3), ("live", 2), ("vanished", 1), ("foreign", 1)):
        for _ in range(count):
            spec = h.spec()
            handle = await h.launch(spec)
            row = _ungrouped(job_id=spec.job_id, external_ref=handle.external_ref)
            name = h.job_name(spec.job_id, BatchPhase.AGENT)
            if kind == "finished":
                row.status = RunStatus.SUCCEEDED
                h.batch.set_state(name, "SUCCEEDED", at=now - timedelta(hours=1))
            elif kind == "vanished":
                del h.batch.jobs[name]
            else:
                h.batch.set_state(name, "RUNNING", at=now - timedelta(minutes=1))
            if kind == "foreign":
                row.deployment = "another-stack"
            session.add(row)
            seeded.setdefault(kind, []).append(spec.job_id)
    await session.flush()
    named = [h.job_name(job, BatchPhase.AGENT) for job in seeded["live"]]
    named.append(h.job_name(seeded["vanished"][0], BatchPhase.AGENT))
    service = _service(session, {"gcpbatch": h.runner})
    h.batch.got.clear()
    due = await service.mark_batch_looks()
    assert h.batch.listed_filters == []
    assert sorted(h.batch.got) == sorted(named)
    assert sorted(due) == sorted(seeded["live"] + seeded["vanished"])


@pytest.mark.corrupt_gcpbatch_ref
async def test_a_handle_that_will_not_parse_leaves_the_other_rows_looked_at(
    session: AsyncSession, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """The look logs the row whose handle will not parse and still reads and marks
    every other running row, so one bad handle never stops a pass."""
    h = Harness(tmp_path)
    spec = h.spec()
    handle = await h.launch(spec)
    name = h.job_name(spec.job_id, BatchPhase.AGENT)
    h.batch.set_state(name, "RUNNING", at=datetime.now(UTC) - timedelta(minutes=1))
    broken = _ungrouped(external_ref="not a gcpbatch handle")
    session.add_all(
        [_ungrouped(job_id=spec.job_id, external_ref=handle.external_ref), broken]
    )
    await session.flush()
    service = _service(session, {"gcpbatch": h.runner})
    h.batch.got.clear()
    with caplog.at_level(logging.WARNING, logger="ge_worker.service"):
        assert await service.mark_batch_looks() == [spec.job_id]
    assert h.batch.got == [name]
    [failed] = [r.getMessage() for r in caplog.records if "batch look" in r.msg]
    assert str(broken.job_id) in failed and "not a gcpbatch handle" in failed


async def test_a_job_in_a_region_the_settings_dropped_is_read_not_counted_missing(
    session: AsyncSession, tmp_path: Path
) -> None:
    """Reading by name changes one mark. The list covered only the regions the
    settings name, so the reconcile counted a job in a dropped region missing."""
    h = Harness(tmp_path)
    spec = h.spec()
    handle = await h.launch(spec)
    session.add(_ungrouped(job_id=spec.job_id, external_ref=handle.external_ref))
    await session.flush()
    moved = Harness(tmp_path / "moved", settings=batch_settings(region="europe-west4"))
    moved.batch = h.batch
    h.batch.got.clear()
    service = _service(session, {"gcpbatch": moved.runner})
    assert await service.mark_batch_looks() == []
    assert h.batch.got == [h.job_name(spec.job_id, BatchPhase.AGENT)]


async def test_a_job_created_since_the_last_pass_is_not_counted_missing_yet(
    session: AsyncSession, tmp_path: Path
) -> None:
    """A job Batch created since the last pass gets one more pass before the reconcile
    counts it missing, so a read just after the create never ends its run."""
    h = Harness(tmp_path)
    spec = h.spec()
    handle = await h.launch(spec)
    assert handle.external_ref is not None
    typed = GcpBatchHandle.model_validate_json(handle.external_ref)
    agent = typed.agent.model_copy(
        update={"created_at": datetime.now(UTC) - timedelta(minutes=1)}
    )
    ref = typed.model_copy(update={"agent": agent}).model_dump_json()
    del h.batch.jobs[h.job_name(spec.job_id, BatchPhase.AGENT)]
    session.add(_ungrouped(job_id=spec.job_id, external_ref=ref))
    await session.flush()
    service = _service(session, {"gcpbatch": h.runner})
    assert await service.mark_batch_looks() == []


async def test_a_read_that_fails_other_than_missing_fails_the_pass(
    session: AsyncSession, batch: SimpleNamespace
) -> None:
    """Only a job Batch no longer has is absent; any other failed read ends the pass
    with nothing marked, as a failed list did; the next pass retries every read."""
    batch.h.batch.fail_get = True
    service = _service(session, {"gcpbatch": batch.runner})
    with pytest.raises(RuntimeError, match="api down"):
        await service.mark_batch_looks()
    looks = await session.scalars(
        sa.select(JobSubmission.look_at).where(
            JobSubmission.job_id.in_([batch.old, batch.fresh])
        )
    )
    assert list(looks) == [None, None]


async def test_with_no_running_row_the_look_lists_nothing(
    session: AsyncSession, tmp_path: Path
) -> None:
    """Measured 2026-10-30: 3,030 retained jobs took 5.7 s to list with none live."""
    h = Harness(tmp_path)
    service = _service(session, {"gcpbatch": h.runner})
    assert await service.mark_batch_looks() == []
    assert h.batch.listed_filters == []


async def test_a_stack_reading_no_events_wakes_ended_jobs_and_logs_no_miss(
    session: AsyncSession, batch: SimpleNamespace, caplog: pytest.LogCaptureFixture
) -> None:
    """With no subscription no message was expected, so an end found late is no miss."""
    service = _service(session, {"gcpbatch": batch.runner}, subscription=None)
    with caplog.at_level(logging.WARNING, logger="ge_worker.service"):
        due = await service.mark_batch_looks()
    assert sorted(due) == sorted([batch.old, batch.fresh])
    assert not [r for r in caplog.records if "batch event missed" in r.msg]


async def test_a_pending_wake_is_not_counted_as_a_missed_event(
    session: AsyncSession, batch: SimpleNamespace, caplog: pytest.LogCaptureFixture
) -> None:
    """The message arrived and set `look_at`; the workflow just has not looked yet."""
    await session.execute(
        sa.update(JobSubmission)
        .where(JobSubmission.job_id == batch.old)
        .values(look_at=sa.func.now())
    )
    service = _service(session, {"gcpbatch": batch.runner})
    with caplog.at_level(logging.WARNING, logger="ge_worker.service"):
        await service.mark_batch_looks()
    assert not [r for r in caplog.records if "batch event missed" in r.msg]


def _ticking(monkeypatch: pytest.MonkeyPatch) -> None:
    """Move `pass_timing`'s clock 1 ms per read, so a step that ran reads above 0."""
    ticks = itertools.count()
    monkeypatch.setattr(
        pass_timing, "time", SimpleNamespace(monotonic=lambda: next(ticks) / 1000)
    )


def _timed(row: str, result: str, counts: str, steps: tuple[str, ...]) -> str:
    """A pattern for the whole line of a run of *row*: the unchanged `row= ms= result=`
    prefix, then *counts* as written and each of *steps* above 0 ms."""
    ran = "".join(rf" {step}_ms=[1-9]\d*" for step in steps)
    return rf"housekeeping row={row} ms=\d+ result={result} {counts}{ran}"


async def _housekeeping_line(
    activities: JobActivities, row: str, caplog: pytest.LogCaptureFixture
) -> str:
    """Run *row* as its Schedule does and return the one line the run logged."""
    with caplog.at_level(logging.INFO, logger="ge_worker.activities"):
        await activities.housekeeping(row)
    (line,) = [
        record.getMessage()
        for record in caplog.records
        if record.getMessage().startswith("housekeeping row=")
    ]
    return line


async def test_local_recovery_wakes_oldest_held_group_heads(
    session: AsyncSession,
    held: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The deployment's local recovery wakes only one held row per group."""
    client = _Client()
    activities = JobActivities(
        _service(session), client, TemporalSettings(), host_queue=None
    )
    _ticking(monkeypatch)

    line = await _housekeeping_line(activities, "recover_local", caplog)

    # The head order follows two random ids, a group's and a job's.
    assert sorted(client.signals) == sorted(
        [job_workflow_id(held.first.job_id), job_workflow_id(held.alone.job_id)]
    )
    steps = ("revoked", "exited", "deleted", "held", "wake")
    counts = "held=2 deleted=0 woken=2"
    assert re.fullmatch(_timed("recover_local", "2", counts, steps), line), line


async def test_local_recovery_counts_the_deleted_rows_it_woke(
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The recovery's line counts the deleted rows it woke."""
    activities = JobActivities(
        _service(session), _Client(), TemporalSettings(), host_queue=None
    )
    monkeypatch.setattr(activities, "wake_deleted_rows", AsyncMock(return_value=2))

    line = await _housekeeping_line(activities, "recover_local", caplog)

    assert "result=2 " in line and " deleted=2 " in line, line


async def test_local_recovery_counts_held_preparation_wakes(
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Successful held-preparation wakes add to the recovery's tally."""
    row = _ungrouped(
        wait_reason="runner_image",
        runner_image_workflow_id="preparation-run-1",
        runner_image_held_at=datetime.now(UTC),
    )
    session.add(row)
    await session.flush()
    service = _service(session)
    monkeypatch.setattr(service, "held_heads", AsyncMock(return_value=[row.job_id]))
    activities = JobActivities(service, _Client(), TemporalSettings(), host_queue=None)
    _ticking(monkeypatch)

    line = await _housekeeping_line(activities, "recover_local", caplog)

    steps = ("revoked", "exited", "deleted", "held", "wake")
    counts = "held=1 deleted=0 woken=1"
    assert re.fullmatch(_timed("recover_local", "1", counts, steps), line), line


async def test_local_recovery_wakes_a_deleted_workflow_after_signal_failure(
    session: AsyncSession,
    held: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One recovery pass wakes a deleted-row workflow after its delete signal fails."""
    from temporalio.service import RPCError

    analysis_id = uuid4()
    workflow_id = f"plugin-run/{analysis_id}"
    group_id = await session.scalar(
        sa.select(RunGroupJob.group_id).where(RunGroupJob.job_id == held.first.job_id)
    )
    assert group_id is not None
    session.add(
        Analysis(
            analysis_id=analysis_id,
            target_kind="run_group",
            group_id=group_id,
            producer="run-analysis@0.4.0",
            agent="codex",
            status="queued",
            deployment=DEPLOYMENT,
        )
    )
    await session.commit()
    await session.execute(
        sa.delete(Analysis).where(Analysis.analysis_id == analysis_id)
    )
    await session.commit()
    client = _Client()
    client.listed = [workflow_id]
    client.failures[workflow_id] = 1
    with pytest.raises(RPCError):
        await client.get_workflow_handle(workflow_id).signal("wake")

    service = _service(session)
    order: list[str] = []

    async def heads() -> list[UUID]:
        """Record the held-row step after deleted-row recovery."""
        order.append("held")
        return []

    async def signaled(_workflow_id: str) -> None:
        """Record the recovered deleted-row signal."""
        order.append("deleted")

    monkeypatch.setattr(service, "held_heads", heads)
    client.during[workflow_id] = lambda: signaled(workflow_id)
    activities = JobActivities(service, client, TemporalSettings(), host_queue=None)

    await activities.housekeeping("recover_local")

    assert order == ["deleted", "held"]
    assert client.signals == [workflow_id]


async def test_a_sweep_run_logs_each_step_and_what_it_read(
    session: AsyncSession,
    batch: SimpleNamespace,
    held: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The batch sweep's line adds its counts and each step's milliseconds, so the log
    shows which step slows the sweep while trials run."""
    service = _service(session, {"gcpbatch": batch.runner})
    # No local lane, as on a stack that runs only Batch.
    service._services.runner = None
    service._services.settings.runner = SimpleNamespace(
        environment=SimpleNamespace(value="local")
    )
    client = _Client()
    client.failures[job_workflow_id(held.alone.job_id)] = 1  # held 2, woken 1
    activities = JobActivities(service, client, TemporalSettings(), host_queue=None)
    _ticking(monkeypatch)

    line = await _housekeeping_line(activities, "sweep_batch_status", caplog)

    steps = ("revoked", "exited", "deleted", "held", "wake")
    counts = "held=2 woken=1"
    assert re.fullmatch(_timed("sweep_batch_status", "1", counts, steps), line), line
    assert client.signals == [job_workflow_id(held.first.job_id)]


async def test_a_sweep_whose_step_fails_still_logs_what_it_reached(
    session: AsyncSession,
    batch: SimpleNamespace,
    held: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A run that raises keeps its fields: the counts so far and each step that ran,
    the failed held-row read included; the error still reaches the workflow."""
    service = _service(session, {"gcpbatch": batch.runner})
    service._services.runner = None
    service._services.settings.runner = SimpleNamespace(
        environment=SimpleNamespace(value="local")
    )
    outage = AsyncMock(side_effect=RuntimeError("database unavailable"))
    monkeypatch.setattr(service, "held_heads", outage)
    activities = JobActivities(service, _Client(), TemporalSettings(), host_queue=None)
    _ticking(monkeypatch)

    with (
        caplog.at_level(logging.INFO, logger="ge_worker.activities"),
        pytest.raises(ApplicationError) as raised,
    ):
        await activities.housekeeping("sweep_batch_status")

    assert raised.value.type == "RuntimeError"
    (line,) = [
        record.getMessage()
        for record in caplog.records
        if record.getMessage().startswith("housekeeping row=")
    ]
    reached = ("revoked", "exited", "deleted", "held", "wake")
    ran = "".join(rf" {step}_ms=[1-9]\d*" for step in reached)
    assert re.fullmatch(
        r"housekeeping row=sweep_batch_status ms=\d+ result=error:RuntimeError"
        rf" held=0 woken=0{ran}",
        line,
    ), line


async def test_a_reconcile_run_logs_each_step_and_what_it_read(
    session: AsyncSession,
    batch: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The single reconcile logs folded local recovery and live remote-lane steps."""
    from ge_worker import runner_build_events

    for _ in range(3):
        await batch.h.launch(batch.h.spec())  # not read: no row here runs them
    ended, elsewhere = _ungrouped(), _ungrouped()
    ended.status = RunStatus.SUCCEEDED
    elsewhere.deployment = "another-stack"
    session.add_all([ended, elsewhere])
    await session.flush()
    reconcile_mock = AsyncMock(return_value=ReconcileReport())
    monkeypatch.setattr(runner_build_events, "publish_build_reconcile", AsyncMock())
    monkeypatch.setattr(batch.runner, "reconcile", reconcile_mock)
    service = _service(session, {"gcpbatch": batch.runner})
    activities = JobActivities(service, _Client(), TemporalSettings(), host_queue=None)
    _ticking(monkeypatch)

    line = await _housekeeping_line(activities, "reconcile_remote_lanes", caplog)

    _, args, kwargs = reconcile_mock.mock_calls[0]
    assert kwargs == {"live_only": True}
    assert callable(args[1])
    steps: tuple[str, ...] = ("revoked", "exited", "deleted", "held", "wake")
    steps += ("publish", "lane_rows", "lane_reconcile", "batch_rows")
    steps += ("batch_list", "batch_marks", "cloud_run", "refinements")
    counts = "held=0 deleted=0 woken=0 lanes=1 active=3 known=0 live=2 listed=2 due=2"
    assert re.fullmatch(_timed("reconcile_remote_lanes", "0", counts, steps), line), (
        line
    )


async def test_reconcile_isolates_local_recovery_and_remote_lane_failures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failure in one folded recovery step never skips the other."""
    remote = AsyncMock(return_value=None)
    service = SimpleNamespace(
        prepare_human_reviews=AsyncMock(return_value=0),
        recover_image_build_progress=AsyncMock(return_value=0),
        wake_gateway_sync_asks=AsyncMock(return_value=0),
        reconcile_campaigns_residual=AsyncMock(return_value=0),
        reconcile_remote_lanes=remote,
    )
    activities = JobActivities(
        service,  # type: ignore[arg-type]
        _Client(),
        TemporalSettings(),
        host_queue=None,
    )
    monkeypatch.setattr(
        activities, "recover_local", AsyncMock(side_effect=RuntimeError("local down"))
    )

    assert await activities.reconcile_remote_lanes() == 0
    remote.assert_awaited_once_with()

    local = AsyncMock(return_value=3)
    monkeypatch.setattr(activities, "recover_local", local)
    service.reconcile_remote_lanes = AsyncMock(
        side_effect=RuntimeError("provider down")
    )
    assert await activities.reconcile_remote_lanes() == 3
    local.assert_awaited_once_with()


async def test_reconcile_at_zero_interval_runs_local_recovery_and_skips_remote_scans(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`reconcile_interval_seconds=0` keeps local recovery on and skips providers."""
    from ge_worker import runner_build_events

    publish = AsyncMock()
    monkeypatch.setattr(runner_build_events, "publish_build_reconcile", publish)
    service = JobService.__new__(JobService)
    service._settings = WorkerSettings(
        deployment_name=DEPLOYMENT, reconcile_interval_seconds=0
    )
    service._maybe_reconcile_remote_lanes = AsyncMock()  # type: ignore[method-assign]
    service.mark_batch_looks = AsyncMock()  # type: ignore[method-assign]
    service.mark_revoked_runs = AsyncMock(return_value=([], []))  # type: ignore[method-assign]
    service.mark_exited_supervisors = AsyncMock(return_value=[])  # type: ignore[method-assign]
    held_id = uuid4()
    service.held_heads = AsyncMock(return_value=[held_id])  # type: ignore[method-assign]
    activities = JobActivities(service, _Client(), TemporalSettings(), host_queue=None)
    monkeypatch.setattr(activities, "wake_deleted_rows", AsyncMock(return_value=0))
    woken_ids: list[list[UUID]] = []

    async def fake_wake(ids: list[Any], *_args: Any, **_kwargs: Any) -> int:
        """Record non-empty wake batches without touching Postgres."""
        if ids:
            woken_ids.append(list(ids))
        return len(ids)

    monkeypatch.setattr(activities, "wake", fake_wake)

    woken = await activities.reconcile_remote_lanes()

    assert woken == 1
    assert woken_ids == [[held_id]]
    publish.assert_not_awaited()
    service._maybe_reconcile_remote_lanes.assert_not_awaited()
    service.mark_batch_looks.assert_not_awaited()
