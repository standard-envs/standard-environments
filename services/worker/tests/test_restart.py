"""Restart survival, against real OS processes (ticket 014).

`test_durability.py` proves the bookkeeping: adopt rather than relaunch, leases
that expire, acks that are refused. Every one of those tests *simulates* the
death -- `test_a_running_job_is_adopted_not_relaunched` nulls the lease token by
hand and counts calls on a `FakeRunner`. That is the right test for the logic
and it is not evidence that a worker survives being killed, because nothing was
ever killed.

This file is the other half. A real `python -m ge_worker.main` runs against the
real database, gets `SIGKILL` while a job is genuinely mid-run, and a second
worker is started in its place.

**What makes it not a tautology.** The tempting assertion -- "the job completed"
-- is one a *re-queueing* implementation would also pass, and re-queueing is
exactly the bug the design exists to avoid: it starts a second `harbor run`
against the same output directory, double-spending a lab's 5,000-trial job. So
the assertions are about identity rather than outcome:

* `job_submissions.external_ref` is byte-identical before and after the kill;
* `handle.json` holds that same pid, and the pid is *the same live process* --
  checked while it is still running, so a recycled pid cannot fake it;
* exactly one `job_provider_phases` row ships the run folder (457: the local
  copy goes once that row is durable, so a second `harbor run` would have
  overwritten it before the same, single upload);
* `attempts` does not increase, because a claim is what increments it and a
  relaunch would have to claim.

A run that survived by being started again would fail all four while still
reaching `succeeded`.

**Harbor is a stub here, and that is deliberate.** What is under test is our
durability around a subprocess, not Harbor's execution -- Harbor owns that
(D11). The stub is a real OS process started exactly the way the real one is,
in its own session, outliving the worker that spawned it, which is the only
property of the child this test depends on. The real `harbor run` is exercised
end to end in the runbook and recorded in the ticket, where it costs containers
rather than milliseconds.

Not marked `docker`: there is no container here, and a durability guarantee that
only runs in the suite nobody runs on CI is a guarantee that rots.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from harbor_fixtures import job_result, trial_result
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from temporalio.client import Client
from temporalio.testing import WorkflowEnvironment

from ge_api.db.tables import (
    Agent,
    CostAttribution,
    Job,
    JobProviderPhase,
    JobSubmission,
    Model,
    Trial,
    TrialReward,
)
from ge_core.ports.runner import RunStatus
from ge_worker.activities import job_workflow_id

#: How long to wait for a worker to reach a state. Generous: a slow machine
#: making this flaky would teach people to rerun the durability test until it
#: passes, which is worse than not having it.
_TIMEOUT_SECONDS = 60.0
_TICK = 0.05

#: The stub stands in for `harbor run`. It writes the result the *test* handed
#: it, only once a release file appears -- so the run is genuinely in progress
#: at the moment of the kill rather than racing to finish first.
_STUB_HARBOR = """\
import json, os, pathlib, sys, time, yaml

args = sys.argv[1:]
config_path = pathlib.Path(args[args.index("-c") + 1])
config = yaml.safe_load(config_path.read_text())
out = pathlib.Path(config["jobs_dir"]) / config["job_name"]
out.mkdir(parents=True, exist_ok=True)
(out / "launched").write_text(str(os.getpid()))

# Test controls live beside this test-only stub. They are not production
# per-job environment and never enter the host Harbor bootstrap process.
controls = pathlib.Path(__file__).parent
release = controls / "release"
deadline = time.time() + 120
while not release.exists() and time.time() < deadline:
    time.sleep(0.05)

