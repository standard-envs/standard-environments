"""How a refinement job's machine time is booked and its access ended, from what Google
Batch says of the job, told by a message or found by the worker's own check."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import pytest
from google.cloud import batch_v1
from refinement_store_support import OWNER, Accounting, Charge, Store

from ge_api.db.tables import (
    ComputeUsageActive,
    ComputeUsageAttempt,
    ComputeUsageClose,
    ComputeUsageStart,
    PluginRunGatewayRoute,
    RefinementJob,
    RefinementRound,
)
from ge_api.services.compute_accounting import compute_accounting_scope
from ge_api.services.gateway_cleanup import CLEANUP_KEY
from ge_api.services.refinement_jobs import (
    JOB_ACCESS,
    finish_job,
    job_for,
    record_machine,
)
from ge_core.gcp_batch.client import (
    BatchEvent,
    BatchJobMissing,
    BatchJobView,
    BatchMachine,
    GoogleBatchClient,
)
from ge_core.metering.payer import AttemptOutcome, Payer
from ge_worker import refinement_ends
from ge_worker.batch_events import (
    EventConsumer,
    Received,
    build_event_consumer,
    refinement_events,
)
from ge_worker.metering import record_close
from ge_worker.refinement_ends import RefinementEnds, build_refinement_ends
from ge_worker.service import JobService
from ge_worker.settings import WorkerSettings

BATCH = Path(__file__).parents[2] / "worker/tests/data/batch_events"
RECORDED = BATCH / "batch-messages.jsonl"
#: Two finished jobs as Google's API gave them; the file says what was cut.
RECORDED_JOBS = json.loads((BATCH / "recorded-jobs.json").read_text())["jobs"]
PROJECT = "general-envs-poc-20260824"
#: The time between two of the worker's checks.
PASS = 300
ENDED = datetime.now(UTC) - timedelta(minutes=10)
STARTED = ENDED - timedelta(hours=2)
#: How Batch worded the end of a job whose machine was deleted, 2026-12.
TASK_FAILED = (
    "Job failed due to task failure. Specifically, task with index 0 failed due to the "
    'following task event: "Task state is updated from RUNNING to FAILED on '
    'zones/us-east1-b/instances/7671966445985275198 due to {}."'
)
#: The endings of Batch's reserved exit codes, and whether Google lost the machine
#: (docs.cloud.google.com/batch/docs/troubleshooting, read 2026-12-22).
RESERVED = [
    ("Spot Preemption with exit code 50001", True),
    ("Batch no longer receives VM updates with exit code 50002", True),
    ("VM is rebooted during task execution with exit code 50003", True),
    ("tasks cannot be canceled with exit code 50004", False),
    ("task runs over the maximum runtime with exit code 50005", False),
    ("VM is recreated during task execution with exit code 50006", True),
]

#: The machine every job here is admitted with, and has unless a test says otherwise.
ADMITTED = BatchMachine("n2-standard-4", "us-east1", "STANDARD", 100, True)
CANCELLING = ENDED - timedelta(seconds=60)


def _view(*states: str, why: str = "") -> BatchJobView:
    """A job as Batch has it after going through *states*, the last one for *why*;
    Batch touched it once more after its end."""
    times = {
        "RUNNING": STARTED,
        "SCHEDULED": STARTED - timedelta(minutes=2),
        "CANCELLATION_IN_PROGRESS": CANCELLING,
    }
    name = "projects/453345977606/locations/us-east1/jobs/x"
    events, before = [], "QUEUED"
    for state in states:
        text = f"Job state is set from {before} to {state} for job {name}."
        events.append(BatchEvent("STATUS_CHANGED", times.get(state, ENDED), text + why))
        before = state
    touched = ENDED + timedelta(minutes=5)
    return BatchJobView(
        name=name,
        uid="x",
        state=before,
        events=tuple(events),
        update_time=touched,
        machine=ADMITTED,
    )


async def _recorded(machine_type: str) -> BatchJobView:
    """The recorded job on a *machine_type*, read by the app's own client."""
    job = batch_v1.Job.from_json(json.dumps(RECORDED_JOBS[machine_type]))
    client = GoogleBatchClient.__new__(GoogleBatchClient)
    client._client = SimpleNamespace(get_job=lambda name: job)  # type: ignore[assignment]
    return await client.get_job(job.name)


