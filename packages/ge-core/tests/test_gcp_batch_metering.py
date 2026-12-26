"""The Batch runner records each attempt before its create and closes what ends."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from ge_core.gcp_batch.client import (
    CANCELLATION_IN_PROGRESS,
    CANCELLED,
    RUNNING,
    SCHEDULED,
    SUCCEEDED,
    BatchEvent,
    BatchJobView,
    event_times,
)
from ge_core.gcp_batch.handle import batch_job_id
from ge_core.gcp_batch.manifest import BatchPhase
from ge_core.gcp_batch.testing import REGION, Harness
from ge_core.ports.runner import LaunchRecord, PhaseEnding, RunnerLaunchMetering


class RecordingMeter:
    """Keeps each event with how many creates Batch had seen when it arrived."""

    def __init__(self, harness: Harness) -> None:
        """Watch *harness*'s fake Batch."""
        self.harness = harness
        self.launched_at: list[tuple[LaunchRecord, int]] = []
        self.starts: list[tuple[str, datetime]] = []
        self.endings: list[PhaseEnding] = []

    async def launched(self, record: LaunchRecord) -> None:
        """Note the launch and the creates already made."""
        self.launched_at.append((record, len(self.harness.batch.requests)))

    async def started(self, attempt_key: str, running_at: datetime) -> None:
        """Note the start timestamp."""
        self.starts.append((attempt_key, running_at))

    async def ended(self, ending: PhaseEnding) -> None:
        """Note the ending."""
        self.endings.append(ending)


def _metered(tmp_path: Path) -> tuple[Harness, RecordingMeter]:
    """A harness whose runner reports to a recording meter."""
    h = Harness(tmp_path)
    meter = RecordingMeter(h)
    assert isinstance(h.runner, RunnerLaunchMetering)
    h.runner.use_launch_meter(meter)
    return h, meter


async def test_each_phase_is_recorded_before_its_create(tmp_path: Path) -> None:
    """Agent and grader each get a record before Batch sees the create request."""
    h, meter = _metered(tmp_path)
    spec = h.spec()
    handle = await h.launch(spec)
    agent = h.job_name(spec.job_id, BatchPhase.AGENT)
    h.batch.set_state(agent, RUNNING)
    handle = await h.runner.status(handle)
    h.batch.set_state(agent, SUCCEEDED)
    await h.ship_done(spec.job_id, BatchPhase.AGENT)
    handle = await h.runner.status(handle)

    assert [(r.attempt_key, seen) for r, seen in meter.launched_at] == [
        (batch_job_id(spec.job_id, BatchPhase.AGENT), 0),
        (batch_job_id(spec.job_id, BatchPhase.GRADER), 1),
    ]
    first = meter.launched_at[0][0]
    assert (first.phase, first.machine_type, first.region) == (
        "agent",
        h.batch.requests[0].machine_type,
        REGION,
    )
    assert first.provisioning_model == "STANDARD"
    # The agent phase reports its start once when entering RUNNING.
    assert [key for key, _ in meter.starts] == [
        batch_job_id(spec.job_id, BatchPhase.AGENT)
    ]
    # The agent phase's close lands before the grader runs, with its own times.
    (ending,) = meter.endings
    assert ending.attempt_key == batch_job_id(spec.job_id, BatchPhase.AGENT)
    assert ending.completed and ending.running_at is not None
    assert ending.machine_type == h.batch.requests[0].machine_type
    assert meter.starts[0][1] == ending.running_at


