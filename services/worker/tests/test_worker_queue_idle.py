"""A real queue on a real worker: `python -m ge_worker.main` on Temporal's dev server.

`test_job_workflow.py` proves each wait against fake steps. This is CLAUDE.md Code
rule 10 end to end: a waiting job costs nothing until something it waits for changes.
"""

from __future__ import annotations

import asyncio
import json
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from harbor_fixtures import job_result, trial_result
from temporalio.api.enums.v1 import EventType
from temporalio.client import Client
from temporalio.testing import WorkflowEnvironment
from test_restart import (
    _STUB_HARBOR,
    _cleanup,
    _enqueue,
    _killpg,
    _start_worker,
    _worker_env,
)
from test_restart import committed_sessionmaker as committed_sessionmaker

from ge_api.db.tables import JobSubmission
from ge_core.ports.runner import RunStatus
from ge_worker.activities import job_workflow_id

#: One runs and four queue, so one waiting row can be cancelled and three still wait.
_JOBS = 5
#: Past the dispatcher's 30 s pass and the 60 s wait a queued job used to loop on.
_QUIET_SECONDS = 65.0
#: Time for each workflow to bind, read its row and reach its wait.
_SETTLE_SECONDS = 5.0
_TIMEOUT_SECONDS = 60.0
_TICK = 0.1

#: Every job needs its own ids: one result copied to two jobs collides on ingest.
_STUB_WITH_FRESH_IDS = _STUB_HARBOR.replace(
    '(out / "result.json").write_text((controls / "result.json").read_text())',
    """import re, uuid
text = (controls / "result.json").read_text()
for old in set(re.findall(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", text)):
    text = text.replace(old, str(uuid.uuid4()))
(out / "result.json").write_text(text)""",
)


def _write_stub(tmp_path: Path) -> Path:
    """A `harbor` that blocks on the release file, then writes a result of its own."""
    script = tmp_path / "stub-harbor.py"
    script.write_text(_STUB_WITH_FRESH_IDS)
    binary = tmp_path / "harbor"
    binary.write_text(f'#!/bin/sh\nexec {sys.executable} {script} "$@"\n')
    binary.chmod(0o755)
    return binary


async def _rows(factory, job_ids: list[UUID]) -> dict[UUID, JobSubmission]:
    """The committed rows by id."""
    async with factory() as session:
        rows = await session.scalars(
            sa.select(JobSubmission).where(JobSubmission.job_id.in_(job_ids))
        )
        return {row.job_id: row for row in rows}


async def _until(factory, job_ids: list[UUID], met: Callable, what: str) -> dict:
    """Wait for the rows to meet *met*, and return them."""
    deadline = time.monotonic() + _TIMEOUT_SECONDS
    rows = await _rows(factory, job_ids)
    while time.monotonic() < deadline:
        rows = await _rows(factory, job_ids)
        if met(rows):
            return rows
        await asyncio.sleep(_TICK)
    state = [(row.status, row.wait_reason, row.last_error) for row in rows.values()]
    raise AssertionError(f"timed out waiting for {what}: {state}")


async def _spend(client: Client, job_id: UUID) -> tuple[int, int]:
    """How many activities the job's workflow scheduled, and timers it started."""
    handle = client.get_workflow_handle(job_workflow_id(job_id))
    types = [event.event_type for event in (await handle.fetch_history()).events]
    return (
        types.count(EventType.EVENT_TYPE_ACTIVITY_TASK_SCHEDULED),
        types.count(EventType.EVENT_TYPE_TIMER_STARTED),
    )


async def test_a_queue_does_no_work_until_a_slot_frees(
    tmp_path: Path, database_url: str, committed_sessionmaker
) -> None:
    """Queued rows spend nothing through a dispatcher pass, a cancel reaches one, and
    the running job's end closes it and admits the rest, with no timer anywhere."""
    temporal_bin = shutil.which("temporal")
    if temporal_bin is None:
        pytest.skip("the temporal CLI (mise.toml) is not installed")
    factory, engine = committed_sessionmaker
    job_ids = [uuid4() for _ in range(_JOBS)]
    release = tmp_path / "release"
    (tmp_path / "result.json").write_text(
        json.dumps(
            job_result(
                [
                    trial_result(
                        task_name="ge/queue-probe",
                        agent_info={
                            "name": "nop",
                            "version": "1.0.0",
                            "model_info": {},
                        },
                        agent_result=None,
                        verifier_result={"rewards": {"reward": 0.0}},
                    )
                ]
            )
        )
    )
    temporal = await WorkflowEnvironment.start_local(
        dev_server_existing_path=temporal_bin, ui=False
    )
    worker: subprocess.Popen | None = None
    try:
        env = _worker_env(
            tmp_path,
            database_url,
            _write_stub(tmp_path),
            temporal.client.service_client.config.target_host,
        )
        env["GE_WORKER_MAX_RUNNING_JOBS"] = "1"
        env["GE_WORKER_POLL_INTERVAL_SECONDS"] = "10"
        worker = _start_worker(tmp_path, env, "worker-1")
        for job_id in job_ids:
            await _enqueue(factory, job_id)

        rows = await _until(
            factory,
            job_ids,
            lambda rows: (
                all(r.workflow_run_id for r in rows.values())
                and sum(r.external_ref is not None for r in rows.values()) == 1
            ),
            "one job running and every workflow started",
        )
        running = next(i for i, r in rows.items() if r.external_ref is not None)
        waiting = [i for i in job_ids if i != running]
        await asyncio.sleep(_SETTLE_SECONDS)

        before = {i: await _spend(temporal.client, i) for i in waiting}
        await asyncio.sleep(_QUIET_SECONDS)
        after = {i: await _spend(temporal.client, i) for i in waiting}
        steps = sum(after[i][0] - before[i][0] for i in waiting)
        print(f"steps across {len(waiting)} waiting jobs in {_QUIET_SECONDS}s: {steps}")
        assert after == before

        cancelled, *admitted = waiting
        started = time.monotonic()
        async with factory() as session:
            await session.execute(
                sa.update(JobSubmission)
                .where(JobSubmission.job_id == cancelled)
                .values(cancel_requested_at=datetime.now(UTC))
            )
            await session.commit()
        await _until(
            factory,
            [cancelled],
            lambda rows: rows[cancelled].status is RunStatus.CANCELLED,
            "the queued job's cancel",
        )
        print(f"cancel to closed: {time.monotonic() - started:.1f}s")

        started = time.monotonic()
        release.write_text("go")
        await _until(
            factory,
            [running],
            lambda rows: rows[running].status is RunStatus.SUCCEEDED,
            "the running job to close",
        )
        print(f"done to closed: {time.monotonic() - started:.1f}s")
        await _until(
            factory,
            admitted,
            lambda rows: all(r.status is RunStatus.SUCCEEDED for r in rows.values()),
            "the queue to drain",
        )
        print(f"queue drained: {time.monotonic() - started:.1f}s")

        spent = [await _spend(temporal.client, i) for i in job_ids]
        print(f"activities and timers per job: {spent}")
        assert [timers for _, timers in spent] == [0] * _JOBS
    finally:
        if worker is not None and worker.poll() is None:
            _killpg(worker, signal.SIGTERM)
            try:
                worker.wait(timeout=30)
            except subprocess.TimeoutExpired:  # pragma: no cover -- belt
                _killpg(worker, signal.SIGKILL)
        release.write_text("go")
        for job_id in job_ids:
            await _cleanup(factory, job_id)
        await engine.dispose()
        await temporal.shutdown()
