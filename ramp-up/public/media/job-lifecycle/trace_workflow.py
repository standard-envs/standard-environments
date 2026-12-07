"""Run the REAL JobWorkflow + JobDispatcherWorkflow (Temporal time-skipping server).

Runs locally against REAL job_submissions rows in the local ge_test_rampup Postgres.

Real:  ge_worker.workflows.{job_workflow,dispatcher,reconcile,payloads},
       ge_worker.phases.phase_of,
       ge_worker.store.{enqueue,claim,record_handle,ack,requeue_interrupted_launch}.
Fake:  the activity bodies (ge_worker.service cannot be imported: private
       `harbor` fork). Each fake copies the few column writes of its JobService
       method (named in a comment) and replaces Harbor with a task that ends
       after 0.6 s and fires the supervisor-exit hook (sets `look_at`).
       Nothing here launches a process. The database must be migrated to head:
       its `job_submissions_look_at` trigger is real.
Run:   .venv/Scripts/python.exe trace_workflow.py
"""

from __future__ import annotations

import asyncio
import types
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any, cast
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from temporalio import activity
from temporalio.client import Client
from temporalio.common import WorkflowIDConflictPolicy
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

import ge_api.db.base as _dbbase

# SHIM: Settings() needs the private `harbor` fork; deployment defaults to "local".
_dbbase.get_settings = cast(Any, lambda: types.SimpleNamespace(deployment="local"))

from ge_api.db.session import wake_dispatcher_on_commit  # noqa: E402
from ge_api.db.tables import JobSubmission  # noqa: E402
from ge_api.services.worker_wakes import (  # noqa: E402
    QUEUE_CHANNEL,
    worker_wakes,
)
from ge_core.ports.runner import RunStatus  # noqa: E402
from ge_worker import store  # noqa: E402
from ge_worker.dispatcher_wakes import dispatcher_wakes  # noqa: E402
from ge_worker.phases import phase_of  # noqa: E402
from ge_worker.workflows.dispatcher import JobDispatcherWorkflow  # noqa: E402
from ge_worker.workflows.job_workflow import JobWorkflow  # noqa: E402
from ge_worker.workflows.payloads import (  # noqa: E402
    DispatcherInput,
    JobInput,
    JobLook,
    JobState,
    JobStep,
    ReconcileInput,
)
from ge_worker.workflows.reconcile import ReconcileWorkflow  # noqa: E402

URL = "postgresql+asyncpg://ge:ge@127.0.0.1:62754/ge_test_rampup"
QUEUE = "ge-demo"
engine = create_async_engine(URL)
maker = async_sessionmaker(engine, expire_on_commit=False)
client: Client  # set in main
TIMELINE: list[str] = []
KNOBS: dict[str, dict] = {}
#: service.py `_MARK_LOOK_OWNER`: the owning step's own writes set no `look_at`.
MARK_OWNER = sa.text("SELECT set_config('ge.look_owner', :owner, true)")


def snap(job: JobSubmission) -> str:
    """The columns that decide the phase, in one short string."""
    return (
        f"{job.status.value:<9} wait={str(job.wait_reason):<8} "
        f"ref={str(job.external_ref):<12} "
        f"term={str(job.terminal_status and job.terminal_status.value):<9} "
        f"att={job.attempts} owner={(job.workflow_run_id or '-')[:6]} "
        f"look={'set' if job.look_at else '-'}"
    )


async def note(step: str, job_id: UUID | str, label: str) -> None:
    """Append `label  row-after` to the timeline."""
    async with maker() as s:
        job = await s.get(JobSubmission, UUID(str(job_id)), populate_existing=True)
        short = str(job_id)[:4]
        TIMELINE.append(f"[{short}] {label:<26} {snap(job) if job else 'row gone'}")


async def owned(s, job_id: str) -> None:
    """service.py `_owned_session`: name this job as the transaction's owner."""
    await s.execute(MARK_OWNER, {"owner": job_id})


async def fetch(s: AsyncSession, job_id: UUID | str) -> JobSubmission:
    """The job's row, re-read from the database; the demo's rows are never gone."""
    row = await s.get(JobSubmission, UUID(str(job_id)), populate_existing=True)
    assert row is not None
    return row