async def test_a_replaced_attempt_is_closed_and_the_new_one_recorded(
    tmp_path: Path,
) -> None:
    """A stalled placement re-creates the job: the first attempt closes, -r1 records."""
    h, meter = _metered(tmp_path)
    h.batch.async_cancel = True
    spec = h.spec()
    handle = await h.launch(spec)
    first = h.job_name(spec.job_id, BatchPhase.AGENT)
    h.batch.set_state(first, SCHEDULED, at=h.now)
    h.now += timedelta(seconds=700)
    handle = await h.runner.status(handle)
    h.batch.set_state(first, CANCELLED)
    handle = await h.runner.status(handle)

    assert [r.attempt_key for r, _ in meter.launched_at] == [
        batch_job_id(spec.job_id, BatchPhase.AGENT),
        batch_job_id(spec.job_id, BatchPhase.AGENT, 1),
    ]
    assert meter.launched_at[1][0].attempt == 1
    (ending,) = meter.endings
    assert ending.attempt_key == batch_job_id(spec.job_id, BatchPhase.AGENT)
    assert not ending.completed and ending.running_at is None


async def test_a_job_local_copy_keeps_reporting_to_the_shared_meter(
    tmp_path: Path,
) -> None:
    """A per-job image pin copies the runner; the copy still reports its launches."""
    h, meter = _metered(tmp_path)
    h.runner = h.runner.for_runner_image(h.settings.runner_image or "")
    await h.launch(h.spec())
    assert len(meter.launched_at) == 1


async def test_a_failed_meter_only_read_never_blocks_the_handle_write(
    tmp_path: Path,
) -> None:
    """PR 1048 review: the prior-handle read exists only for the meter, so its
    failure is logged and the handle is still saved before the provider call."""
    h, meter = _metered(tmp_path)
    spec = h.spec()
    await h.launch(spec)
    typed = await h.runner.read_typed_handle(spec.job_id)
    assert typed is not None
    saved: list[str] = []
    real_save = h.handles.save

    async def broken_load(job_id):  # noqa: ANN001, ANN202
        """The handle row cannot be read."""
        raise ConnectionError("database down")

    async def save(job_id, provider, raw):  # noqa: ANN001, ANN202
        """Save through the fake, noting the write."""
        saved.append(raw)
        await real_save(job_id, provider, raw)

    h.handles.load = broken_load  # type: ignore[method-assign]
    h.handles.save = save  # type: ignore[method-assign]
    await h.runner._write_handle(typed)

    assert saved and meter.endings == []


async def test_a_phases_usage_reaches_its_ending_and_its_record(
    tmp_path: Path,
) -> None:
    """The VM's usage.json, read when its done.json is, rides the phase's ending to the
    books and stays on the handle for a close at job terminal; none is None."""
    from ge_core.gcp_batch.handle import GcpBatchHandle
    from ge_core.gcp_batch.manifest import usage_object
    from ge_core.gcp_batch.usage import PhaseUsage

    h, meter = _metered(tmp_path)
    spec = h.spec()
    handle = await h.launch(spec)
    agent = h.job_name(spec.job_id, BatchPhase.AGENT)
    h.batch.set_state(agent, RUNNING)
    handle = await h.runner.status(handle)
    h.batch.set_state(agent, SUCCEEDED)
    used = PhaseUsage(trial_memory_peak_mib=3072, trial_cpu_peak_cores=1.5, samples=4)
    await h.named.write(
        usage_object(spec.job_id, BatchPhase.AGENT), used.model_dump_json().encode()
    )
    await h.ship_done(spec.job_id, BatchPhase.AGENT)
    handle = await h.runner.status(handle)

    (ending,) = meter.endings
    assert ending.usage is not None
    assert PhaseUsage.model_validate(ending.usage) == used
    assert handle.external_ref is not None
    typed = GcpBatchHandle.model_validate_json(handle.external_ref)
    assert typed.agent.usage == used
    assert typed.grader is not None and typed.grader.usage is None