SUCCEEDED = _view("SCHEDULED", "RUNNING", "SUCCEEDED")
RUNNING = _view("SCHEDULED", "RUNNING")


class World:
    """Admitted jobs, what Batch says of each, and the worker that books them."""

    def __init__(self) -> None:
        """No job yet, and a subscription nothing was sent to."""
        self.store = Store()
        self.accounting: Accounting | None = Accounting()
        self.batch: dict[str, BatchJobView | Exception] = {}
        #: Each job Batch was asked for, by its full name.
        self.asked: list[str] = []
        self.acked: list[str] = []
        self.nacked: list[str] = []
        #: When Google began billing the machine of each task group.
        self.machines: dict[str, datetime] = {}
        self.machines_asked: list[str] = []
        self.ends = RefinementEnds(
            self.store.session, self._get_job, self._machine_started, PROJECT, PASS
        )

    async def _get_job(self, name: str) -> BatchJobView:
        """The job as Batch has it, or its refusal."""
        self.asked.append(name)
        found = self.batch.get(name.rpartition("/")[2], BatchJobMissing(name))
        if isinstance(found, Exception):
            raise found
        return found

    async def _machine_started(self, group: str) -> datetime | None:
        """When the machine of *group* started, or None when Google does not say."""
        self.machines_asked.append(group)
        return self.machines.get(group)

    async def ack(self, ids: list[str]) -> None:
        """The messages that will not come again."""
        self.acked += ids

    async def nack(self, ids: list[str]) -> None:
        """The messages Google sends again."""
        self.nacked += ids

    async def admit(
        self,
        batch_job: str = "job-1",
        view: BatchJobView | Exception | None = None,
        *,
        age: timedelta = timedelta(hours=3),
        line: bool = False,
        **admitted: Any,
    ) -> RefinementJob:
        """A job admitted *age* ago with one open model key; *line* is the usage line
        the worker wrote while it ran."""
        now = datetime.now(UTC)
        started = RefinementRound(round_id=uuid4(), user_id=OWNER)
        job = RefinementJob(
            job_id=uuid4(),
            round_id=started.round_id,
            organization_id=uuid4(),
            batch_job=batch_job,
            admitted_at=now - age,
            **{
                "machine_type": "n2-standard-4",
                "region": "us-east1",
                "disk_gib": 100,
                "external_ip": True,
                **admitted,
            },
        )
        key = PluginRunGatewayRoute(run_id=job.job_id, role="refinement/writer")
        self.store.rows += [started, job, key]
        if view is not None:
            self.batch[batch_job] = view
        if line:
            known = await job_for(self.store, job.job_id, None)
            with compute_accounting_scope(self.accounting):
                await record_machine(self.store, known, ADMITTED)
        return job

    async def tell(self, *batch_jobs: str, state: str = "SUCCEEDED") -> None:
        """Deliver Google's recorded job message, naming each of *batch_jobs*."""
        (recorded,) = [
            message
            for line in RECORDED.read_text().splitlines()
            if (message := json.loads(line)["message"])["attributes"].get("NewJobState")
            == "SUCCEEDED"
        ]
        where = recorded["attributes"]["JobName"].rpartition("/")[0]
        messages = [
            Received(
                f"ack-{name}",
                recorded["attributes"]
                | {"JobName": f"{where}/{name}", "NewJobState": state},
                base64.b64decode(recorded["data"]),
            )
            for name in batch_jobs
        ]
        consumer = EventConsumer(None, "", None, [])  # type: ignore[arg-type]
        with compute_accounting_scope(self.accounting):
            await consumer.handle(refinement_events(self.ends), self, messages)

    async def check(self, **settings: Any) -> None:
        """The worker's own check, as its reconcile runs it."""
        on = {"usage_close_enabled": True, "reconcile_interval_seconds": PASS}
        service = SimpleNamespace(
            refinement_ends=self.ends, _settings=SimpleNamespace(**on | settings)
        )
        with compute_accounting_scope(self.accounting):
            await JobService.close_refinement_jobs(service)  # type: ignore[arg-type]

    def booked(self) -> list[tuple[Any, ...]]:
        """Each closed job: its outcome, payer and times, by its Batch job."""
        names = {
            line.attempt_id: line.attempt_key
            for line in self.store.of(ComputeUsageAttempt)
        }
        return sorted(
            (names[c.attempt_id], c.outcome, c.payer, c.running_at, c.ended_at)
            for c in self.store.of(ComputeUsageClose)
        )

    def line(self) -> ComputeUsageAttempt:
        """The one usage line there is."""
        (line,) = self.store.of(ComputeUsageAttempt)
        return line

    def charges(self) -> int:
        """How often a person was charged."""
        return len(self.store.of(Charge))

    def open_keys(self) -> set[UUID]:
        """The jobs whose model key nothing ended."""
        routes = self.store.of(PluginRunGatewayRoute)
        return {route.run_id for route in routes if route.ended_at is None}


