"""Run the REAL JobWorkflow + JobDispatcherWorkflow (Temporal time-skipping server).

Runs locally against REAL job_submissions rows in the local ge_test_rampup Postgres.

Real:  ge_worker.workflows.{job_workflow,dispatcher,payloads},
       ge_worker.phases.phase_of,
       ge_worker.store.{enqueue,claim,record_handle,ack,requeue_interrupted_launch}.
Fake:  the activity bodies (ge_worker.service cannot be imported: private
       `harbor` fork). Each fake copies the few column writes of its JobService
       method (named in a comment) and replaces Harbor with a sleep.
       Nothing here launches a process.
Run:   .venv/Scripts/python.exe trace_workflow.py
"""

from __future__ import annotations

import asyncio
import types
from datetime import UTC, datetime
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from temporalio import activity
from temporalio.common import WorkflowIDConflictPolicy
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

import ge_api.db.base as _dbbase

# SHIM: Settings() needs the private `harbor` fork; deployment defaults to "local".
_dbbase.get_settings = lambda: types.SimpleNamespace(deployment="local")

from ge_api.db.tables import JobSubmission  # noqa: E402
from ge_core.ports.runner import RunStatus  # noqa: E402
from ge_worker import store  # noqa: E402
from ge_worker.phases import phase_of  # noqa: E402
from ge_worker.workflows.dispatcher import JobDispatcherWorkflow  # noqa: E402
from ge_worker.workflows.job_workflow import JobWorkflow  # noqa: E402
from ge_worker.workflows.payloads import (  # noqa: E402
    DispatcherInput,
    JobInput,
    JobState,
    JobStep,
)

URL = "postgresql+asyncpg://ge:ge@127.0.0.1:62754/ge_test_rampup"
QUEUE = "ge-demo"
engine = create_async_engine(URL)
maker = async_sessionmaker(engine, expire_on_commit=False)
client = None  # set in main
TIMELINE: list[str] = []
KNOBS: dict[str, dict] = {}


def snap(job: JobSubmission) -> str:
    """The columns that decide the phase, in one short string."""
    return (
        f"{job.status.value:<9} wait={str(job.wait_reason):<8} "
        f"ref={str(job.external_ref):<12} "
        f"term={str(job.terminal_status and job.terminal_status.value):<9} "
        f"att={job.attempts} owner={(job.workflow_run_id or '-')[:6]}"
    )


async def note(step: str, job_id: UUID | str, label: str) -> None:
    """Append `label  row-after` to the timeline."""
    async with maker() as s:
        job = await s.get(JobSubmission, UUID(str(job_id)), populate_existing=True)
        short = str(job_id)[:4]
        TIMELINE.append(f"[{short}] {label:<26} {snap(job) if job else 'row gone'}")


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
    """service.py:4940 mark_waiting: PENDING, nothing to prepare, waits for capacity."""
    async with maker() as s:
        row = await s.get(JobSubmission, UUID(step.job_id), populate_existing=True)
        if row.status is RunStatus.PENDING and row.wait_reason in (
            None,
            *store.ADMISSIBLE_WAIT_REASONS,
        ):
            row.wait_reason = "capacity"
        await s.commit()
    await note("mw", step.job_id, "job_mark_waiting")


@activity.defn(name="job_prepare_once")
async def prepare_once(step: JobStep) -> float | None:
    """Nothing to prepare for this fake job; report no wait."""
    return None


@activity.defn(name="job_launch")
async def launch(step: JobStep) -> None:
    """service.py:4974 launch -> claim_and_launch:1536. Harbor is a fake handle."""
    knobs = KNOBS.setdefault(step.job_id, {})
    async with maker() as s:
        row = await s.get(JobSubmission, UUID(step.job_id), populate_existing=True)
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


@activity.defn(name="job_recover_launch")
async def recover_launch(step: JobStep) -> None:
    """service.py:4992 recover_launch (no durable handle file here, so: requeue)."""
    async with maker() as s:
        row = await s.get(JobSubmission, UUID(step.job_id), populate_existing=True)
        if (
            row.status is RunStatus.RUNNING
            and row.external_ref is None
            and row.terminal_status is None
        ):
            store.requeue_interrupted_launch(row)  # :5031
        await s.commit()
    await note("rec", step.job_id, "job_recover_launch")