(out / "result.json").write_text((controls / "result.json").read_text())
"""


@pytest.fixture
def committed_sessionmaker(migrated_database: str):
    """Sessions that actually commit.

    The shared `session` fixture is a transaction that is rolled back, which is
    right for everything else and useless here: a job only reaches a separate
    worker process if it is committed. Cleanup is explicit instead
    (`_cleanup`), by job id, so this test still leaves the database as it found
    it.
    """
    engine = create_async_engine(migrated_database, poolclass=sa.pool.NullPool)
    yield async_sessionmaker(engine, expire_on_commit=False), engine


def _write_stub_harbor(tmp_path: Path) -> Path:
    """A `harbor` executable that behaves like the real one's process shape."""
    script = tmp_path / "stub-harbor.py"
    script.write_text(_STUB_HARBOR)
    binary = tmp_path / "harbor"
    binary.write_text(
        f'#!/bin/sh\nexec {sys.executable} {script} "$@"\n',
    )
    binary.chmod(0o755)
    return binary


def _worker_env(
    tmp_path: Path, database_url: str, harbor_bin: Path, temporal_endpoint: str
) -> dict[str, str]:
    """Everything the worker subprocess needs, and nothing it can inherit.

    `GE_DATA_DIR` moves the store, the bundle cache, and the runner's work
    directory together -- that is what `Settings.data_dir` is for -- so one
    variable keeps a test worker entirely inside `tmp_path`.
    """
    env = dict(os.environ)
    env.update(
        {
            "GE_API_DATABASE_URL": database_url,
            "GE_DATA_DIR": str(tmp_path / "data"),
            "GE_RUNNER__HARBOR_BIN": str(harbor_bin),
            "GE_WORKER_POLL_INTERVAL_SECONDS": "0.1",
            "GE_TEMPORAL__ENDPOINT": temporal_endpoint,
            "GE_TEMPORAL__NAMESPACE": "default",
            # A SIGKILLed worker's poll is retried by the replacement this fast.
            "GE_WORKER_ACTIVITY_HEARTBEAT_SECONDS": "3",
            # The worker's own log goes to a file the test can print on failure.
            "GE_WORKER_LOG_LEVEL": "INFO",
        }
    )
    return env


def _start_worker(tmp_path: Path, env: dict[str, str], name: str) -> subprocess.Popen:
    """A worker in its own process group, so the test can signal the group.

    `start_new_session` here is about the *test*, not the design: killing the
    group is how a supervisor or a container stop actually ends a worker, and
    reproducing that is what makes the runner's own `start_new_session` -- which
    puts `harbor run` in a third group again -- something this test can falsify
    rather than merely assert. Without it, `pytest` would be in the group too.
    """
    log = (tmp_path / f"{name}.log").open("w")
    return subprocess.Popen(
        [sys.executable, "-m", "ge_worker.main"],
        cwd=tmp_path,
        env=env,
        stdout=log,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )


def _killpg(process: subprocess.Popen, sig: int) -> None:
    """Signal the worker's whole process group, the way a supervisor would."""
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(os.getpgid(process.pid), sig)


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


async def _read_job(factory, job_id: UUID) -> JobSubmission:
    async with factory() as session:
        job = await session.get(JobSubmission, job_id)
        assert job is not None
        return job


async def _until_waiting_on_a_wake(client: Client, job_id: UUID) -> None:
    """Until the job's workflow has polled and holds no pending step."""
    handle = client.get_workflow_handle(job_workflow_id(job_id))
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        history = await handle.fetch_history()
        polled = any(
            event.activity_task_scheduled_event_attributes.activity_type.name
            == "job_poll_once"
            for event in history.events
        )
        pending = (await handle.describe()).raw_description.pending_activities
        if polled and not pending:
            return
        await asyncio.sleep(0.1)
    raise AssertionError("the adopted job's workflow never reached its wake wait")


async def _wait_for(factory, job_id: UUID, predicate, what: str) -> JobSubmission:
    deadline = time.monotonic() + _TIMEOUT_SECONDS
    job = await _read_job(factory, job_id)
    while time.monotonic() < deadline:
        job = await _read_job(factory, job_id)
        if predicate(job):
            return job
        await asyncio.sleep(_TICK)
    raise AssertionError(
        f"timed out waiting for {what}; job status={job.status} "
        f"ref={job.external_ref} attempts={job.attempts} error={job.last_error}"
    )