@pytest.fixture
def world() -> World:
    """No job yet."""
    return World()


PAID = (AttemptOutcome.COMPLETED, Payer.USER, STARTED, ENDED)


async def test_a_jobs_end_is_told_and_its_whole_run_booked(world: World) -> None:
    """No message said when it started, as Batch may leave one out: the job's own
    history has the real times. The job is asked for where it was admitted to run."""
    job = await world.admit(view=SUCCEEDED)
    await world.tell("job-1")
    assert world.booked() == [("job-1", *PAID)]
    assert world.charges() == 1
    assert job.ended_at is not None
    assert world.acked == ["ack-job-1"]
    assert world.asked == [f"projects/{PROJECT}/locations/us-east1/jobs/job-1"]


@pytest.mark.parametrize("told", [True, False], ids=["message", "check"])
@pytest.mark.parametrize(
    ("view", "outcome", "payer", "ran"),
    [
        (SUCCEEDED, "completed", Payer.USER, True),
        (_view("RUNNING", "FAILED", why="exit code 1"), "failed", Payer.USER, True),
        (_view("RUNNING", "CANCELLED"), "cancelled", Payer.USER, True),
        (_view("SCHEDULED", "FAILED"), "never_started", Payer.PLATFORM, False),
        (_view("SCHEDULED", "CANCELLED"), "never_started", Payer.PLATFORM, False),
    ],
    ids=["done", "failed", "cancelled", "refused", "unstarted"],
)
async def test_who_pays_for_each_way_a_job_ends(
    world: World,
    told: bool,
    view: BatchJobView,
    outcome: str,
    payer: Payer,
    ran: bool,
) -> None:
    """The person pays for a machine that ran, also when the job failed; not for one
    that never started. Every end stops the job's keys."""
    job = await world.admit(view=view)
    await (world.tell("job-1") if told else world.check())
    started = STARTED if ran else None
    assert world.booked() == [("job-1", AttemptOutcome(outcome), payer, started, ENDED)]
    assert world.charges() == (payer is Payer.USER)
    assert job.ended_at is not None
    assert world.open_keys() == set()


