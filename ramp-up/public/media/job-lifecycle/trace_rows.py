"""Walk ONE real job_submissions row (local ge_test_rampup Postgres) through its life.

Real code used:  ge_worker.store.{enqueue, claim, record_handle, ack, nack,
requeue_interrupted_launch, require_run}  and  ge_worker.phases.phase_of.
Hand-applied (service.py cannot be imported here: it needs the private `harbor`
fork): the single column writes of JobService.bind / mark_waiting / the terminal
checkpoint -- each is labelled with the service.py line it copies.
Run from the workspace venv:  .venv/Scripts/python.exe trace_rows.py
"""

from __future__ import annotations

import asyncio
import types
from datetime import UTC, datetime, timedelta

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import ge_api.db.base as _dbbase
from ge_api.db.tables import JobSubmission
from ge_core.ports.runner import RunStatus

# SHIM (this script only): `current_deployment()` builds the full Settings, whose
# import chain needs the private `harbor` fork. Settings.deployment defaults to "local".
_dbbase.get_settings = lambda: types.SimpleNamespace(deployment="local")

from ge_worker import store  # noqa: E402
from ge_worker.phases import phase_of  # noqa: E402

URL = "postgresql+asyncpg://ge:ge@127.0.0.1:62754/ge_test_rampup"
RUN_A = "run-A"  # the workflow chain that owns the row
RUN_B = "run-B"  # a second, stale chain


def show(step: str, job: JobSubmission) -> None:
    """One line: the columns phase_of reads, and what it decides."""
    st = phase_of(job, datetime.now(UTC))
    nb = (
        ""
        if st.not_before is None
        else f" not_before=+{(st.not_before - datetime.now(UTC)).seconds}s"
    )
    print(
        f"{step:<38} status={job.status.value:<9} "
        f"wait_reason={str(job.wait_reason):<9} "
        f"ref={str(job.external_ref):<8} "
        f"terminal={str(job.terminal_status and job.terminal_status.value):<9} "
        f"cancel={'set' if job.cancel_requested_at else '-':<3} "
        f"attempts={job.attempts} "
        f"owner={job.workflow_run_id}  ==> Phase.{st.phase.name}{nb}"
    )


async def main() -> None:
    """Drive one job row through each phase and print what phase_of decides."""
    engine = create_async_engine(URL)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as s:
        print(
            "== A. the happy path: one row, seven writes, "
            "read back by phase_of each time =="
        )
        job = await store.enqueue(
            s, harbor_job_config={"demo": True}, environment="docker"
        )
        await s.commit()
        show("1 enqueue (API submit)", job)
        print(
            "   dispatcher start_workflows selects: "
            f"orchestration={job.orchestration!r} "
            f"workflow_run_id IS NULL -> {job.workflow_run_id is None}"
        )

        # service.py:4862-4863  bind(): claim an unowned row for this chain
        job.workflow_run_id = RUN_A
        await s.commit()
        show("2 bind (service.py:4862)", job)

        early = await store.claim(s, deployment=job.deployment, job_ids=[job.job_id])
        print(
            f"   store.claim before mark_waiting -> {early}  "
            "(wait_reason is not in ADMISSIBLE_WAIT_REASONS)"
        )

        # service.py:4952-4953  mark_waiting(): PENDING, nothing to prepare -> capacity
        job.wait_reason = "capacity"
        await s.commit()
        show("3 mark_waiting (service.py:4953)", job)

        claimed = await store.claim(
            s, deployment=job.deployment, job_ids=[job.job_id]
        )  # admit()'s reservation
        await s.commit()
        assert claimed is not None and claimed.job_id == job.job_id
        show("4 store.claim = admit", job)

        try:
            store.require_run(job, RUN_B)
        except store.StaleRun as exc:
            print(f"   fence: require_run(job, {RUN_B!r}) -> StaleRun: {exc}"[:150])
        store.require_run(job, RUN_A)
        print(f"   fence: require_run(job, {RUN_A!r}) -> ok")

        await store.record_handle(s, job, external_ref="pid:4242", output_dir="out")
        await s.commit()
        show("5 record_handle (after submit)", job)

        # service.py:4097-4101  _claim_and_finish_observed_terminal(): checkpoint
        job.terminal_status = RunStatus.SUCCEEDED
        await s.commit()
        show("6 terminal checkpoint (:4098)", job)

        await store.ack(s, job, status=RunStatus.SUCCEEDED)
        await s.commit()
        show("7 ack (_cleanup_and_ack_terminal)", job)

        print(
            "\n== B. crash between claim and record_handle "
            "(RUNNING, no external_ref) =="
        )
        j2 = await store.enqueue(s, harbor_job_config={"demo": 2}, environment="docker")
        j2.workflow_run_id, j2.wait_reason = RUN_A, "capacity"
        await s.commit()
        await store.claim(s, deployment=j2.deployment, job_ids=[j2.job_id])
        await s.commit()
        show("claimed, worker dies before handle", j2)
        print(
            "   workflow resumed: last phase != ADMIT -> job_recover_launch, "
            "never a blind relaunch"
        )
        store.requeue_interrupted_launch(
            j2
        )  # what recover_launch does at service.py:5031
        await s.commit()
        show("recover_launch -> requeue (:5031)", j2)
        print(
            f"   last_error = {j2.last_error!r}; attempts stays {j2.attempts} "
            "(the claim was charged)"
        )

        print("\n== C. every other phase_of branch, built from real rows ==")
        now = datetime.now(UTC)
        j3 = await store.enqueue(s, harbor_job_config={"demo": 3}, environment="docker")
        show("pending, nothing set", j3)
        j3.available_at = now + timedelta(seconds=90)
        show("available_at in the future", j3)
        j3.available_at = now
        j3.wait_reason = "image_publish"
        show("wait_reason=image_publish", j3)
        j3.wait_reason = "capacity"
        j3.cancel_requested_at = now
        show("cancel_requested (PENDING)", j3)
        j3.status, j3.external_ref = RunStatus.RUNNING, "pid:1"
        j3.terminal_status = RunStatus.FAILED
        show("RUNNING+cancel+terminal (cancel wins)", j3)
        j3.cancel_requested_at = None
        show("RUNNING+terminal_status", j3)
        j3.terminal_status = None
        show("RUNNING+handle", j3)
        j3.status = RunStatus.FAILED
        show("FAILED", j3)
        ids = (job.job_id, j2.job_id, j3.job_id)
        await s.rollback()

        for jid in ids:
            await s.execute(sa.delete(JobSubmission).where(JobSubmission.job_id == jid))
        await s.commit()
    await engine.dispose()


asyncio.run(main())