async def _cleanup(factory, job_id: UUID) -> None:
    async with factory() as session:
        trial_ids = list(
            (
                await session.execute(
                    sa.select(Trial.trial_id).where(Trial.job_id == job_id)
                )
            ).scalars()
        )
        if trial_ids:
            await session.execute(
                sa.delete(TrialReward).where(TrialReward.trial_id.in_(trial_ids))
            )
            await session.execute(
                sa.delete(CostAttribution).where(
                    CostAttribution.trial_id.in_(trial_ids)
                )
            )
            await session.execute(sa.delete(Trial).where(Trial.job_id == job_id))
        await session.execute(sa.delete(Job).where(Job.job_id == job_id))
        await session.execute(
            sa.delete(JobSubmission).where(JobSubmission.job_id == job_id)
        )
        # Agents and models are *interned*, so ingest writes them as a side
        # effect and they outlive the trial that caused them. Rows the suite
        # rolls back never leave one behind; this test commits, so it has to.
        # Scoped to orphans rather than to names, because deleting by name
        # would race any other committed fixture that happens to share one.
        await session.execute(
            sa.delete(Agent).where(
                ~sa.select(Trial.trial_id)
                .where(Trial.agent_id == Agent.agent_id)
                .exists()
            )
        )
        await session.execute(
            sa.delete(Model).where(
                ~sa.select(Trial.trial_id)
                .where(Trial.model_id == Model.model_id)
                .exists()
            )
        )
        await session.commit()


async def _enqueue(factory, job_id: UUID) -> None:
    """A `harbor_run` job, committed, with no bundle to materialise.

    The config names no path under the bundle root, so `prepare_task_job`
    correctly leaves it alone -- materialisation has its own tests, and mixing
    it in here would mean a failure could be either the store or the restart.
    """
    async with factory() as session:
        session.add(
            JobSubmission(
                job_id=job_id,
                kind="harbor_run",
                status=RunStatus.PENDING,
                environment="docker",
                harbor_job_config={"n_attempts": 1, "agents": [{"name": "nop"}]},
                max_attempts=3,
            )
        )
        await session.commit()