@pytest.mark.parametrize(("why", "lost"), RESERVED, ids=[w[-5:] for w, _ in RESERVED])
async def test_nobody_pays_for_a_machine_google_lost(
    world: World, why: str, lost: bool
) -> None:
    """A job stopped for its own time limit, or one that hung, is still charged."""
    failed = _view("RUNNING", "FAILED", why=TASK_FAILED.format(why))
    await world.admit(view=failed)
    await world.check()
    outcome, payer = (
        (AttemptOutcome.PREEMPTED, Payer.PLATFORM)
        if lost
        else (AttemptOutcome.FAILED, Payer.USER)
    )
    assert world.booked() == [("job-1", outcome, payer, STARTED, ENDED)]
    assert world.charges() == (not lost)


async def test_a_cancelled_job_is_booked_from_cancellation_in_progress(
    world: World,
) -> None:
    """Batch reports CANCELLED after stopping the VM; the close ends when cancellation
    began, not when Batch called the job CANCELLED."""
    view = _view("RUNNING", "CANCELLATION_IN_PROGRESS", "CANCELLED")
    await world.admit(view=view)
    await world.check()
    assert world.booked() == [
        ("job-1", AttemptOutcome.CANCELLED, Payer.USER, STARTED, CANCELLING)
    ]
    assert world.charges() == 1


async def test_an_end_missing_from_the_history_is_the_jobs_last_update(
    world: World,
) -> None:
    """The worker was down for hours: the person doesn't pay for that time."""
    await world.admit(view=replace(RUNNING, state="SUCCEEDED", update_time=ENDED))
    await world.check()
    assert world.booked() == [("job-1", *PAID)]


@pytest.mark.parametrize("seen", [True, False])
async def test_a_start_missing_from_the_final_history_is_the_one_written(
    world: World, seen: bool
) -> None:
    """The worker saw the job run, and Batch's last answer leaves that out: the time is
    still the person's. With no start anywhere, the machine never ran."""
    await world.admit(view=RUNNING if seen else _view("SCHEDULED"))
    await world.check()
    world.batch["job-1"] = _view("SCHEDULED", "SUCCEEDED")
    await world.check()
    unstarted = (AttemptOutcome.NEVER_STARTED, Payer.PLATFORM, None, ENDED)
    assert world.booked() == [("job-1", *(PAID if seen else unstarted))]
    assert world.charges() == seen


@pytest.mark.parametrize("seen", [True, False])
async def test_a_job_is_booked_from_when_its_machine_started(
    world: World, seen: bool
) -> None:
    """Google bills the boot too, whether or not the worker saw the job run. It is asked
    once, at the end: the check repeats for as long as the job runs."""
    booted = world.machines["group0"] = STARTED - timedelta(seconds=59)
    if seen:
        await world.admit(view=replace(RUNNING, task_group="group0"))
        await world.check()
        assert [s.running_at for s in world.store.of(ComputeUsageStart)] == [STARTED]
        assert world.machines_asked == []
        world.batch["job-1"] = replace(SUCCEEDED, task_group="group0")
    else:
        await world.admit(view=replace(SUCCEEDED, task_group="group0"))
    await world.check()
    assert world.booked() == [
        ("job-1", AttemptOutcome.COMPLETED, Payer.USER, booted, ENDED)
    ]


async def test_an_end_batch_gives_no_time_for_is_now(world: World) -> None:
    """Neither the history nor the job says when it ended; the line still closes."""
    await world.admit(view=replace(RUNNING, state="SUCCEEDED", update_time=None))
    before = datetime.now(UTC)
    await world.check()
    [(_, outcome, _, _, ended)] = world.booked()
    assert outcome is AttemptOutcome.COMPLETED
    assert before <= ended <= datetime.now(UTC)


async def test_a_running_job_keeps_its_line_and_its_keys(world: World) -> None:
    """Its start is written once, and nothing is closed."""
    job = await world.admit(view=RUNNING)
    await world.tell("job-1", state="RUNNING")
    await world.check()
    assert [s.running_at for s in world.store.of(ComputeUsageStart)] == [STARTED]
    assert (world.booked(), job.ended_at) == ([], None)
    assert world.open_keys() == {job.job_id}