async def test_a_disk_peak_is_held_to_the_disk_its_phase_launched_on(
    tmp_path: Path,
) -> None:
    """usage.json sits in shared jobs/ scratch, so a forged 400 GiB peak on a 70 GB
    agent disk is stored as 70, what a real full disk reads; a real 30 stays 30."""
    from ge_core.gcp_batch.handle import GcpBatchHandle
    from ge_core.gcp_batch.manifest import KEPT_BOOT_DISK, usage_object
    from ge_core.gcp_batch.usage import PhaseUsage

    stored = []
    for claimed in (400, 30):
        h, meter = _metered(tmp_path / str(claimed))
        spec = h.spec(**{KEPT_BOOT_DISK: 70})
        handle = await h.launch(spec)
        h.batch.set_state(h.job_name(spec.job_id, BatchPhase.AGENT), SUCCEEDED)
        used = PhaseUsage(disk_peak_gib=claimed, samples=4)
        await h.named.write(
            usage_object(spec.job_id, BatchPhase.AGENT), used.model_dump_json().encode()
        )
        await h.ship_done(spec.job_id, BatchPhase.AGENT)
        handle = await h.runner.status(handle)
        assert handle.external_ref is not None
        typed = GcpBatchHandle.model_validate_json(handle.external_ref)
        assert typed.boot_disk_gb == 70
        (ending,) = meter.endings
        assert ending.usage is not None
        stored.append(PhaseUsage.model_validate(ending.usage).disk_peak_gib)

    assert stored == [70, 30]


async def test_running_phase_retries_start_on_subsequent_handle_write(
    tmp_path: Path,
) -> None:
    """Codex P2: a running phase retries start reporting on later handle writes so a
    transient error or pre-migration handle recovers, and stops once ended."""
    h, meter = _metered(tmp_path)
    spec = h.spec()
    handle = await h.launch(spec)
    agent = h.job_name(spec.job_id, BatchPhase.AGENT)
    h.batch.set_state(agent, RUNNING)
    handle = await h.runner.status(handle)
    assert len(meter.starts) == 1
    expected_key, expected_running_at = meter.starts[0]

    # Simulate a later handle write while the phase is still RUNNING (e.g. retry after
    # transient start write failure, or a handle already running before rollout).
    typed = await h.runner.read_typed_handle(spec.job_id)
    assert typed is not None
    await h.runner._write_handle(typed)
    assert meter.starts == [
        (expected_key, expected_running_at),
        (expected_key, expected_running_at),
    ]

    # Once the phase succeeds, no further start is emitted for that ended phase.
    h.batch.set_state(agent, SUCCEEDED)
    await h.ship_done(spec.job_id, BatchPhase.AGENT)
    await h.runner.status(handle)
    assert len(meter.starts) == 2


async def test_a_phase_is_metered_from_when_its_machine_started(
    tmp_path: Path,
) -> None:
    """Google bills the boot too; placement still goes by when the job ran."""
    h, meter = _metered(tmp_path)
    spec = h.spec()
    handle = await h.launch(spec)
    agent = h.job_name(spec.job_id, BatchPhase.AGENT)
    ran = h.now
    booted = h.batch.machine_starts[agent] = ran - timedelta(seconds=59)
    h.batch.set_state(agent, RUNNING, at=ran)
    handle = await h.runner.status(handle)
    h.batch.set_state(agent, SUCCEEDED, at=ran + timedelta(minutes=30))
    await h.ship_done(spec.job_id, BatchPhase.AGENT)
    handle = await h.runner.status(handle)

    key = batch_job_id(spec.job_id, BatchPhase.AGENT)
    assert meter.starts == [(key, booted)]
    (ending,) = meter.endings
    assert ending.running_at == booted
    typed = await h.runner.read_typed_handle(spec.job_id)
    assert typed is not None and typed.agent is not None
    assert typed.agent.running_at == ran
    # Read once: the machine's start never changes.
    assert h.batch.machine_reads == [f"{agent}/taskGroups/group0"]