async def harbor_ends(job_id: UUID | str) -> None:
    """The fake Harbor run ends: `on_supervisor_exit` -> `_supervisor_exited` sets
    the row's `look_at`, and the dispatcher's due pass wakes it."""
    await asyncio.sleep(0.6)
    KNOBS[str(job_id)]["ended"] = True
    async with maker() as s:
        await s.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id == UUID(str(job_id)))
            .values(look_at=sa.func.now())
        )
        await s.commit()
    await note("exit", job_id, "Harbor exits: look_at = now()")


async def waker() -> None:
    """The `wake` signal the control worker sends for each commit's notice."""
    await client.get_workflow_handle("job-dispatcher").signal("wake")


# ---------------------------------------------------------------- per-job activities
@activity.defn(name="job_bind")
async def bind(step: JobStep) -> bool:
    """service.py:4848 bind: claim an unowned row for this chain."""
    async with maker() as s:
        row = await s.scalar(
            sa.select(JobSubmission)
            .where(JobSubmission.job_id == UUID(step.job_id))
            .with_for_update()
        )
        assert row is not None
        if row.workflow_run_id is None:
            row.workflow_run_id = step.run_id
            if (
                row.status is RunStatus.PENDING
                and row.wait_reason in store.ADMISSIBLE_WAIT_REASONS
            ):
                row.wait_reason = None
        await s.commit()
        mine = row.workflow_run_id == step.run_id
    await note("bind", step.job_id, f"job_bind -> {mine}")
    return mine


@activity.defn(name="job_state")
async def state(step: JobStep) -> JobState:
    """service.py:4874 job_state: phase_of(row), or DONE when another chain owns it."""
    async with maker() as s:
        row = await s.get(JobSubmission, UUID(step.job_id), populate_existing=True)
        if row is not None and row.workflow_run_id != step.run_id:
            row = None
        return phase_of(row, datetime.now(UTC))


@activity.defn(name="job_mark_waiting")
async def mark_waiting(step: JobStep) -> None:
    """service.py mark_waiting: PENDING, nothing to prepare, waits for capacity with
    no due time and asks for a dispatcher pass when it first queues."""
    async with maker() as s:
        await owned(s, step.job_id)
        row = await fetch(s, step.job_id)
        if row.status is RunStatus.PENDING and row.wait_reason in (
            None,
            *store.ADMISSIBLE_WAIT_REASONS,
        ):
            queued = row.wait_reason is not None
            row.wait_reason = "capacity"
            # No wake column changed, so the commit asks for the pass itself.
            if not queued:
                wake_dispatcher_on_commit(s.sync_session)
            row.due_at = None
        await s.commit()
    await note("mw", step.job_id, "job_mark_waiting")


@activity.defn(name="job_prepare_wait")
async def prepare_wait(step: JobStep) -> bool:
    """Nothing to prepare for this fake job: it is not waiting."""
    return False


@activity.defn(name="job_look_later")
async def look_later(look: JobLook) -> None:
    """service.py look_later: the owner's next due time, before a timerless wait."""
    async with maker() as s:
        await owned(s, look.job_id)
        due: Any = None
        if look.until_available:
            due = JobSubmission.available_at
        elif look.after_seconds is not None:
            due = sa.func.now() + timedelta(seconds=look.after_seconds)
        await s.execute(
            sa.update(JobSubmission)
            .where(JobSubmission.job_id == UUID(look.job_id))
            .values(due_at=due)
        )
        await s.commit()


@activity.defn(name="job_launch")
async def launch(step: JobStep) -> None:
    """service.py:4974 launch -> claim_and_launch:1536. Harbor is a fake handle."""
    knobs = KNOBS.setdefault(step.job_id, {})
    async with maker() as s:
        await owned(s, step.job_id)
        row = await fetch(s, step.job_id)
        launchable = (
            row.status is RunStatus.RUNNING
            and row.external_ref is None
            and row.terminal_status is None
        )
        if not launchable:
            return
        if knobs.pop("die_in_submit", False):
            await note("launch", step.job_id, "job_launch DIES in submit")
            raise RuntimeError("worker died inside runner.submit (simulated)")
        await store.record_handle(
            s, row, external_ref=f"fake-pid-{step.job_id[:4]}", output_dir="/fake/out"
        )
        await s.commit()
    await note("launch", step.job_id, "job_launch (record_handle)")
    if not knobs.get("hang"):
        asyncio.get_running_loop().create_task(harbor_ends(step.job_id))


