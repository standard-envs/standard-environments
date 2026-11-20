"""Regression tests for releasing unused Batch reservations during quota waits."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import pytest
from test_gcp_batch_runner import (
    ALL_TWO_REGION_ZONES,
    RecordingObserver,
    _quota_bound,
    _restart_preparation_runner,
    _two_regions,
    _typed,
)

from ge_core.gcp_batch.client import (
    CANCELLATION_IN_PROGRESS,
    CANCELLED,
    FAILED,
    RUNNING,
    SCHEDULED,
    SUCCEEDED,
    BatchJobRequest,
    BatchJobView,
)
from ge_core.gcp_batch.manifest import BatchPhase
from ge_core.gcp_batch.placement import GLOBAL_CPUS_METRIC
from ge_core.gcp_batch.testing import Harness
from ge_core.ports.runner import RunHandle, RunStatus, SettledPlacement


@pytest.mark.parametrize(
    ("description", "delete_times_out"),
    [("", False), ("CODE_QUOTA_CHECK_FAILED", False), ("", True)],
)
async def test_a_reserved_phase_releases_its_hold_while_global_quota_is_paced(
    tmp_path: Path, description: str, delete_times_out: bool
) -> None:
    """Release an unused hold and resume when a VM fits the next quota wave."""
    h = _quota_bound(tmp_path)
    h.batch.async_cancel = True
    observer = RecordingObserver()
    handle = await h.launch(h.spec(), observer)
    first = _typed(handle).agent
    assert first.job_name is not None and first.reservation is not None
    h.capacity.project[GLOBAL_CPUS_METRIC] = (32.0, 32.0)
    observer.current_answer = SettledPlacement(
        0,
        "e2-standard-4",
        {"metric": GLOBAL_CPUS_METRIC, "wave_size": 0, "group_size": 8},
    )
    h.batch.set_state(first.job_name, SCHEDULED, at=h.now, description=description)
    if not description:
        h.now += timedelta(seconds=h.settings.placement_timeout_seconds)
    handle = await h.runner.status(handle, observer=observer)
    quota_started = _typed(handle).agent.quota_held_at
    assert quota_started == h.now
    assert handle.next_look_at == quota_started + timedelta(
        seconds=h.settings.quota_hold_total_seconds
    )
    assert h.batch.cancelled == [first.job_name]
    assert first.reservation in h.reservations.held  # type: ignore[attr-defined]

    h.batch.set_state(first.job_name, CANCELLED)
    if delete_times_out:
        h.reservations.release_errors = [TimeoutError("delete pending")]  # type: ignore[attr-defined]
        handle = await h.runner.status(handle, observer=observer)
        pending = _typed(handle).agent
        assert pending.job_name == first.job_name
        assert pending.reservation == first.reservation
        assert pending.quota_held_at == quota_started
        assert len(h.batch.requests) == 1
        assert h.reservations.released == []  # type: ignore[attr-defined]
        _restart_preparation_runner(h, tmp_path / "replacement-host")
    handle = await h.runner.status(handle, observer=observer)
    parked = _typed(handle).agent
    assert parked.job_name is None and parked.reservation is None
    assert parked.quota_held_at == quota_started
    assert parked.capacity_acquired_at is None
    assert parked.runner_preparation_slot_acquired_at is None
    assert handle.placement_held
    assert h.reservations.released == [first.reservation]  # type: ignore[attr-defined]
    handle = await h.runner.status(handle, observer=observer)
    assert len(h.batch.requests) == 1

    h.capacity.project[GLOBAL_CPUS_METRIC] = (36.0, 32.0)
    observer.current_answer = SettledPlacement(
        0,
        "e2-standard-4",
        {"metric": GLOBAL_CPUS_METRIC, "wave_size": 1, "group_size": 8},
    )
    handle = await h.runner.status(handle, observer=observer)
    second = _typed(handle).agent
    assert second.job_name is not None and second.job_name != first.job_name
    assert second.attempt == first.attempt + 1
    assert second.reservation is not None and second.reservation != first.reservation
    assert second.quota_held_at is None
    h.capacity.project[GLOBAL_CPUS_METRIC] = (36.0, 36.0)
    await h.runner.status(handle, observer=observer)
    assert h.batch.cancelled == [first.job_name]


async def test_quota_recovery_during_the_recheck_keeps_the_original_reservation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Keep the queued Batch job when quota returns before requesting cancellation."""
    h = _quota_bound(tmp_path)
    h.batch.async_cancel = True
    observer = RecordingObserver()
    handle = await h.launch(h.spec(), observer=observer)
    first = _typed(handle).agent
    assert first.job_name is not None and first.reservation is not None
    exhausted = (32.0, 32.0)
    recovered = (64.0, 0.0)
    h.capacity.project[GLOBAL_CPUS_METRIC] = exhausted
    observer.current_answer = SettledPlacement(
        0,
        "e2-standard-4",
        {"metric": GLOBAL_CPUS_METRIC, "wave_size": 0, "group_size": 8},
    )
    read_project_quota = h.capacity.project_quotas
    snapshots: list[tuple[float, float]] = []

    async def recover_after_project_read() -> dict[str, tuple[float, float]]:
        """Return the observed quota and make the next read see recovered capacity."""
        snapshot = await read_project_quota()
        snapshots.append(snapshot[GLOBAL_CPUS_METRIC])
        h.capacity.project[GLOBAL_CPUS_METRIC] = recovered
        return snapshot

    monkeypatch.setattr(h.capacity, "project_quotas", recover_after_project_read)
    h.batch.set_state(first.job_name, SCHEDULED, at=h.now)
    h.now += timedelta(seconds=h.settings.placement_timeout_seconds + 1)
    handle = await h.runner.status(handle, observer=observer)

    assert h.batch.cancelled == []
    assert snapshots == [exhausted, recovered]
    assert handle.status is RunStatus.RUNNING and len(h.batch.requests) == 1
    phase = _typed(handle)
    assert phase.advance_pending is None
    assert phase.agent.job_name == first.job_name
    assert phase.agent.reservation == first.reservation
    assert h.reservations.released == []  # type: ignore[attr-defined]