async def test_the_recorded_job_is_booked_as_the_machine_it_ran_on(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    """Admitted as a small machine, run on one with a GPU, for less a second as a spot
    one. Its size is Google's for an a2-ultragpu-1g."""
    job = await world.admit(view=await _recorded("a2-ultragpu-1g"))
    await world.check()
    line = world.line()
    assert (line.machine_type, line.vcpus, line.memory_mib) == (
        ("a2-ultragpu-1g", 12, 170 * 1024)
    )
    assert (line.gpu_type, line.gpu_count) == ("A100-80GB", 1)
    assert (line.region, line.provisioning_model) == ("us-central1", "SPOT")
    assert line.boot_disk_gib == 50
    (priced,) = world.accounting.priced  # type: ignore[union-attr]
    assert (priced.machine_type, priced.external_ip) == ("a2-ultragpu-1g", True)
    assert world.charges() == 1
    (warned,) = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert str(job.job_id) in warned
    assert "a2-ultragpu-1g" in warned and "n2-standard-4" in warned


async def test_a_job_whose_machine_is_the_admitted_one_is_booked_as_before(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    """The line says whose job it was, what it ran on and when it was admitted."""
    job = await world.admit(view=await _recorded("n2-standard-4"), disk_gib=50)
    (started,) = world.store.of(RefinementRound)
    await world.check()
    line = world.line()
    expected = {
        "attempt_key": "job-1",
        "user_id": OWNER,
        "organization_id": str(job.organization_id),
        "feature": "workflow_refinement",
        "lane": "gcpbatch",
        "subject_kind": "refinement_round",
        "subject_id": str(started.round_id),
        "machine_type": "n2-standard-4",
        "vcpus": 4,
        "memory_mib": 16384,
        "region": "us-east1",
        "provisioning_model": "STANDARD",
        "boot_disk_gib": 50,
        "cost_micros_per_second": 1,
        "charge_micros_per_second": 2,
        "started_at": job.admitted_at,
    }
    assert {name: getattr(line, name) for name in expected} == expected
    assert world.charges() == 1
    assert caplog.records == []


@pytest.mark.parametrize(
    "fact",
    [
        {"machine_type": "n2-standard-16"},
        {"region": "europe-west4"},
        {"provisioning_model": "SPOT"},
        {"boot_disk_gib": 2000},
        {"external_ip": False},
    ],
    ids=lambda fact: next(iter(fact)),
)
async def test_each_fact_google_gives_beats_the_admitted_one(
    world: World, fact: dict[str, Any], caplog: pytest.LogCaptureFixture
) -> None:
    """The price is asked for Google's from the job's start on, and the difference is
    said once however often the job is read."""
    ran_on = replace(ADMITTED, **fact)
    job = await world.admit(view=replace(RUNNING, machine=ran_on))
    await world.tell("job-1", state="RUNNING")
    await world.check()
    world.batch["job-1"] = replace(SUCCEEDED, machine=ran_on)
    await world.check()
    (priced,) = world.accounting.priced  # type: ignore[union-attr]
    ((name, value),) = fact.items()
    assert getattr(priced, name) == value
    assert world.booked() == [("job-1", *PAID)]
    (warned,) = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert str(job.job_id) in warned


async def test_a_disk_google_does_not_size_is_the_admitted_one(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    """Left empty, the disk would cost nothing. It is no difference to warn of."""
    unsized = replace(ADMITTED, boot_disk_gib=None)
    await world.admit(view=replace(SUCCEEDED, machine=unsized))
    await world.check()
    assert world.line().boot_disk_gib == 100
    assert caplog.records == []


async def test_a_job_that_does_not_run_yet_has_no_line(world: World) -> None:
    """The first line is written with the start, so the balance counts it from there."""
    await world.admit(view=_view("SCHEDULED"))
    await world.check()
    assert world.store.of(ComputeUsageAttempt) == []
    world.batch["job-1"] = RUNNING
    await world.check()
    (open_line,) = world.store.of(ComputeUsageActive)
    assert (open_line.attempt_id, open_line.running_at) == (
        world.line().attempt_id,
        STARTED,
    )


async def test_a_machine_google_never_names_is_the_admitted_one(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    """Google may name it while it still runs, so nothing is written until the end."""
    await world.admit(view=replace(RUNNING, machine=None))
    await world.check()
    assert world.store.of(ComputeUsageAttempt) == []
    world.batch["job-1"] = replace(SUCCEEDED, machine=None)
    await world.check()
    assert (world.line().machine_type, world.line().boot_disk_gib) == (
        "n2-standard-4",
        100,
    )
    assert world.booked() == [("job-1", *PAID)]
    assert "names no machine" in caplog.text


@pytest.mark.parametrize(
    ("machine_type", "has_a_price"),
    [
        ("x9-standard-8", False),
        ("x9-mystery", False),
        ("n1-standard-4+nvidia-new-gpu:1", True),
    ],
)
async def test_a_machine_the_app_does_not_know_still_closes(
    world: World, machine_type: str, has_a_price: bool
) -> None:
    """Its line has Google's name. Where nothing prices it, nobody is charged."""
    if not has_a_price:
        world.accounting = None  # the app's own rules, which know no x9
    machine = replace(ADMITTED, machine_type=machine_type)
    job = await world.admit(view=replace(SUCCEEDED, machine=machine))
    await world.check()
    line = world.line()
    assert (line.machine_type, line.gpu_count) == (machine_type, 0)
    assert world.booked() == [("job-1", *PAID)]
    assert (line.charge_micros_per_second is not None) == has_a_price
    assert world.charges() == has_a_price
    assert job.ended_at is not None


async def test_a_job_created_late_is_not_ended_while_it_runs(world: World) -> None:
    """The check comes between admission and Batch's having the job. It says nothing of
    a job admitted since the last check, and the job is there at the next one."""
    job = await world.admit(age=timedelta(seconds=PASS - 60))
    await world.check()
    assert (world.booked(), job.ended_at) == ([], None)
    world.batch["job-1"] = RUNNING
    job.admitted_at -= timedelta(seconds=PASS)
    await world.check()
    assert (world.booked(), job.ended_at) == ([], None)
    assert world.open_keys() == {job.job_id}


@pytest.mark.parametrize("ran", [True, False])
async def test_a_job_batch_does_not_have_is_closed(world: World, ran: bool) -> None:
    """Somebody deleted it, or it was never created. The person pays for neither, and
    a start written while it ran stays in the books."""
    job = await world.admit(view=RUNNING)
    if ran:
        await world.check()
    del world.batch["job-1"]
    before = datetime.now(UTC)
    await world.check()
    assert (
        world.line().machine_type == "n2-standard-4"
    )  # all there is: the admitted one
    ((_, outcome, payer, started, ended),) = world.booked()
    assert (outcome, started) == (
        (AttemptOutcome.PREEMPTED, STARTED)
        if ran
        else (AttemptOutcome.NEVER_STARTED, None)
    )
    assert payer is Payer.PLATFORM
    assert before <= ended <= datetime.now(UTC)
    assert job.ended_at is not None
    assert world.charges() == 0


@pytest.mark.parametrize("told", [True, False], ids=["message", "check"])
async def test_a_job_batch_cannot_be_asked_about_is_left_for_later(
    world: World, told: bool, caplog: pytest.LogCaptureFixture
) -> None:
    """Google being down says nothing of a job: its line stays open and the message
    comes again. A job it did answer for is booked all the same."""
    down = await world.admit("down", ConnectionError("batch is unreachable"))
    await world.admit("fine", SUCCEEDED)
    with pytest.raises(ConnectionError):
        await (world.tell("down", "fine") if told else world.check())
    assert (world.acked, world.nacked) == ([], ["ack-down", "ack-fine"] * told)
    assert world.booked() == [("fine", *PAID)]
    assert down.ended_at is None
    assert "down not booked: batch is unreachable" in caplog.text
    world.batch["down"] = SUCCEEDED
    await world.tell("down", "fine")
    assert world.booked() == [("down", *PAID), ("fine", *PAID)]
    assert world.charges() == 2


async def test_another_systems_job_is_confirmed_and_not_booked(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    """The topic may carry jobs the app never admitted; sending those again helps
    nobody, and Batch is not asked about them."""
    with caplog.at_level(logging.INFO):
        await world.tell("somebody-elses")
    assert (world.acked, world.nacked) == (["ack-somebody-elses"], [])
    assert (world.booked(), world.asked) == ([], [])
    assert "somebody-elses is no refinement job the app admitted" in caplog.text


async def test_the_books_and_the_end_are_one_commit(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When ending the job fails, its close and charge are undone too, so the next
    message does both."""
    job = await world.admit(view=SUCCEEDED, line=True)

    async def fails(*_: Any) -> None:
        """The database goes away."""
        raise ConnectionError("gone")

    with monkeypatch.context() as outage:
        outage.setattr(refinement_ends, "finish_job", fails)
        with pytest.raises(ConnectionError):
            await world.tell("job-1")
    assert world.nacked == ["ack-job-1"]
    assert (world.booked(), world.charges(), job.ended_at) == ([], 0, None)
    assert job.booked_at is None
    assert len(world.store.of(ComputeUsageActive)) == 1
    await world.tell("job-1")
    assert (world.booked(), world.charges()) == ([("job-1", *PAID)], 1)
    assert job.ended_at is not None


async def test_a_job_is_charged_once(world: World) -> None:
    """Its service calls finish first, which writes no charge; then the message comes,
    comes again, and the check runs too."""
    job = await world.admit(view=SUCCEEDED)
    async with world.store.session() as session:
        await finish_job(session, job.job_id, None)
        await session.commit()
    assert (world.booked(), world.charges()) == ([], 0)
    ended_at = job.ended_at
    await world.tell("job-1", "job-1")
    await world.tell("job-1")
    await world.check()
    assert (world.booked(), world.charges()) == ([("job-1", *PAID)], 1)
    assert job.ended_at == ended_at


@pytest.mark.parametrize("finished", [True, False])
@pytest.mark.parametrize("line", [True, False])
async def test_the_check_finds_a_job_until_it_is_booked_not_until_it_ended(
    world: World, finished: bool, line: bool
) -> None:
    """No message came. The job's access is over after its 16 days and it may have
    ended, but its line is open, or was never written: it is charged, once."""
    age = JOB_ACCESS + timedelta(days=1)
    job = await world.admit(view=SUCCEEDED, age=age, line=line)
    if finished:
        job.ended_at = ENDED
    await world.check()
    await world.check()
    assert (world.booked(), world.charges()) == ([("job-1", *PAID)], 1)
    assert len(world.asked) == 1
    (written,) = world.store.of(ComputeUsageAttempt)
    assert written.started_at == job.admitted_at


async def test_a_line_an_older_worker_closed_is_asked_about_once_more(
    world: World,
) -> None:
    """During a release the older worker closes a line and doesn't mark the job. The
    check marks it, charges nobody again, and then leaves the job alone."""
    job = await world.admit(view=SUCCEEDED, line=True)
    with compute_accounting_scope(world.accounting):
        await record_close(
            world.store,
            "job-1",
            running_at=STARTED,
            ended_at=ENDED,
            outcome=AttemptOutcome.COMPLETED,
        )
        await finish_job(world.store, job.job_id, None)
    await world.check()
    assert len(world.asked) == 1
    await world.check()
    assert len(world.asked) == 1
    assert (world.booked(), world.charges()) == ([("job-1", *PAID)], 1)


async def test_the_keys_are_marked_ended_with_the_books_and_revoked_after(
    world: World,
) -> None:
    """The commit that closes the line marks this job's keys and no other's. The
    gateway forgets them only in the cleanup which that commit asks for."""
    await world.admit("ends", SUCCEEDED)
    other = await world.admit("runs", RUNNING)
    commit, seen = world.store.commit, []

    async def noted() -> None:
        """What is in the books as each commit happens."""
        seen.append((len(world.booked()), world.open_keys() == {other.job_id}))
        await commit()

    world.store.commit = noted  # type: ignore[method-assign]
    world.store.sync_session.info.clear()
    await world.tell("ends")
    assert seen == [(1, True)]
    assert world.store.sync_session.info == {CLEANUP_KEY: True}
    released = [route.released_at for route in world.store.of(PluginRunGatewayRoute)]
    assert released == [None, None]


async def test_one_job_ended_twice_at_once_is_charged_once(world: World) -> None:
    """The message and the check may both read the job before either has booked it."""
    await world.admit(view=SUCCEEDED)
    both = asyncio.Barrier(2)
    read = world._get_job

    async def together(name: str) -> BatchJobView:
        """Answer once both have asked."""
        found = await read(name)
        await both.wait()
        return found

    world.ends._get_job = together
    async with asyncio.timeout(5):  # one that never asks leaves the other waiting
        await asyncio.gather(world.tell("job-1"), world.check())
    assert (world.booked(), world.charges()) == ([("job-1", *PAID)], 1)


def _worker(**changed: Any) -> WorkerSettings:
    """The worker's settings, with *changed* ones."""
    return WorkerSettings(_env_file=None, **changed)


def _core(project: str = PROJECT) -> Any:
    """The settings that name the Batch project."""
    return SimpleNamespace(gcpbatch=SimpleNamespace(project=project, region="us-east1"))


async def test_without_the_subscription_the_check_does_the_work(world: World) -> None:
    """The topic may not exist yet: no message is read, and a job is still booked."""
    settings = _worker(refinement_events_subscription="")
    assert settings.refinement_events_subscription is None
    assert (
        await build_event_consumer(settings, _core(), None, None, world.ends)  # type: ignore[arg-type]
        is None
    )
    await world.admit(view=SUCCEEDED)
    await world.check()
    assert (world.booked(), world.charges()) == ([("job-1", *PAID)], 1)


@pytest.mark.parametrize(
    "off", [{"usage_close_enabled": False}, {"reconcile_interval_seconds": 0}]
)
async def test_the_check_is_off_where_usage_is_not_closed(
    world: World, off: dict[str, Any]
) -> None:
    """A second deployment on the same project must not book the first one's jobs."""
    await world.admit(view=SUCCEEDED)
    await world.check(**off)
    assert (world.booked(), world.asked) == ([], [])


async def test_a_worker_that_reads_neither_asks_batch_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """It takes the check, or the subscription, and a Batch project; anything less
    signs in nowhere."""
    signed_in: list[Any] = []

    async def credentials(settings: Any) -> Any:
        """Note the sign-in, and stop there."""
        signed_in.append(settings)
        raise PermissionError("signed in")

    monkeypatch.setattr("ge_core.adapters.factory.gcp_worker_credentials", credentials)
    off = _worker(usage_close_enabled=False)
    named = _worker(
        usage_close_enabled=False, refinement_events_subscription="projects/p/s"
    )
    closes = _worker(usage_close_enabled=True)
    assert await build_refinement_ends(off, _core(), None) is None  # type: ignore[arg-type]
    assert await build_refinement_ends(closes, _core(""), None) is None  # type: ignore[arg-type]
    assert signed_in == []
    for wanted in (named, closes):
        with pytest.raises(PermissionError):
            await build_refinement_ends(wanted, _core(), None)  # type: ignore[arg-type]