@activity.defn(name="job_recover_launch")
async def recover_launch(step: JobStep) -> None:
    """service.py:4992 recover_launch (no durable handle file here, so: requeue)."""
    async with maker() as s:
        await owned(s, step.job_id)
        row = await fetch(s, step.job_id)
        if (
            row.status is RunStatus.RUNNING
            and row.external_ref is None
            and row.terminal_status is None
        ):
            store.requeue_interrupted_launch(row)
        await s.commit()
    await note("rec", step.job_id, "job_recover_launch")


@activity.defn(name="job_poll_once")
async def poll_once(step: JobStep) -> bool:
    """service.py poll_once: one status look; True while Harbor still runs. The local
    runner names no next look, so a running job waits for its exit hook."""
    knobs = KNOBS.setdefault(step.job_id, {})
    attempt = activity.info().attempt
    async with maker() as s:
        await owned(s, step.job_id)
        row = await fetch(s, step.job_id)
        if row.cancel_requested_at is not None or row.workflow_run_id != step.run_id:
            return False
        if knobs.get("poll_dies_once") and attempt == 1 and not knobs.get("died"):
            knobs["died"] = True
            await note("poll", step.job_id, "job_poll_once DIES (worker lost)")
            raise RuntimeError("worker process lost mid-look (simulated)")
        if not knobs.get("ended"):
            await note("poll", step.job_id, f"job_poll_once -> running (try {attempt})")
            return True
        # Commit Harbor's terminal verdict first.
        row.terminal_status = RunStatus.SUCCEEDED
        await s.commit()
    await note("poll", step.job_id, "job_poll_once -> terminal_status")
    return False


@activity.defn(name="job_terminalize")
async def terminalize(step: JobStep) -> None:
    """service.py terminalize -> _finish_terminal -> _cleanup_and_ack_terminal."""
    async with maker() as s:
        await owned(s, step.job_id)
        row = await fetch(s, step.job_id)
        assert row.terminal_status is not None
        await store.ack(s, row, status=row.terminal_status)
        await s.commit()
    await note("term", step.job_id, "job_terminalize (ack)")


@activity.defn(name="job_cancel")
async def cancel(step: JobStep) -> None:
    """service.py cancel -> _finish_cancellation."""
    async with maker() as s:
        await owned(s, step.job_id)
        row = await fetch(s, step.job_id)
        row.cancellation_started_at = datetime.now(UTC)
        await store.ack(s, row, status=RunStatus.CANCELLED)
        await s.commit()
    await note("cancel", step.job_id, "job_cancel (ack CANCELLED)")


@activity.defn(name="job_finish")
async def finish(step: JobStep) -> None:
    """Record the job_finish step in the timeline."""
    await note("fin", step.job_id, "job_finish")


@activity.defn(name="job_release_gateway")
async def release_gateway(step: JobStep) -> None:
    """service.py release_gateway: revoke the job's keys; a demo job holds none."""
    await note("rel", step.job_id, "job_release_gateway")


# ---------------------------------------------------------------- dispatcher activities
@activity.defn(name="dispatch_start_workflows")
async def start_workflows() -> int:
    """activities.py:170 -- same predicate, same id, same USE_EXISTING policy."""
    async with maker() as s:
        rows = (
            await s.execute(
                sa.select(JobSubmission.job_id).where(
                    JobSubmission.deployment == "local",
                    JobSubmission.orchestration == "temporal",
                    JobSubmission.workflow_run_id.is_(None),
                    JobSubmission.status.in_((RunStatus.PENDING, RunStatus.RUNNING)),
                    JobSubmission.kind == "harbor_run",
                )
            )
        ).all()
    started = 0
    for (job_id,) in rows:
        if str(job_id) not in KNOBS:
            continue  # only this demo's rows
        await client.start_workflow(
            "JobWorkflow",
            JobInput(job_id=str(job_id), retry_seconds=5.0, heartbeat_seconds=30.0),
            id=f"job-{job_id}",
            task_queue=QUEUE,
            id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
        )
        started += 1
        TIMELINE.append(
            f"[{str(job_id)[:4]}] dispatch_start_workflows     "
            f"start JobWorkflow id=job-{str(job_id)[:4]}.."
        )
    return started