@pytest.mark.parametrize(
    ("outcome", "owner_cancel"),
    [(CANCELLED, False), (SUCCEEDED, False), (FAILED, False), (CANCELLED, True)],
)
async def test_a_quota_cancel_that_reaches_running_keeps_its_reservation(
    tmp_path: Path, outcome: str, owner_cancel: bool
) -> None:
    """Let the original job run while retaining the intent until Batch settles."""
    h = _quota_bound(tmp_path)
    h.batch.async_cancel = True
    observer = RecordingObserver()
    spec = h.spec()
    handle = await h.launch(spec, observer)
    first = _typed(handle).agent
    assert first.job_name is not None and first.reservation is not None
    h.batch.set_state(
        first.job_name, SCHEDULED, at=h.now, description="CODE_QUOTA_CHECK_FAILED"
    )
    handle = await h.runner.status(handle, observer=observer)
    assert h.batch.cancelled == [first.job_name]
    quota_deadline = h.now + timedelta(seconds=h.settings.quota_hold_total_seconds)

    h.batch.set_state(first.job_name, RUNNING, at=h.now)
    handle = await h.runner.status(handle, observer=observer)
    _restart_preparation_runner(h, tmp_path / "replacement-host")
    h.now += timedelta(seconds=h.settings.placement_total_seconds + 60)
    handle = await h.runner.status(handle, observer=observer)
    typed = _typed(handle)
    assert handle.status is RunStatus.RUNNING
    assert typed.agent.job_name == first.job_name
    assert typed.agent.reservation == first.reservation
    assert typed.agent.reservation_state == "consumed"
    assert typed.agent.quota_held_at is None
    assert h.batch.cancelled == [first.job_name]
    assert h.reservations.released == []  # type: ignore[attr-defined]

    if outcome == CANCELLED:
        h.batch.set_state(first.job_name, CANCELLATION_IN_PROGRESS, at=h.now)
        handle = await h.runner.status(handle, observer=observer)
        assert handle.next_look_at is None
        assert h.batch.cancelled == [first.job_name]
        assert h.reservations.released == []  # type: ignore[attr-defined]
        h.capacity.quota[("us-east1", "CPUS")] = (32.0, 32.0)
    elif outcome == SUCCEEDED:
        await h.ship_done(spec.job_id, BatchPhase.AGENT)
    observer.cancel = owner_cancel
    h.batch.set_state(first.job_name, outcome, at=h.now)
    handle = await h.runner.status(handle, observer=observer)
    assert h.batch.cancelled == [first.job_name]
    assert h.reservations.released == [first.reservation]  # type: ignore[attr-defined]
    if outcome == CANCELLED and not owner_cancel:
        assert handle.placement_held and handle.next_look_at == quota_deadline
        assert _typed(handle).agent.reservation is None
        assert len(h.batch.requests) == 1
        h.capacity.quota[("us-east1", "CPUS")] = (32.0, 28.0)
        handle = await h.runner.status(handle, observer=observer)
    typed = _typed(handle)
    assert typed.advance_pending is None
    if owner_cancel:
        assert handle.status is RunStatus.CANCELLED
        assert len(h.batch.requests) == 1
    elif outcome == CANCELLED:
        assert handle.status is RunStatus.RUNNING
        assert typed.phase is BatchPhase.AGENT and typed.agent.attempt == 1
        assert typed.agent.reservation not in (None, first.reservation)
    elif outcome == SUCCEEDED:
        assert handle.status is RunStatus.RUNNING
        assert typed.phase is BatchPhase.GRADER and typed.agent.output_digest
        grader = typed.live().job_name
        assert grader is not None
        await h.ship_done(spec.job_id, BatchPhase.GRADER)
        h.batch.set_state(grader, SUCCEEDED, at=h.now)
        handle = await h.runner.status(handle, observer=observer)
        assert handle.status is RunStatus.SUCCEEDED
        assert _typed(handle).advance_pending is None
    else:
        assert handle.status is RunStatus.FAILED
        assert handle.failure_reason == "batch_job_failed"
        assert len(h.batch.requests) == 1