async def test_a_start_unread_while_the_phase_ran_is_read_at_its_end(
    tmp_path: Path,
) -> None:
    """A refused read holds nothing back, and the close still has the real start."""
    h, meter = _metered(tmp_path)
    spec = h.spec()
    handle = await h.launch(spec)
    agent = h.job_name(spec.job_id, BatchPhase.AGENT)
    h.batch.machine_read_error = PermissionError("compute.zoneOperations.list")
    h.batch.set_state(agent, RUNNING, at=h.now)
    handle = await h.runner.status(handle)
    assert [started for _, started in meter.starts] == [h.now]

    h.batch.machine_read_error = None
    booted = h.batch.machine_starts[agent] = h.now - timedelta(seconds=59)
    h.batch.set_state(agent, SUCCEEDED, at=h.now + timedelta(minutes=30))
    await h.ship_done(spec.job_id, BatchPhase.AGENT)
    await h.runner.status(handle)
    assert [ending.running_at for ending in meter.endings] == [booted]


async def test_a_cancelled_phase_reports_when_its_machine_started(
    tmp_path: Path,
) -> None:
    """Cancelled before any look saw it run, it is closed from the phase report."""
    h, _ = _metered(tmp_path)
    spec = h.spec()
    handle = await h.launch(spec)
    agent = h.job_name(spec.job_id, BatchPhase.AGENT)
    booted = h.batch.machine_starts[agent] = h.now - timedelta(seconds=59)
    h.batch.set_state(agent, RUNNING, at=h.now)
    await h.runner.cancel(handle)
    typed = await h.runner.read_typed_handle(spec.job_id)
    assert typed is not None
    report = h.runner._phases_payload(typed)["phases"]["agent"]
    assert datetime.fromisoformat(report["machine_started_at"]) == booted


async def test_a_phase_that_never_ran_asks_for_no_machine(tmp_path: Path) -> None:
    """A job still waiting for capacity has none."""
    h, _ = _metered(tmp_path)
    spec = h.spec()
    handle = await h.launch(spec)
    h.batch.set_state(h.job_name(spec.job_id, BatchPhase.AGENT), SCHEDULED, at=h.now)
    await h.runner.status(handle)
    assert h.batch.machine_reads == []


async def test_a_cancelled_phase_ends_at_cancellation_in_progress(
    tmp_path: Path,
) -> None:
    """Batch stops the VM before it reports CANCELLED, so the phase ends at
    CANCELLATION_IN_PROGRESS; while cancelling it still has no end."""
    h, _ = _metered(tmp_path)
    h.batch.async_cancel = True
    spec = h.spec()
    handle = await h.launch(spec)
    agent = h.job_name(spec.job_id, BatchPhase.AGENT)
    t0 = h.now = datetime(2026, 8, 28, 12, 4, tzinfo=UTC)
    h.batch.set_state(agent, RUNNING, at=t0)
    handle = await h.runner.status(handle)
    typed = await h.runner.read_typed_handle(spec.job_id)
    assert typed is not None and typed.agent is not None
    assert typed.agent.ended_at is None
    handle = await h.runner.cancel(handle)
    typed = await h.runner.read_typed_handle(spec.job_id)
    assert typed is not None and typed.agent is not None
    assert typed.agent.state == CANCELLATION_IN_PROGRESS
    assert typed.agent.ended_at is None
    h.batch.set_state(agent, CANCELLED, at=t0 + timedelta(seconds=130))
    await h.runner.status(handle)
    typed = await h.runner.read_typed_handle(spec.job_id)
    assert typed is not None and typed.agent is not None
    assert typed.agent.ended_at == t0 + timedelta(seconds=60)


T0 = datetime(2026, 12, 20, tzinfo=UTC)


def _states_view(*states: tuple[str, int]) -> BatchJobView:
    """A view whose status events move through each (state, seconds) pair."""
    previous = "QUEUED"
    events = []
    for state, seconds in states:
        events.append(
            BatchEvent(
                "STATUS_CHANGED",
                T0 + timedelta(seconds=seconds),
                f"Job state is set from {previous} to {state}",
            )
        )
        previous = state
    return BatchJobView(name="j", uid="u", state=previous, events=tuple(events))