async def wake_rows(rows) -> None:
    """activities.py _wake_rows: signal each row, then clear the look or due time it
    was woken for, unless a newer one landed meanwhile."""
    for job_id, look, due in rows:
        await client.get_workflow_handle(f"job-{job_id}").signal("wake")
        async with maker() as s:
            row = await fetch(s, job_id)
            row.look_at = None if row.look_at == look else row.look_at
            row.due_at = None if row.due_at == due else row.due_at
            await s.commit()


def ours():
    """Only the demo's own rows, so a reader's real jobs are never woken."""
    return (
        JobSubmission.job_id.in_([UUID(job_id) for job_id in KNOBS]),
        JobSubmission.workflow_run_id.is_not(None),
        JobSubmission.status.in_((RunStatus.PENDING, RunStatus.RUNNING)),
    )


@activity.defn(name="dispatch_wake_due")
async def wake_due() -> float | None:
    """activities.py wake_due: wake every row whose look or due time has come; return
    seconds to the next future one, which `_until_next_pass` sleeps to."""
    looks = sa.select(JobSubmission.job_id, JobSubmission.look_at, JobSubmission.due_at)
    async with maker() as s:
        rows = (
            await s.execute(
                looks.where(
                    *ours(),
                    sa.or_(
                        JobSubmission.look_at <= sa.func.now(),
                        JobSubmission.due_at <= sa.func.now(),
                    ),
                )
            )
        ).all()
    for job_id, _, _ in rows:
        await note("due", job_id, "dispatch_wake_due -> wake")
    await wake_rows(rows)
    async with maker() as s:
        nearest = await s.scalar(
            sa.select(sa.func.min(JobSubmission.due_at)).where(
                *ours(), JobSubmission.due_at > sa.func.now()
            )
        )
    return None if nearest is None else (nearest - datetime.now(UTC)).total_seconds()


@activity.defn(name="dispatch_start_awaiters")
async def start_awaiters() -> int:
    """Start no preparation awaiters; the fake jobs need no runner image."""
    return 0


@activity.defn(name="dispatch_held_image_handoffs")
async def drain_held_image_handoffs() -> int:
    """Drain no handoffs; the fake jobs have no runner-image holds."""
    return 0


@activity.defn(name="dispatch_admit")
async def admit() -> int:
    """activities.py:231 -> service.py:5270 admit, minus every cap: claim, then wake."""
    admitted: list[UUID] = []
    async with maker() as s:
        # Only the demo's own jobs, so a reader's real queued jobs are never touched.
        ours = [UUID(job_id) for job_id in KNOBS]
        while job := await store.claim(s, deployment="local", job_ids=ours):
            admitted.append(job.job_id)
        await s.commit()
    for job_id in admitted:
        await note("adm", job_id, "dispatch_admit (store.claim)")
    # The claim's own status change set each look; waking clears it.
    async with maker() as s:
        rows = (
            await s.execute(
                sa.select(
                    JobSubmission.job_id, JobSubmission.look_at, JobSubmission.due_at
                ).where(JobSubmission.job_id.in_(admitted))
            )
        ).all()
    await wake_rows(rows)
    return len(admitted)


@activity.defn(name="dispatch_start_plugin_runs")
async def start_plugin_runs() -> int:
    """Start no plugin runs; the fake dispatcher has none."""
    return 0


@activity.defn(name="dispatch_task_qa")
async def task_qa() -> int:
    """Start no Task QA runs; the fake dispatcher has none."""
    return 0


@activity.defn(name="dispatch_trace_conversions")
async def trace_conversions() -> int:
    """Convert no traces; the fake dispatcher has none."""
    return 0


ACTIVITIES: list[Callable[..., Any]] = [
    bind,
    state,
    mark_waiting,
    prepare_wait,
    look_later,
    launch,
    recover_launch,
    poll_once,
    terminalize,
    cancel,
    finish,
    release_gateway,
    start_workflows,
    admit,
    start_plugin_runs,
    task_qa,
    trace_conversions,
    start_awaiters,
    drain_held_image_handoffs,
    wake_due,
]