async def _consumed_before_running(
    tmp_path: Path,
) -> tuple[Harness, RunHandle, str, str]:
    """Report a reservation in use while the named Batch job is still SCHEDULED."""
    h = _quota_bound(tmp_path)
    h.batch.async_cancel = True
    handle = await h.launch(h.spec())
    first = _typed(handle).agent
    assert first.job_name is not None and first.reservation is not None
    h.batch.set_state(
        first.job_name, SCHEDULED, at=h.now, description="CODE_QUOTA_CHECK_FAILED"
    )
    h.reservations.consumed[first.reservation] = 1  # type: ignore[attr-defined]
    handle = await h.runner.status(handle)
    live = _typed(handle).agent
    assert live.reservation_state == "consumed"
    assert live.quota_held_at is None
    return h, handle, first.job_name, first.reservation


async def test_a_consumed_reservation_that_never_reaches_running_expires(
    tmp_path: Path,
) -> None:
    """Stop a VM that never starts and release its reservation after Batch stops."""
    h, handle, job_name, reservation = await _consumed_before_running(tmp_path)
    h.now += timedelta(seconds=h.settings.placement_total_seconds + 1)
    handle = await h.runner.status(handle)
    assert handle.status is RunStatus.RUNNING and _typed(handle).budget_expired
    assert h.batch.cancelled == [job_name]
    assert h.reservations.released == []  # type: ignore[attr-defined]

    h.batch.set_state(job_name, CANCELLED, at=h.now)
    handle = await h.runner.status(handle)
    assert handle.status is RunStatus.FAILED
    assert handle.failure_reason == "capacity_unavailable"
    assert handle.failure_retryable is True
    assert h.reservations.released == [reservation]  # type: ignore[attr-defined]
    assert len(h.batch.requests) == 1


async def test_a_scheduled_job_with_a_reservation_in_use_is_not_cancelled_for_quota(
    tmp_path: Path,
) -> None:
    """Keep the reservation when Compute sees a VM before Batch reports RUNNING."""
    h, handle, job_name, _ = await _consumed_before_running(tmp_path)
    deadline = h.now + timedelta(seconds=h.settings.placement_total_seconds)
    assert handle.next_look_at == deadline
    h.now += timedelta(seconds=h.settings.placement_timeout_seconds + 1)
    handle = await h.runner.status(handle)
    assert handle.next_look_at == deadline
    assert h.batch.cancelled == []
    assert h.reservations.released == []  # type: ignore[attr-defined]

    h.now = deadline
    handle = await h.runner.status(handle)
    assert _typed(handle).budget_expired
    assert handle.next_look_at is None
    assert h.batch.cancelled == [job_name]
    handle = await h.runner.status(handle)
    assert handle.next_look_at is None
    assert h.batch.cancelled == [job_name]