async def test_a_killed_worker_adopts_the_same_harbor_process(
    tmp_path: Path, database_url: str, committed_sessionmaker
) -> None:
    """SIGKILL the worker mid-run; the replacement adopts, it does not relaunch.

    The claim under test is SPEC 8.7 item 1 as stated: a deploy costs one poll
    interval, not a duplicated run. Every assertion is about the *identity* of
    the Harbor process across the restart, because "the job finished" is equally
    true of the implementation this design exists to rule out.
    """
    factory, engine = committed_sessionmaker
    job_id = uuid4()
    release = tmp_path / "release"
    result_file = tmp_path / "result.json"
    result_file.write_text(
        json.dumps(
            job_result(
                [
                    trial_result(
                        task_name="ge/restart-probe",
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

    harbor_bin = _write_stub_harbor(tmp_path)
    temporal_bin = shutil.which("temporal")
    if temporal_bin is None:
        pytest.skip("the temporal CLI (mise.toml) is not installed")
    temporal = await WorkflowEnvironment.start_local(
        dev_server_existing_path=temporal_bin, ui=False
    )
    first: subprocess.Popen | None = None
    second: subprocess.Popen | None = None
    try:
        env = _worker_env(
            tmp_path,
            database_url,
            harbor_bin,
            temporal.client.service_client.config.target_host,
        )
        first = _start_worker(tmp_path, env, "worker-1")
        await _enqueue(factory, job_id)

        # 1. The first worker claims and launches. `external_ref` is the pid of
        #    the shell wrapping the stub, persisted before anything else can
        #    fail -- that ordering is the durability guarantee.
        job = await _wait_for(
            factory,
            job_id,
            lambda j: j.external_ref is not None,
            "the first worker to launch harbor",
        )
        harbor_pid = int(job.external_ref)
        attempts_before = job.attempts
        assert job.status is RunStatus.RUNNING
        assert _pid_alive(harbor_pid), "the stub harbor should still be running"

        work_dir = tmp_path / "data" / "runs" / str(job_id)
        handle_before = json.loads((work_dir / "handle.json").read_text())
        assert handle_before["external_ref"] == str(harbor_pid)

        # 2. SIGKILL the worker's whole process group, which is what a
        #    supervisor or a container stop does. No shutdown hook runs, which
        #    is the point -- a clean stop would prove nothing a graceful path
        #    does not already prove. `harbor run` survives only because the
        #    runner put it in a session of its own.
        _killpg(first, signal.SIGKILL)
        first.wait(timeout=30)

        # The child was started with `start_new_session=True`, so it is not in
        # the worker's process group and outlives it. If this ever fails, the
        # whole adopt-don't-relaunch design has nothing to adopt.
        assert _pid_alive(harbor_pid), (
            "harbor died with its worker; start_new_session is not holding"
        )

        # 3. A replacement worker, which has never seen this job.
        second = _start_worker(tmp_path, env, "worker-2")
        adopted = await _wait_for(
            factory,
            job_id,
            lambda j: j.workflow_run_id is not None and j.status is RunStatus.RUNNING,
            "the replacement worker to adopt the running job",
        )

        # The core assertion: same process, not a new one.
        assert adopted.external_ref == str(harbor_pid)
        assert adopted.attempts == attempts_before, (
            "attempts increased, so the job was re-claimed and relaunched"
        )
        assert _pid_alive(harbor_pid), (
            "the adopted process is a live pid, not a stale one"
        )
        handle_after = json.loads((work_dir / "handle.json").read_text())
        assert handle_after["external_ref"] == handle_before["external_ref"]

        # 4. Let the run finish and confirm the whole loop closed: poll,
        #    collect, ingest, ack. Past its retried step the workflow waits on a
        #    wake, and no worker holds this supervisor: only the status sweep sees it.
        await _until_waiting_on_a_wake(temporal.client, job_id)
        release.write_text("go")
        finished = await _wait_for(
            factory,
            job_id,
            lambda j: j.status is RunStatus.SUCCEEDED,
            "the adopted job to succeed",
        )
        # Asserted again in the terminal state, where nothing is in flight:
        # the mid-run checks above can in principle observe a relaunch a
        # moment before it happens, and these cannot.
        assert finished.finished_at is not None
        assert finished.external_ref == str(harbor_pid)
        assert finished.attempts == attempts_before, (
            "attempts increased, so the job was re-claimed and relaunched"
        )

        # 457: the run folder ships and is then removed. A second `harbor run`
        # pointed at the same job would still leave only one shipped digest,
        # since the folder it overwrote would have shipped first.
        assert not (work_dir / "jobs").exists()
        async with factory() as session:
            phases = list(
                (
                    await session.execute(
                        sa.select(JobProviderPhase).where(
                            JobProviderPhase.job_id == job_id
                        )
                    )
                ).scalars()
            )
        assert [p.phase for p in phases] == ["grader"]
        assert phases[0].output_digest is not None

        async with factory() as session:
            trials = list(
                (
                    await session.execute(
                        sa.select(Trial).where(Trial.job_id == job_id)
                    )
                ).scalars()
            )
        assert len(trials) == 1
        assert trials[0].agent_name == "nop"
    finally:
        for process in (first, second):
            if process is not None and process.poll() is None:
                _killpg(process, signal.SIGTERM)
                try:
                    process.wait(timeout=30)
                except subprocess.TimeoutExpired:  # pragma: no cover -- belt
                    _killpg(process, signal.SIGKILL)
        release.write_text("go")
        await _cleanup(factory, job_id)
        await engine.dispose()
        await temporal.shutdown()
