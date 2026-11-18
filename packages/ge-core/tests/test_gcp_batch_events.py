"""A Batch job names the events topic, reports its next deadline, and shows the
sweep and reconcile what moved without an event (U6)."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

from google.cloud import batch_v1

from ge_core.adapters.gcp_batch_runner import BatchLook, GcpBatchRunner
from ge_core.gcp_batch.client import GoogleBatchClient
from ge_core.gcp_batch.handle import BatchPhase, GcpBatchHandle
from ge_core.gcp_batch.placement import GLOBAL_CPUS_METRIC
from ge_core.gcp_batch.testing import FakeReservations, Harness, batch_settings
from ge_core.ports.runner import RunHandle, RunStatus

TOPIC = "projects/ge-test/topics/ge-batch-events"


def _typed(handle: RunHandle) -> GcpBatchHandle:
    """The Batch handle inside a launched job's `RunHandle`."""
    assert handle.external_ref is not None
    return GcpBatchHandle.model_validate_json(handle.external_ref)


async def test_each_job_names_the_events_topic_for_its_state_changes(
    tmp_path: Path,
) -> None:
    """A configured topic reaches the job as a `JOB_STATE_CHANGED` notification."""
    h = Harness(tmp_path, settings=batch_settings(events_topic=TOPIC))
    await h.launch(h.spec())
    [request] = h.batch.requests
    assert request.notification_topic == TOPIC
    job = GoogleBatchClient._build(
        GoogleBatchClient.__new__(GoogleBatchClient), request
    )
    [notification] = job.notifications
    assert notification.pubsub_topic == TOPIC
    assert notification.message.type_ == batch_v1.JobNotification.Type.JOB_STATE_CHANGED


async def test_without_a_topic_a_job_asks_for_no_notification(tmp_path: Path) -> None:
    """With no topic set, the job carries no notification."""
    h = Harness(tmp_path)
    await h.launch(h.spec())
    [request] = h.batch.requests
    assert request.notification_topic is None
    job = GoogleBatchClient._build(
        GoogleBatchClient.__new__(GoogleBatchClient), request
    )
    assert list(job.notifications) == []


async def test_a_scheduled_job_looks_again_at_its_placement_timeout(
    tmp_path: Path,
) -> None:
    """SCHEDULED sends no further event, so the handle arms the placement timeout."""
    h = Harness(tmp_path)
    spec = h.spec()
    handle = await h.launch(spec)
    h.batch.set_state(h.job_name(spec.job_id, BatchPhase.AGENT), "SCHEDULED", at=h.now)
    handle = await h.runner.status(handle)
    timeout = timedelta(seconds=h.settings.placement_timeout_seconds)
    assert handle.next_look_at == h.now + timeout
    assert handle.placement_held is False


async def test_a_running_job_waits_only_for_its_event(tmp_path: Path) -> None:
    """A RUNNING job arms no due time and holds no placement."""
    h = Harness(tmp_path)
    spec = h.spec()
    handle = await h.launch(spec)
    h.batch.set_state(h.job_name(spec.job_id, BatchPhase.AGENT), "RUNNING", at=h.now)
    handle = await h.runner.status(handle)
    assert handle.status is RunStatus.RUNNING
    assert handle.next_look_at is None
    assert handle.placement_held is False


async def test_a_hop_held_by_global_quota_joins_the_held_sweep(tmp_path: Path) -> None:
    """A hop keeps its ended job's name; quota returning sends no event, so the sweep
    must retry it."""
    h = Harness(
        tmp_path,
        settings=batch_settings(
            reserve_first=True,
            zones=["us-east1-b", "us-east1-c"],
            fallback_machine_type="c2d-standard-4",
        ),
    )
    h.reservations = FakeReservations(  # type: ignore[attr-defined]
        {("us-east1-b", "e2-standard-4"), ("us-east1-c", "e2-standard-4")}
    )
    h.batch.reservations = h.reservations  # type: ignore[attr-defined]
    h.batch.async_cancel = True
    spec = h.spec()
    handle = await h.launch(spec)
    first = h.job_name(spec.job_id, BatchPhase.AGENT)
    h.batch.set_state(first, "SCHEDULED", at=h.now)
    h.now += timedelta(seconds=h.settings.placement_timeout_seconds + 1)
    handle = await h.runner.status(handle)
    assert _typed(handle).advance_pending is not None
    assert h.capacity is not None
    h.capacity.project[GLOBAL_CPUS_METRIC] = (32.0, 32.0)
    h.batch.set_state(first, "CANCELLED")
    handle = await h.runner.status(handle)
    typed = _typed(handle)
    assert handle.status is RunStatus.RUNNING and typed.live().job_name == first
    assert typed.live().quota_held_at is not None
    assert handle.placement_held is True