async def test_a_consumed_reservation_reaching_running_before_expiry_completes(
    tmp_path: Path,
) -> None:
    """Drop the placement deadline when Batch starts and let both phases finish."""
    h, handle, job_name, reservation = await _consumed_before_running(tmp_path)
    deadline = h.now + timedelta(seconds=h.settings.placement_total_seconds)
    assert handle.next_look_at == deadline
    h.now = deadline - timedelta(seconds=1)
    h.batch.set_state(job_name, RUNNING, at=h.now)
    handle = await h.runner.status(handle)
    assert handle.next_look_at is None
    assert _typed(handle).agent.reservation == reservation
    h.now = deadline + timedelta(seconds=1)
    handle = await h.runner.status(handle)
    assert handle.next_look_at is None
    assert not _typed(handle).budget_expired

    await h.ship_done(handle.job_id, BatchPhase.AGENT)
    h.batch.set_state(job_name, SUCCEEDED, at=h.now)
    handle = await h.runner.status(handle)
    grader = _typed(handle).grader
    assert grader is not None and grader.job_name is not None
    await h.ship_done(handle.job_id, BatchPhase.GRADER)
    h.batch.set_state(grader.job_name, SUCCEEDED, at=h.now)
    handle = await h.runner.status(handle)
    assert handle.status is RunStatus.SUCCEEDED
    assert h.batch.cancelled == []


async def test_a_reserved_phase_waits_when_regional_quota_still_blocks_placement(
    tmp_path: Path,
) -> None:
    """Keep a released phase parked until the region has enough quota."""
    h = _quota_bound(tmp_path)
    h.batch.async_cancel = True
    handle = await h.launch(h.spec())
    first = _typed(handle).agent
    assert first.job_name is not None and first.reservation is not None
    regional = ("us-east1", "CPUS")
    h.capacity.quota[regional] = (32.0, 32.0)
    h.batch.set_state(
        first.job_name, SCHEDULED, at=h.now, description="CODE_QUOTA_CHECK_FAILED"
    )
    handle = await h.runner.status(handle)
    h.batch.set_state(first.job_name, CANCELLED)
    handle = await h.runner.status(handle)
    assert handle.placement_held
    assert _typed(handle).agent.quota_held_at is not None
    assert _typed(handle).agent.reservation is None
    assert h.reservations.released == [first.reservation]  # type: ignore[attr-defined]
    h.now += timedelta(seconds=h.settings.placement_total_seconds + 60)
    handle = await h.runner.status(handle)
    assert handle.status is RunStatus.RUNNING
    assert h.reservations.held == {}  # type: ignore[attr-defined]
    assert len(h.batch.requests) == 1

    h.capacity.quota[regional] = (32.0, 28.0)
    handle = await h.runner.status(handle)
    assert _typed(handle).agent.reservation not in (None, first.reservation)
    assert h.batch.requests[1].labels["goog-batch-skip-quota-check"] == "true"


async def test_a_quota_retry_keeps_its_bypass_if_reserve_first_is_disabled(
    tmp_path: Path,
) -> None:
    """Keep the same-candidate bypass on an unzoned replacement after restart."""
    h = _quota_bound(tmp_path)
    h.batch.async_cancel = True
    handle = await h.launch(h.spec())
    first = _typed(handle).agent
    assert first.job_name is not None and first.reservation is not None
    regional = ("us-east1", "CPUS")
    h.capacity.quota[regional] = (32.0, 32.0)
    h.batch.set_state(
        first.job_name, SCHEDULED, at=h.now, description="CODE_QUOTA_CHECK_FAILED"
    )
    handle = await h.runner.status(handle)
    h.batch.set_state(first.job_name, CANCELLED, at=h.now)
    handle = await h.runner.status(handle)
    assert handle.placement_held
    assert _typed(handle).live().reservation is None

    h.settings.reserve_first = False
    _restart_preparation_runner(h, tmp_path / "replacement-host")
    h.capacity.quota[regional] = (32.0, 28.0)
    handle = await h.runner.status(handle)
    assert handle.status is RunStatus.RUNNING
    replacement = h.batch.requests[1]
    assert replacement.zone is None and replacement.reservation is None
    assert replacement.labels["goog-batch-skip-quota-check"] == "true"
    assert h.reservations.released == [first.reservation]  # type: ignore[attr-defined]


