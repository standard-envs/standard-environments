"""Pause and Resume for Batch trials holding reservations."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from test_gcp_batch_runner import (
    RecordingObserver,
    _quota_bound,
    _restart_preparation_runner,
    _typed,
)

from ge_core.gcp_batch.client import CANCELLED, RUNNING, SCHEDULED, SUCCEEDED
from ge_core.gcp_batch.manifest import BatchPhase
from ge_core.gcp_batch.placement import GLOBAL_CPUS_METRIC
from ge_core.gcp_batch.testing import FakeReservations
from ge_core.ports.runner import RunStatus


class PauseObserver(RecordingObserver):
    """Model the group's stored pause flag."""

    paused = False
    pause_at = datetime(2026, 11, 20, tzinfo=UTC)

    async def group_paused_at(self) -> datetime | None:
        """Return the stored timestamp while the fake group is paused."""
        return self.pause_at if self.paused else None


async def test_pausing_an_unstarted_batch_trial_releases_its_idle_reservation(
    tmp_path: Path,
) -> None:
    """A paused trial waits without capacity and resumes with its original job ID."""
    h = _quota_bound(tmp_path)
    assert isinstance(h.reservations, FakeReservations)
    h.batch.async_cancel = True
    observer = PauseObserver()
    handle = await h.launch(h.spec(), observer=observer)
    first = _typed(handle).agent
    assert first.job_name is not None and first.reservation is not None
    h.batch.set_state(first.job_name, SCHEDULED, at=h.now)

    observer.paused = True
    handle = await h.runner.status(handle, observer=observer)
    assert h.batch.cancelled == [first.job_name]
    assert first.reservation in h.reservations.held
    assert _typed(handle).observed_group_pause_at == await observer.group_paused_at()

    h.batch.set_state(first.job_name, CANCELLED)
    _restart_preparation_runner(h, tmp_path / "replacement-host")
    handle = await h.runner.status(handle, observer=observer)
    assert handle.status is RunStatus.RUNNING
    assert handle.parked_for_pause
    assert not handle.placement_held
    assert handle.next_look_at is None
    assert h.reservations.held == {}
    h.now += timedelta(days=2)
    handle = await h.runner.status(handle, observer=observer)
    assert len(h.batch.requests) == 1

    observer.paused = False
    resumed = await h.runner.status(handle, observer=observer)
    assert resumed.job_id == handle.job_id
    assert not resumed.parked_for_pause
    assert len(h.batch.requests) == 2
    second = _typed(resumed).agent
    assert second.attempt == first.attempt + 1
    assert second.reservation is not None and second.reservation != first.reservation


async def test_resume_coalesced_with_pause_keeps_the_continuous_park_clock(
    tmp_path: Path,
) -> None:
    """Placement clocks stay suspended while a workflow sees a continuous park."""
    h = _quota_bound(tmp_path)
    assert isinstance(h.reservations, FakeReservations)
    observer = PauseObserver()
    handle = await h.launch(h.spec(), observer=observer)
    observer.pause_at = h.now
    observer.paused = True
    handle = await h.runner.status(handle, observer=observer)
    handle = await h.runner.status(handle, observer=observer)
    parked = _typed(handle)
    assert parked.user_paused_at is not None and parked.placement_started_at is not None

    observer.paused = False
    h.now += timedelta(minutes=10)
    observer.pause_at = h.now
    observer.paused = True
    handle = await h.runner.status(handle, observer=observer)
    assert handle.parked_for_pause and handle.next_look_at is None
    assert _typed(handle).user_paused_at == parked.user_paused_at
    assert len(h.batch.requests) == 1 and h.reservations.held == {}

    h.now += timedelta(minutes=5)
    observer.paused = False
    handle = await h.runner.status(handle, observer=observer)
    assert not handle.parked_for_pause and len(h.batch.requests) == 2
    assert _typed(handle).placement_started_at == (
        parked.placement_started_at + (h.now - parked.user_paused_at)
    )