@activity.defn(name="job_poll")
async def poll(step: JobStep) -> None:
    """service.py:4034/poll_once loop. 'Harbor' ends in ~0.6 s unless told to hang."""
    knobs = KNOBS.setdefault(step.job_id, {})
    await note("poll", step.job_id, f"job_poll start (try {activity.info().attempt})")
    for tick in range(100):
        activity.heartbeat()
        async with maker() as s:
            row = await s.get(JobSubmission, UUID(step.job_id), populate_existing=True)
            if (
                row.cancel_requested_at is not None
                or row.workflow_run_id != step.run_id
            ):
                return
            if (
                knobs.get("poll_dies_once")
                and activity.info().attempt == 1
                and tick == 2
            ):
                await note("poll", step.job_id, "job_poll DIES (worker lost)")
                raise RuntimeError("worker process lost mid-poll (simulated)")
            if knobs.get("hang") and tick >= 6:
                await asyncio.sleep(0.2)
                continue
            if tick >= 3 and not knobs.get("hang"):
                # service.py:4097-4101 -- commit Harbor's terminal verdict first
                row.terminal_status = RunStatus.SUCCEEDED
                await s.commit()
                await note("poll", step.job_id, "job_poll -> terminal_status")
                return
        await asyncio.sleep(0.2)


@activity.defn(name="job_terminalize")
async def terminalize(step: JobStep) -> None:
    """service.py:5072 terminalize -> _finish_terminal -> _cleanup_and_ack_terminal."""
    async with maker() as s:
        row = await s.get(JobSubmission, UUID(step.job_id), populate_existing=True)
        await store.ack(s, row, status=row.terminal_status)
        await s.commit()
    await note("term", step.job_id, "job_terminalize (ack)")


@activity.defn(name="job_cancel")
async def cancel(step: JobStep) -> None:
    """service.py:5095 cancel -> _finish_cancellation."""
    async with maker() as s:
        row = await s.get(JobSubmission, UUID(step.job_id), populate_existing=True)
        row.cancellation_started_at = datetime.now(UTC)
        await store.ack(s, row, status=RunStatus.CANCELLED)
        await s.commit()
    await note("cancel", step.job_id, "job_cancel (ack CANCELLED)")


@activity.defn(name="job_finish")
async def finish(step: JobStep) -> None:
    """Record the job_finish step in the timeline."""
    await note("fin", step.job_id, "job_finish")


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


@activity.defn(name="dispatch_deliver_cancellations")
async def deliver_cancellations() -> int:
    """activities.py:211 -- wake owned rows whose cancel_requested_at is set."""
    async with maker() as s:
        ids = list(
            await s.scalars(
                sa.select(JobSubmission.job_id).where(
                    JobSubmission.workflow_run_id.is_not(None),
                    JobSubmission.cancel_requested_at.is_not(None),
                    JobSubmission.cancellation_started_at.is_(None),
                    JobSubmission.status.in_((RunStatus.PENDING, RunStatus.RUNNING)),
                )
            )
        )
    for job_id in ids:
        await client.get_workflow_handle(f"job-{job_id}").signal("wake")
    return len(ids)


@activity.defn(name="dispatch_admit")
async def admit() -> int:
    """activities.py:231 -> service.py:5270 admit, minus every cap: claim, then wake."""
    admitted: list[UUID] = []
    async with maker() as s:
        while (job := await store.claim(s, deployment="local")) is not None:
            if str(job.job_id) not in KNOBS:
                job.status, job.attempts = (
                    RunStatus.PENDING,
                    job.attempts - 1,
                )  # not ours: undo
                break
            admitted.append(job.job_id)
        await s.commit()
    for job_id in admitted:
        await note("adm", job_id, "dispatch_admit (store.claim)")
        await client.get_workflow_handle(f"job-{job_id}").signal("wake")
    return len(admitted)


@activity.defn(name="dispatch_start_plugin_runs")
async def start_plugin_runs() -> int:
    """Start no plugin runs; the fake dispatcher has none."""
    return 0


@activity.defn(name="dispatch_task_qa")
async def task_qa() -> int:
    """Start no Task QA runs; the fake dispatcher has none."""
    return 0