async def test_a_quota_release_waits_at_the_groups_retargeted_destination(
    tmp_path: Path,
) -> None:
    """Keep a retargeted quota wait parked until that region has headroom."""
    h = _two_regions(tmp_path, ALL_TWO_REGION_ZONES)
    h.batch.async_cancel = True
    observer = RecordingObserver()
    handle = await h.launch(h.spec(), observer=observer)
    first = _typed(handle).agent
    assert first.job_name is not None and first.reservation is not None

    observer.answer = SettledPlacement(1, "e2-standard-4")
    h.batch.set_state(
        first.job_name, SCHEDULED, at=h.now, description="CODE_QUOTA_CHECK_FAILED"
    )
    handle = await h.runner.status(handle, observer=observer)
    target = _typed(handle).advance_pending
    assert target is not None and target.candidate_index == 1
    regional = ("us-central1", "CPUS")
    h.capacity.quota[("us-east1", "CPUS")] = (32.0, 32.0)
    h.capacity.quota[regional] = (32.0, 32.0)
    h.batch.set_state(first.job_name, CANCELLED, at=h.now)
    _restart_preparation_runner(h, tmp_path / "replacement-host")
    handle = await h.runner.status(handle, observer=observer)
    assert handle.status is RunStatus.RUNNING and handle.placement_held
    parked = _typed(handle)
    assert parked.advance_pending == target
    assert parked.live().reservation is None and parked.live().quota_held_at == h.now
    assert h.reservations.released == [first.reservation]  # type: ignore[attr-defined]
    assert len(h.batch.requests) == 1

    h.capacity.quota[regional] = (32.0, 28.0)
    handle = await h.runner.status(handle, observer=observer)
    resumed = _typed(handle)
    assert resumed.live().region == "us-central1"
    assert resumed.live().candidate_index == 1 and resumed.live().attempt == 1
    assert resumed.live().reservation not in (None, first.reservation)
    assert "goog-batch-skip-quota-check" not in h.batch.requests[1].labels


@pytest.mark.parametrize("recovers", [False, True])
async def test_a_released_phase_waits_when_regions_hit_different_quotas(
    tmp_path: Path, recovers: bool
) -> None:
    """Keep the quota deadline when no single metric explains the blocked regions."""
    h = _two_regions(tmp_path, ALL_TWO_REGION_ZONES)
    h.batch.async_cancel = True
    handle = await h.launch(h.spec())
    first = _typed(handle).agent
    assert first.job_name is not None and first.reservation is not None
    h.capacity.quota[("us-east1", "CPUS")] = (32.0, 32.0)
    h.capacity.quota[("us-central1", "INSTANCES")] = (10.0, 10.0)
    h.batch.set_state(
        first.job_name, SCHEDULED, at=h.now, description="CODE_QUOTA_CHECK_FAILED"
    )
    handle = await h.runner.status(handle)
    deadline = h.now + timedelta(seconds=h.settings.quota_hold_total_seconds)
    assert _typed(handle).agent.quota_held_at == h.now
    h.batch.set_state(first.job_name, CANCELLED, at=h.now)
    handle = await h.runner.status(handle)
    assert handle.status is RunStatus.RUNNING and handle.placement_held
    assert handle.next_look_at == deadline
    assert _typed(handle).agent.reservation is None
    assert h.reservations.released == [first.reservation]  # type: ignore[attr-defined]
    h.now += timedelta(seconds=h.settings.placement_total_seconds + 60)
    handle = await h.runner.status(handle)
    assert handle.placement_held and len(h.batch.requests) == 1
    if recovers:
        h.capacity.quota[("us-central1", "INSTANCES")] = (10.0, 9.0)
        handle = await h.runner.status(handle)
        phase = _typed(handle).agent
        assert phase.region == "us-central1" and phase.attempt == 1
        assert phase.reservation not in (None, first.reservation)
    else:
        h.now = deadline
        handle = await h.runner.status(handle)
        assert handle.status is RunStatus.FAILED
        assert handle.failure_reason == "capacity_unavailable"
        assert len(h.batch.requests) == 1