async def test_a_job_held_by_global_quota_looks_again_at_its_hold_ceiling(
    tmp_path: Path,
) -> None:
    """A quota hold has no event to end it, so the handle arms the hold's ceiling."""
    h = Harness(
        tmp_path,
        settings=batch_settings(
            reserve_first=True,
            zones=["us-east1-b", "us-east1-c"],
            fallback_machine_type="c2d-standard-4",
        ),
    )
    h.reservations = FakeReservations(  # type: ignore[attr-defined]
        {("us-east1-b", "e2-standard-4"), ("us-east1-c", "e2-standard-4")}
    )
    h.batch.reservations = h.reservations  # type: ignore[attr-defined]
    assert h.capacity is not None
    h.capacity.project[GLOBAL_CPUS_METRIC] = (32.0, 32.0)
    handle = await h.launch(h.spec())
    assert h.batch.requests == []
    assert handle.status is RunStatus.RUNNING and handle.placement_held is True
    held_at = _typed(handle).agent.quota_held_at
    assert held_at is not None
    ceiling = timedelta(seconds=h.settings.quota_hold_total_seconds)
    assert handle.next_look_at == held_at + ceiling


async def test_the_sweep_sees_only_status_events_the_handle_has_not(
    tmp_path: Path,
) -> None:
    """Quota and stock-out stalls arrive only as status events (U1 found no message)."""
    h = Harness(tmp_path)
    spec = h.spec()
    handle = await h.launch(spec)
    name = h.job_name(spec.job_id, BatchPhase.AGENT)
    h.batch.set_state(name, "QUEUED", at=h.now)
    handle = await h.runner.status(handle)
    assert handle.external_ref is not None
    views = await h.runner.batch_views([handle.external_ref])
    assert GcpBatchRunner.batch_look(handle.external_ref, views, settled=False) is None

    h.batch.set_state(
        name,
        "QUEUED",
        at=h.now + timedelta(seconds=30),
        description="Quota checking process decided to delay scheduling for the job",
    )
    views = await h.runner.batch_views([handle.external_ref])
    look = GcpBatchRunner.batch_look(handle.external_ref, views, settled=False)
    assert look == BatchLook(False, h.now + timedelta(seconds=30))


async def test_a_handle_with_no_job_yet_or_that_ended_is_neither_read_nor_looked_at(
    tmp_path: Path,
) -> None:
    """Both looks skip a handle whose live phase has no job yet or that has ended,
    by the one rule `batch_views` and `batch_look` share."""
    h = Harness(tmp_path)
    handle = await h.launch(h.spec())
    typed = _typed(handle)
    held = typed.agent.model_copy(update={"job_name": None, "created_at": None})
    unplaced = typed.model_copy(update={"agent": held}).model_dump_json()
    ended = typed.model_copy(
        update={"terminal_status": RunStatus.SUCCEEDED.value}
    ).model_dump_json()
    h.batch.got.clear()
    views = await h.runner.batch_views([unplaced, ended])
    assert views == {} and h.batch.got == []
    for ref in (unplaced, ended):
        for settled in (False, True):
            assert GcpBatchRunner.batch_look(ref, views, settled=settled) is None


async def test_the_reads_for_one_look_overlap(tmp_path: Path) -> None:
    """The reads for one look overlap, so a pass does not wait for each running row's
    read in turn."""
    h = Harness(tmp_path)
    refs = []
    for _ in range(2):
        handle = await h.launch(h.spec())
        assert handle.external_ref is not None
        refs.append(handle.external_ref)
    h.batch.yield_on_get, h.batch.most_gets_in_flight = True, 0
    assert len(await h.runner.batch_views(refs)) == 2
    assert h.batch.most_gets_in_flight == 2


async def test_two_handles_naming_one_job_cost_one_read(tmp_path: Path) -> None:
    """The look reads each named job once, however many handles name it."""
    h = Harness(tmp_path)
    spec = h.spec()
    handle = await h.launch(spec)
    assert handle.external_ref is not None
    name = h.job_name(spec.job_id, BatchPhase.AGENT)
    h.batch.got.clear()
    views = await h.runner.batch_views([handle.external_ref, handle.external_ref])
    assert list(views) == [name]
    assert h.batch.got == [name]


async def test_an_ended_job_is_left_to_its_event_until_the_reconcile(
    tmp_path: Path,
) -> None:
    """The live sweep skips an ended job; only the settled look reports it."""
    h = Harness(tmp_path)
    spec = h.spec()
    handle = await h.launch(spec)
    assert handle.external_ref is not None
    name = h.job_name(spec.job_id, BatchPhase.AGENT)
    h.batch.set_state(name, "SUCCEEDED", at=h.now + timedelta(minutes=5))
    views = await h.runner.batch_views([handle.external_ref])
    assert GcpBatchRunner.batch_look(handle.external_ref, views, settled=False) is None
    assert GcpBatchRunner.batch_look(
        handle.external_ref, views, settled=True
    ) == BatchLook(False, h.now + timedelta(minutes=5))

    del h.batch.jobs[name]
    views = await h.runner.batch_views([handle.external_ref])
    missing = GcpBatchRunner.batch_look(handle.external_ref, views, settled=True)
    assert missing == BatchLook(True, _typed(handle).agent.created_at)