async def test_a_pause_during_reservation_insert_stops_the_batch_create(
    tmp_path: Path,
) -> None:
    """Release a hold created just as the owner pauses."""
    h = _quota_bound(tmp_path)
    assert isinstance(h.reservations, FakeReservations)
    observer = PauseObserver()

    def pause_during_insert() -> None:
        """Pause the group from inside the reservation insert."""
        observer.paused = True

    h.reservations.tick = pause_during_insert
    handle = await h.launch(h.spec(), observer=observer)
    assert h.reservations.attempts and len(h.reservations.released) == 1
    assert h.batch.requests == []
    assert h.reservations.held == {}
    assert handle.next_look_at is None and not handle.placement_held
    assert _typed(handle).user_paused_at is not None


@pytest.mark.parametrize("running_before_pause", [True, False])
async def test_a_trial_that_reaches_running_finishes_and_grades_during_pause(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, running_before_pause: bool
) -> None:
    """A RUNNING observation before cancellation leaves the original trial alone."""
    h = _quota_bound(tmp_path)
    assert isinstance(h.reservations, FakeReservations)
    observer = PauseObserver()
    spec = h.spec()
    handle = await h.launch(spec, observer=observer)
    first = _typed(handle).agent
    assert first.job_name is not None and first.reservation is not None
    h.batch.set_state(first.job_name, SCHEDULED, at=h.now)
    get_job = h.batch.get_job

    async def start_after_first_read(name):
        """Batch starts while the first SCHEDULED view is on its way back."""
        view = await get_job(name)
        if name == first.job_name:
            h.batch.set_state(name, RUNNING, at=h.now)
            h.reservations.consumed[first.reservation] = 0
        return view

    if running_before_pause:
        h.batch.set_state(first.job_name, RUNNING, at=h.now)
    else:
        monkeypatch.setattr(h.batch, "get_job", start_after_first_read)
    observer.paused = True
    handle = await h.runner.status(handle, observer=observer)
    monkeypatch.setattr(h.batch, "get_job", get_job)
    assert h.batch.cancelled == []
    assert first.reservation in h.reservations.held
    assert _typed(handle).pause_cancel_requested_at is None
    assert _typed(handle).agent.running_at is not None

    await h.ship_done(spec.job_id, BatchPhase.AGENT)
    h.batch.set_state(first.job_name, SUCCEEDED, at=h.now)
    handle = await h.runner.status(handle, observer=observer)
    typed = _typed(handle)
    assert typed.phase is BatchPhase.GRADER
    assert typed.agent.output_digest
    assert typed.grader is not None and typed.grader.job_name is not None
    await h.ship_done(spec.job_id, BatchPhase.GRADER)
    h.batch.set_state(typed.grader.job_name, SUCCEEDED, at=h.now)
    handle = await h.runner.status(handle, observer=observer)
    assert handle.status is RunStatus.SUCCEEDED
    assert h.batch.cancelled == []


@pytest.mark.parametrize("owner_cancel", [True, False])
async def test_resume_or_owner_cancel_during_batch_acknowledgment(
    tmp_path: Path, owner_cancel: bool
) -> None:
    """Resume waits for a pending cancel, while explicit cancellation ends the job."""
    h = _quota_bound(tmp_path)
    assert isinstance(h.reservations, FakeReservations)
    h.batch.async_cancel = True
    observer = PauseObserver()
    handle = await h.launch(h.spec(), observer=observer)
    first = _typed(handle).agent
    assert first.job_name is not None and first.reservation is not None
    observer.paused = True
    handle = await h.runner.status(handle, observer=observer)
    observer.paused = False
    handle = await h.runner.status(handle, observer=observer)
    assert h.batch.cancelled == [first.job_name]
    assert len(h.batch.requests) == 1
    assert first.reservation in h.reservations.held

    h.batch.set_state(first.job_name, CANCELLED)
    observer.cancel = owner_cancel
    handle = await h.runner.status(handle, observer=observer)
    assert first.reservation not in h.reservations.held
    if owner_cancel:
        assert handle.status is RunStatus.CANCELLED
        assert len(h.batch.requests) == 1
    else:
        assert handle.status is RunStatus.RUNNING
        assert _typed(handle).agent.attempt == first.attempt + 1
        assert len(h.batch.requests) == 2