@pytest.mark.parametrize(
    ("states", "expected_ended"),
    [
        (
            (
                ("RUNNING", 0),
                ("CANCELLATION_IN_PROGRESS", 60),
                ("CANCELLED", 130),
            ),
            60,
        ),
        ((("RUNNING", 0), ("CANCELLATION_IN_PROGRESS", 60)), None),
        (
            (
                ("RUNNING", 0),
                ("CANCELLATION_IN_PROGRESS", 60),
                ("SUCCEEDED", 130),
            ),
            130,
        ),
        ((("RUNNING", 0), ("CANCELLED", 130)), 130),
    ],
    ids=["cancelled", "cancelling", "succeeded", "no-cancel-event"],
)
def test_event_times_ends_a_cancelled_job_at_cancellation_in_progress(
    states: tuple[tuple[str, int], ...], expected_ended: int | None
) -> None:
    """A terminal CANCELLED job ends when cancellation began; other ends keep their
    own time and a job still cancelling has no end yet."""
    view = _states_view(*states)
    running, ended = event_times(view)
    assert running == T0
    assert ended == (
        None if expected_ended is None else T0 + timedelta(seconds=expected_ended)
    )


async def test_preempted_spot_slices_split_from_the_counting_run(
    tmp_path: Path,
) -> None:
    """A Spot phase preempted once then succeeding puts slice 1 on `preempted_slices`
    with its boot time and starts the counting attempt at slice 2's RUNNING time."""
    from ge_core.gcp_batch.client import PreemptedSlice, TaskPreemptions

    h, meter = _metered(tmp_path)
    h.settings = h.settings.model_copy(update={"provisioning_model": "SPOT"})
    h.runner._settings = h.settings
    spec = h.spec()
    handle = await h.launch(spec)
    agent = h.job_name(spec.job_id, BatchPhase.AGENT)
    ran1 = h.now
    boot1 = h.batch.machine_starts[agent] = ran1 - timedelta(seconds=55)
    preempt1 = ran1 + timedelta(minutes=6)
    ran2 = ran1 + timedelta(minutes=8)
    end2 = ran1 + timedelta(minutes=15)
    h.batch.preemptions[agent] = TaskPreemptions(
        preempted_slices=(PreemptedSlice(ran1, preempt1),),
        final_preempted=False,
        final_running_at=ran2,
    )
    h.batch.set_state(agent, RUNNING, at=ran1)
    handle = await h.runner.status(handle)
    h.batch.set_state(agent, SUCCEEDED, at=end2)
    await h.ship_done(spec.job_id, BatchPhase.AGENT)
    await h.runner.status(handle)

    (ending,) = meter.endings
    assert ending.completed is True
    assert ending.running_at == ran2
    assert ending.ended_at == end2
    assert [
        (datetime.fromisoformat(s["running_at"]), datetime.fromisoformat(s["ended_at"]))
        for s in ending.preempted_slices
    ] == [(boot1, preempt1)]


async def test_exhausted_spot_retries_mark_handle_preempted_and_keep_failure_reason(
    tmp_path: Path,
) -> None:
    """Non-operator Spot retries exhausted record `preempted=True` and keep failure."""
    from ge_core.gcp_batch.client import FAILED, PreemptedSlice, TaskPreemptions

    h, _ = _metered(tmp_path)
    h.settings = h.settings.model_copy(update={"provisioning_model": "SPOT"})
    h.runner._settings = h.settings
    spec = h.spec()
    handle = await h.launch(spec)
    agent = h.job_name(spec.job_id, BatchPhase.AGENT)
    ran1 = h.now
    preempt1 = ran1 + timedelta(minutes=4)
    ran2 = ran1 + timedelta(minutes=6)
    end2 = ran1 + timedelta(minutes=9)
    h.batch.preemptions[agent] = TaskPreemptions(
        preempted_slices=(PreemptedSlice(ran1, preempt1),),
        final_preempted=True,
        final_running_at=ran2,
    )
    h.batch.set_state(agent, RUNNING, at=ran1)
    handle = await h.runner.status(handle)
    h.batch.set_state(agent, FAILED, at=end2)
    done = await h.runner.status(handle)

    assert done.failure_reason == "batch_job_failed"
    assert done.failure_retryable is False
    typed = await h.runner.read_typed_handle(spec.job_id)
    assert typed is not None and typed.agent is not None
    assert typed.agent.preempted is True
    assert typed.agent.final_running_at == ran2
    assert [(s.running_at, s.ended_at) for s in typed.agent.preempted_slices] == [
        (ran1, preempt1)
    ]
    assert h.batch.preemption_reads == [f"{agent}/taskGroups/group0"]