ACTIVITIES = [
    bind,
    state,
    mark_waiting,
    prepare_once,
    launch,
    recover_launch,
    poll,
    terminalize,
    cancel,
    finish,
    start_workflows,
    deliver_cancellations,
    admit,
    start_plugin_runs,
    task_qa,
]


# ---------------------------------------------------------------- scenarios
async def submit(**knobs) -> UUID:
    """What the API does at submit: insert a PENDING row (then wake the dispatcher)."""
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
    await client.get_workflow_handle("job-dispatcher").signal("wake")
    return job.job_id


async def activities_in_history(job_id: UUID) -> list[str]:
    """Activity names Temporal recorded in the job's workflow history, in order."""
    hist = await client.get_workflow_handle(f"job-{job_id}").fetch_history()
    names = []
    for ev in hist.events:
        if ev.HasField("activity_task_scheduled_event_attributes"):
            names.append(ev.activity_task_scheduled_event_attributes.activity_type.name)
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


def flush(title: str) -> None:
    """Print the timeline collected so far under a title, then clear it."""
    print(f"\n=== {title} ===")
    for line in TIMELINE:
        print(line)
    TIMELINE.clear()


async def main() -> None:
    """Run each lifecycle scenario against the time-skipping Temporal server."""
    global client
    async with await WorkflowEnvironment.start_time_skipping() as env:
        client = env.client
        async with Worker(
            client,
            task_queue=QUEUE,
            workflows=[JobWorkflow, JobDispatcherWorkflow],
            activities=ACTIVITIES,
        ):
            await client.start_workflow(
                JobDispatcherWorkflow.run,
                DispatcherInput(pass_seconds=1.0, heartbeat_seconds=30.0),
                id="job-dispatcher",
                task_queue=QUEUE,
            )
            created: list[UUID] = []

            # 1 happy path
            j = await submit()
            created.append(j)
            await wait_row(j, lambda r: r.status is RunStatus.SUCCEEDED, "happy")
            await asyncio.sleep(0.3)
            flush("1. happy path: pending row -> succeeded row")
            print(
                "Temporal history, activities in order:", await activities_in_history(j)
            )
            await activities_in_history(j)

            # 2 crash inside runner.submit
            j = await submit(die_in_submit=True)
            created.append(j)
            await wait_row(j, lambda r: r.status is RunStatus.SUCCEEDED, "crash-launch")
            await asyncio.sleep(0.3)
            flush("2. worker dies inside runner.submit (before the handle is written)")
            h = await activities_in_history(j)
            print("Temporal history, activities in order:", h)
            print(
                "   job_launch count =",
                h.count("job_launch"),
                "| job_recover_launch =",
                h.count("job_recover_launch"),
            )

            # 3 poll activity dies once
            j = await submit(poll_dies_once=True)
            created.append(j)
            await wait_row(j, lambda r: r.status is RunStatus.SUCCEEDED, "poll-dies")
            await asyncio.sleep(0.3)
            flush(
                "3. poll activity dies once: Temporal retries it, "
                "the row already holds the handle"
            )
            h = await activities_in_history(j)
            print("Temporal history, activities in order:", h)

            # 4 cancel during poll
            j = await submit(hang=True)
            created.append(j)
            await wait_row(j, lambda r: r.external_ref is not None, "launched")
            async with maker() as s:
                row = await s.get(JobSubmission, j)
                row.cancel_requested_at = datetime.now(
                    UTC
                )  # what the API cancel route writes
                await s.commit()
            TIMELINE.append(
                f"[{str(j)[:4]}] API cancel                  "
                "UPDATE cancel_requested_at = now()"
            )
            await client.get_workflow_handle("job-dispatcher").signal("wake")
            await wait_row(j, lambda r: r.status is RunStatus.CANCELLED, "cancel")
            await asyncio.sleep(0.3)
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
            KNOBS[str(j)]["hang"] = False  # let Harbor 'finish' for the new chain
            await wait_row(
                j,
                lambda r: r.status is RunStatus.SUCCEEDED,
                "orphan-resume",
                timeout=60,
            )
            await asyncio.sleep(0.3)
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

            await client.get_workflow_handle("job-dispatcher").terminate("demo over")
            async with maker() as s:
                for jid in created:
                    await s.execute(
                        sa.delete(JobSubmission).where(JobSubmission.job_id == jid)
                    )
                await s.commit()
    await engine.dispose()


asyncio.run(main())