# ---------------------------------------------------------------- scenarios
async def submit(**knobs) -> UUID:
    """What the API does at submit: insert a PENDING row, whose trigger notifies."""
    async with maker() as s:
        job = await store.enqueue(
            s, harbor_job_config={"demo": True}, environment="docker"
        )
        await s.commit()
    KNOBS[str(job.job_id)] = dict(knobs)
    TIMELINE.append(
        f"[{str(job.job_id)[:4]}] API submit                  "
        "INSERT job_submissions (pending)"
    )
    return job.job_id


async def activities_in_history(job_id: UUID) -> list[str]:
    """Activity names Temporal recorded for the job, in order, across the runs a
    wait continued as new (each run names its predecessor)."""
    # Review: a terminated job's new chain is not followed; scenario 5 never calls this.
    names: list[str] = []
    run_id: str | None = None
    while True:
        handle = client.get_workflow_handle(f"job-{job_id}", run_id=run_id)
        events = (await handle.fetch_history()).events
        names[:0] = [
            ev.activity_task_scheduled_event_attributes.activity_type.name
            for ev in events
            if ev.HasField("activity_task_scheduled_event_attributes")
        ]
        run_id = events[
            0
        ].workflow_execution_started_event_attributes.continued_execution_run_id
        if not run_id:
            return names


async def wait_row(job_id: UUID, pred, what: str, timeout=30.0):
    """Poll the row until `pred(row)`; return it."""
    end = asyncio.get_event_loop().time() + timeout
    while asyncio.get_event_loop().time() < end:
        async with maker() as s:
            row = await s.get(JobSubmission, job_id, populate_existing=True)
            if pred(row):
                return row
        await asyncio.sleep(0.1)
    raise TimeoutError(what)


async def finished(job_id: UUID, timeout: float = 30.0) -> None:
    """Wait for the job's workflow to return, so its last steps are in the trace."""
    # Review: no test runs this demo; running it is the check.
    handle = client.get_workflow_handle(f"job-{job_id}")
    await asyncio.wait_for(handle.result(), timeout)


def flush(title: str) -> None:
    """Print the timeline collected so far under a title, then clear it."""
    print(f"\n=== {title} ===")
    for line in TIMELINE:
        print(line)
    TIMELINE.clear()