async def test_standard_phase_skips_preemption_reads_and_spot_fails_open(
    tmp_path: Path,
) -> None:
    """STANDARD jobs skip `task_preemptions`; Spot read errors fail open."""
    h, meter = _metered(tmp_path / "std")
    spec = h.spec()
    handle = await h.launch(spec)
    agent = h.job_name(spec.job_id, BatchPhase.AGENT)
    h.batch.set_state(agent, RUNNING, at=h.now)
    handle = await h.runner.status(handle)
    h.batch.set_state(agent, SUCCEEDED, at=h.now + timedelta(minutes=2))
    await h.ship_done(spec.job_id, BatchPhase.AGENT)
    await h.runner.status(handle)
    assert h.batch.preemption_reads == []

    h2, meter2 = _metered(tmp_path / "spot")
    h2.settings = h2.settings.model_copy(update={"provisioning_model": "SPOT"})
    h2.runner._settings = h2.settings
    h2.batch.preemption_read_error = RuntimeError("get_task 503")
    spec2 = h2.spec()
    handle2 = await h2.launch(spec2)
    agent2 = h2.job_name(spec2.job_id, BatchPhase.AGENT)
    h2.batch.set_state(agent2, RUNNING, at=h2.now)
    handle2 = await h2.runner.status(handle2)
    h2.batch.set_state(agent2, SUCCEEDED, at=h2.now + timedelta(minutes=2))
    await h2.ship_done(spec2.job_id, BatchPhase.AGENT)
    await h2.runner.status(handle2)
    (ending,) = meter2.endings
    assert ending.completed is True
    assert ending.preempted_slices == []
    assert ending.running_at == h2.now


async def test_direct_cancel_captures_preempted_spot_slices(tmp_path: Path) -> None:
    """`cancel()` observing CANCELLED immediately still records prior 50001 slices."""
    from ge_core.gcp_batch.client import PreemptedSlice, TaskPreemptions

    h, _ = _metered(tmp_path)
    h.settings = h.settings.model_copy(update={"provisioning_model": "SPOT"})
    h.runner._settings = h.settings
    spec = h.spec()
    handle = await h.launch(spec)
    agent = h.job_name(spec.job_id, BatchPhase.AGENT)
    ran1 = h.now
    preempt1 = ran1 + timedelta(minutes=4)
    ran2 = ran1 + timedelta(minutes=6)
    h.batch.preemptions[agent] = TaskPreemptions(
        preempted_slices=(PreemptedSlice(ran1, preempt1),),
        final_preempted=False,
        final_running_at=ran2,
    )
    h.batch.set_state(agent, RUNNING, at=ran1)
    handle = await h.runner.status(handle)
    cancelled = await h.runner.cancel(handle)

    assert cancelled.status.value == "cancelled"
    typed = await h.runner.read_typed_handle(spec.job_id)
    assert typed is not None and typed.agent is not None
    assert typed.agent.final_running_at == ran2
    assert [(s.running_at, s.ended_at) for s in typed.agent.preempted_slices] == [
        (ran1, preempt1)
    ]
    assert h.batch.preemption_reads == [f"{agent}/taskGroups/group0"]