async def test_pause_retains_an_unconfirmed_delete_until_resume_can_reacquire(
    tmp_path: Path,
) -> None:
    """A failed reservation deletion cannot unblock placement after Resume."""
    h = _quota_bound(tmp_path)
    assert isinstance(h.reservations, FakeReservations)
    h.batch.async_cancel = True
    observer = PauseObserver()
    handle = await h.launch(h.spec(), observer=observer)
    first = _typed(handle).agent
    assert first.job_name is not None and first.reservation is not None
    observer.paused = True
    handle = await h.runner.status(handle, observer=observer)
    h.batch.set_state(first.job_name, CANCELLED)
    h.reservations.release_errors = [TimeoutError("compute delete still pending")]
    observer.paused = False
    with pytest.raises(TimeoutError, match="deletion unconfirmed"):
        await h.runner.status(handle, observer=observer)
    assert len(h.batch.requests) == 1
    assert first.reservation in h.reservations.held

    _restart_preparation_runner(h, tmp_path / "replacement-host")
    await h.runner.status(handle, observer=observer)
    assert first.reservation not in h.reservations.held
    assert len(h.batch.requests) == 2


async def test_pause_retries_after_an_idle_reservation_can_be_inspected(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Keep the reservation and send no cancel until Compute can confirm it is idle."""
    h = _quota_bound(tmp_path)
    assert isinstance(h.reservations, FakeReservations)
    h.batch.async_cancel = True
    observer = PauseObserver()
    handle = await h.launch(h.spec(), observer=observer)
    first = _typed(handle).agent
    assert first.job_name is not None and first.reservation is not None
    h.batch.set_state(first.job_name, SCHEDULED, at=h.now)
    saved = h.handles.rows[handle.job_id]

    observer.paused = True
    clients = await h.runner.client_channels()
    with monkeypatch.context() as without_compute:
        without_compute.setattr(
            h.runner, "_clients", replace(clients, reservations=None)
        )
        with pytest.raises(
            ConnectionError, match="cannot confirm.*reservation is unused"
        ):
            await h.runner.status(handle, observer=observer)
    assert h.batch.cancelled == [] and h.reservations.released == []
    assert h.handles.rows[handle.job_id] == saved
    assert first.reservation in h.reservations.held

    handle = await h.runner.status(handle, observer=observer)
    assert h.batch.cancelled == [first.job_name] and not handle.parked_for_pause
    assert first.reservation in h.reservations.held
    h.batch.set_state(first.job_name, CANCELLED)
    parked = await h.runner.status(handle, observer=observer)
    assert parked.parked_for_pause and first.reservation not in h.reservations.held


@pytest.mark.parametrize("regional", [False, True], ids=["global", "regional"])
async def test_resume_keeps_waiting_on_quota_without_a_new_reservation(
    tmp_path: Path,
    regional: bool,
) -> None:
    """Resume waits for quota and then reacquires capacity for the same job."""
    h = _quota_bound(tmp_path)
    assert isinstance(h.reservations, FakeReservations)
    observer = PauseObserver()
    handle = await h.launch(h.spec(), observer=observer)
    observer.paused = True
    handle = await h.runner.status(handle, observer=observer)
    handle = await h.runner.status(handle, observer=observer)
    assert _typed(handle).user_paused_at is not None

    observer.paused = False
    assert h.capacity is not None
    if regional:
        h.capacity.quota[("us-east1", "CPUS")] = (32.0, 32.0)
    else:
        h.capacity.project[GLOBAL_CPUS_METRIC] = (32.0, 32.0)
    for _ in range(2):
        handle = await h.runner.status(handle, observer=observer)
        typed = _typed(handle)
        assert handle.status is RunStatus.RUNNING and handle.failure_reason is None
        assert typed.user_paused_at is None
        assert typed.agent.quota_held_at is not None
        assert typed.agent.job_name is None and h.reservations.held == {}
        assert handle.placement_held and handle.next_look_at is not None
        h.now += timedelta(seconds=h.settings.placement_total_seconds + 1)

    if regional:
        h.capacity.quota.clear()
    else:
        h.capacity.project.clear()
    resumed = await h.runner.status(handle, observer=observer)
    assert resumed.job_id == handle.job_id and resumed.status is RunStatus.RUNNING
    assert _typed(resumed).agent.quota_held_at is None
    assert _typed(resumed).agent.reservation in h.reservations.held
    assert len(h.batch.requests) == 2


async def test_resume_without_a_released_reservation_keeps_regional_refusal(
    tmp_path: Path,
) -> None:
    """A paused first launch without a hold still refuses regional exhaustion."""
    h = _quota_bound(tmp_path)
    assert h.capacity is not None
    observer = PauseObserver()
    observer.paused = True
    handle = await h.launch(h.spec(), observer=observer)
    assert handle.parked_for_pause
    observer.paused = False
    h.capacity.quota[("us-east1", "CPUS")] = (32.0, 32.0)
    handle = await h.runner.status(handle, observer=observer)
    assert handle.status is RunStatus.FAILED
    assert handle.failure_reason == "placement_no_capacity"
    assert h.batch.requests == []


async def test_pause_leaves_a_scheduled_vm_that_consumed_its_reservation(
    tmp_path: Path,
) -> None:
    """Compute can confirm VM use before Batch reports RUNNING."""
    h = _quota_bound(tmp_path)
    assert isinstance(h.reservations, FakeReservations)
    observer = PauseObserver()
    handle = await h.launch(h.spec(), observer=observer)
    first = _typed(handle).agent
    assert first.job_name is not None and first.reservation is not None
    h.batch.set_state(first.job_name, SCHEDULED, at=h.now)
    h.reservations.consumed[first.reservation] = 1

    observer.paused = True
    handle = await h.runner.status(handle, observer=observer)
    assert h.batch.cancelled == []
    assert h.reservations.released == []
    assert _typed(handle).agent.reservation_state == "consumed"


async def test_a_pause_cancel_already_sent_can_settle_after_running(
    tmp_path: Path,
) -> None:
    """Never send a second pause cancel once a running job has been observed."""
    h = _quota_bound(tmp_path)
    assert isinstance(h.reservations, FakeReservations)
    h.batch.async_cancel = True
    observer = PauseObserver()
    handle = await h.launch(h.spec(), observer=observer)
    first = _typed(handle).agent
    assert first.job_name is not None and first.reservation is not None

    observer.paused = True
    handle = await h.runner.status(handle, observer=observer)
    assert h.batch.cancelled == [first.job_name]
    h.batch.set_state(first.job_name, RUNNING, at=h.now)
    handle = await h.runner.status(handle, observer=observer)
    assert _typed(handle).agent.running_at is not None
    assert h.batch.cancelled == [first.job_name]
    assert first.reservation in h.reservations.held

    h.now += timedelta(seconds=h.settings.placement_total_seconds + 60)
    h.batch.set_state(first.job_name, CANCELLED)
    handle = await h.runner.status(handle, observer=observer)
    assert h.batch.cancelled == [first.job_name]
    assert handle.status is RunStatus.RUNNING
    assert _typed(handle).user_paused_at is not None
    assert first.reservation not in h.reservations.held
    assert len(h.batch.requests) == 1

    assert handle.failure_reason is None and handle.failure_retryable is None
    observer.paused = False
    resumed = await h.runner.status(handle, observer=observer)
    assert resumed.status is RunStatus.RUNNING
    assert resumed.job_id == handle.job_id
    assert resumed.failure_reason is None and resumed.failure_retryable is None
    assert _typed(resumed).agent.attempt == first.attempt + 1
    assert len(h.batch.requests) == 2