async def main() -> None:
    """Run each lifecycle scenario against the time-skipping Temporal server."""
    global client
    async with (
        await WorkflowEnvironment.start_time_skipping() as env,
        engine.connect() as listening,
    ):
        client = env.client
        # worker/main.py: each notice reaches the worker's one listener.
        driver = (await listening.get_raw_connection()).driver_connection
        await driver.add_listener(QUEUE_CHANNEL, worker_wakes.receive)
        worker_wakes.resync()
        stop = asyncio.Event()
        async with Worker(
            client,
            task_queue=QUEUE,
            workflows=[JobWorkflow, JobDispatcherWorkflow, ReconcileWorkflow],
            activities=ACTIVITIES,
        ):
            await client.start_workflow(
                JobDispatcherWorkflow.run,
                DispatcherInput(pass_seconds=1.0, heartbeat_seconds=30.0),
                id="job-dispatcher",
                task_queue=QUEUE,
            )
            wakes = asyncio.create_task(dispatcher_wakes(waker, "local", stop))
            # The reconcile wakes the dispatcher every 3 s here, against 300 s in
            # production; the demo's retry is only 5 s.
            await client.start_workflow(
                ReconcileWorkflow.run,
                ReconcileInput(
                    tick_seconds=1.0,
                    deployment="local",
                    # Review: the dispatcher outlives this, so no revive row starts.
                    rows=[],
                    dispatcher_id="job-dispatcher",
                    wake_every_ticks=3,
                ),
                id="reconcile",
                task_queue=QUEUE,
            )
            created: list[UUID] = []

            # 1 happy path
            j = await submit()
            created.append(j)
            await wait_row(j, lambda r: r.status is RunStatus.SUCCEEDED, "happy")
            await finished(j)
            flush("1. happy path: pending row -> succeeded row")
            print(
                "Temporal history, activities in order:", await activities_in_history(j)
            )
            await activities_in_history(j)

            # 2 crash inside runner.submit
            j = await submit(die_in_submit=True)
            created.append(j)
            await wait_row(j, lambda r: r.status is RunStatus.SUCCEEDED, "crash-launch")
            await finished(j)
            flush("2. worker dies inside runner.submit (before the handle is written)")
            h = await activities_in_history(j)
            print("Temporal history, activities in order:", h)
            print(
                "   job_launch count =",
                h.count("job_launch"),
                "| job_recover_launch =",
                h.count("job_recover_launch"),
            )

            # 3 status look dies once
            j = await submit(poll_dies_once=True)
            created.append(j)
            await wait_row(j, lambda r: r.status is RunStatus.SUCCEEDED, "poll-dies")
            await finished(j)
            flush(
                "3. a status look dies once: Temporal retries it, "
                "the row already holds the handle"
            )
            h = await activities_in_history(j)
            print("Temporal history, activities in order:", h)

            # 4 cancel while running
            j = await submit(hang=True)
            created.append(j)
            await wait_row(j, lambda r: r.external_ref is not None, "launched")
            async with maker() as s:
                running = await fetch(s, j)
                # What the API cancel route writes.
                running.cancel_requested_at = datetime.now(UTC)
                await s.commit()
            TIMELINE.append(
                f"[{str(j)[:4]}] API cancel                  "
                "UPDATE cancel_requested_at = now() (trigger sets look_at)"
            )
            await wait_row(j, lambda r: r.status is RunStatus.CANCELLED, "cancel")
            await finished(j)
            flush("4. cancel while running: cancel_requested_at outranks everything")
            print(
                "Temporal history, activities in order:", await activities_in_history(j)
            )

            # 5 duplicate chain + lost workflow
            j = await submit(hang=True)
            created.append(j)
            row = await wait_row(j, lambda r: r.external_ref is not None, "launched")
            old_owner = row.workflow_run_id
            dup = await client.start_workflow(
                "JobWorkflow",
                JobInput(job_id=str(j), retry_seconds=5.0, heartbeat_seconds=30.0),
                id=f"job-{j}-intruder",
                task_queue=QUEUE,
            )
            TIMELINE.append(
                f"[{str(j)[:4]}] second chain started       "
                "id=job-..-intruder (same job_id)"
            )
            res = await dup.result()
            TIMELINE.append(
                f"[{str(j)[:4]}] intruder result            {res!r}  "
                "(bind returned False; it never touched the row)"
            )
            # lose the owning workflow
            await client.get_workflow_handle(f"job-{j}").terminate(
                "demo: workflow lost"
            )
            TIMELINE.append(
                f"[{str(j)[:4]}] TERMINATE job-{str(j)[:4]}..        "
                f"workflow gone, row still owner={old_owner[:6]}"
            )
            async with maker() as s:  # activities.py:279 _release_orphan
                await s.execute(
                    sa.update(JobSubmission)
                    .where(
                        JobSubmission.job_id == j,
                        JobSubmission.workflow_run_id == old_owner,
                    )
                    .values(workflow_run_id=None)
                )
                await s.commit()
            await note("orphan", j, "reconcile_orphans released")
            await wait_row(j, lambda r: r.workflow_run_id is not None, "rebound")
            await harbor_ends(j)  # Harbor finishes for the new chain
            await wait_row(
                j,
                lambda r: r.status is RunStatus.SUCCEEDED,
                "orphan-resume",
                timeout=60,
            )
            await finished(j)
            row = await wait_row(j, lambda r: True, "x")
            flush(
                "5. a second chain is refused; the owner is lost; the row is released; "
                "a NEW chain resumes at POLL"
            )
            print(
                f"owner before = {old_owner[:6]}  "
                f"owner after = {row.workflow_run_id[:6]}  (different workflow run)"
            )
            print(
                "attempts =", row.attempts, "(the new chain never re-launched Harbor)"
            )

            stop.set()
            await wakes
            await client.get_workflow_handle("reconcile").terminate("demo over")
            await client.get_workflow_handle("job-dispatcher").terminate("demo over")
            async with maker() as s:
                for jid in created:
                    await s.execute(
                        sa.delete(JobSubmission).where(JobSubmission.job_id == jid)
                    )
                await s.commit()
    await engine.dispose()


asyncio.run(main())