@pytest.mark.parametrize("outcome", [SUCCEEDED, CANCELLED])
async def test_a_latched_quota_expiry_outlasts_a_late_running_observation(
    tmp_path: Path,
    outcome: str,
) -> None:
    """Settle a latched expiry as a capacity failure after Batch reports RUNNING."""
    h = _quota_bound(tmp_path)
    h.batch.async_cancel = True
    spec = h.spec()
    handle = await h.launch(spec)
    first = _typed(handle).agent
    assert first.job_name is not None and first.reservation is not None
    h.batch.set_state(
        first.job_name, SCHEDULED, at=h.now, description="CODE_QUOTA_CHECK_FAILED"
    )
    handle = await h.runner.status(handle)
    assert h.batch.cancelled == [first.job_name]

    h.now += timedelta(seconds=h.settings.quota_hold_total_seconds + 1)
    handle = await h.runner.status(handle)
    assert handle.status is RunStatus.RUNNING
    assert _typed(handle).budget_expired
    assert handle.next_look_at is None

    h.batch.set_state(first.job_name, RUNNING, at=h.now)
    handle = await h.runner.status(handle)
    running = _typed(handle)
    assert handle.status is RunStatus.RUNNING
    assert running.advance_pending is not None
    assert running.agent.reservation == first.reservation
    assert h.reservations.released == []  # type: ignore[attr-defined]

    if outcome == SUCCEEDED:
        await h.ship_done(spec.job_id, BatchPhase.AGENT)
    h.now += timedelta(seconds=1)
    h.batch.set_state(first.job_name, outcome, at=h.now)
    handle = await h.runner.status(handle)
    typed = _typed(handle)
    assert handle.status is RunStatus.FAILED
    assert handle.failure_reason == "capacity_unavailable"
    assert handle.failure_retryable is True
    assert running.budget_expired
    assert typed.advance_pending is None and not typed.cancel_requested
    assert h.batch.cancelled == [first.job_name, first.job_name]
    assert h.reservations.released == [first.reservation]  # type: ignore[attr-defined]
    assert len(h.batch.requests) == 1


@pytest.mark.parametrize("accepted", [False, True])
async def test_a_quota_recreate_recovers_the_fresh_hold_after_a_crash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, accepted: bool
) -> None:
    """Recover the fresh reservation whether Batch created the job before the crash."""
    h = _quota_bound(tmp_path)
    h.batch.async_cancel = True
    spec = h.spec()
    handle = await h.launch(spec)
    first = _typed(handle).agent
    assert first.job_name is not None and first.reservation is not None
    h.batch.set_state(
        first.job_name, SCHEDULED, at=h.now, description="CODE_QUOTA_CHECK_FAILED"
    )
    handle = await h.runner.status(handle)
    h.batch.set_state(first.job_name, CANCELLED)
    create = h.batch.create_job

    async def crash_during_create(request: BatchJobRequest) -> BatchJobView:
        """Stop the worker just before or after the provider accepts creation."""
        if accepted:
            await create(request)
        raise RuntimeError("worker exited during create")

    h.batch.simulate_placement = True
    with monkeypatch.context() as m:
        m.setattr(h.batch, "create_job", crash_during_create)
        with pytest.raises(RuntimeError, match="worker exited"):
            await h.runner.status(handle)

    fresh = set(h.reservations.held)  # type: ignore[attr-defined]
    assert len(fresh) == 1 and first.reservation not in fresh
    _restart_preparation_runner(h, tmp_path / "replacement-host")
    resumed = _typed(await h.runner.status(handle))
    assert len(h.batch.requests) == 2
    second = h.batch.requests[1]
    assert second.reservation in fresh
    assert resumed.agent.job_name == h.batch._name(second.job_id)
    assert h.batch.jobs[resumed.agent.job_name].state == RUNNING
    assert resumed.agent.reservation == second.reservation
    assert resumed.agent.skip_quota_check
    assert resumed.advance_pending is None
