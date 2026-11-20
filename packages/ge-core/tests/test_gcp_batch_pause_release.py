"""Pause and Resume for Batch trials holding reservations."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from test_gcp_batch_runner import (
    RecordingObserver,
    _quota_bound,
    _reserving,
    _restart_preparation_runner,
    _typed,
)

from ge_core.adapters import gcp_batch_runner as runner_module
from ge_core.gcp_batch.client import (
    CANCELLED,
    RUNNING,
    SCHEDULED,
    SUCCEEDED,
    ReservationHold,
)
from ge_core.gcp_batch.handle import AdvanceTarget, GcpBatchHandle, batch_job_id
from ge_core.gcp_batch.manifest import BatchPhase
from ge_core.gcp_batch.placement import GLOBAL_CPUS_METRIC, BindingMetric
from ge_core.gcp_batch.testing import FakeReservations
from ge_core.ports.runner import RunStatus
from ge_core.runner_images import runner_launch_preparation


class PauseObserver(RecordingObserver):
    """Model the group's stored pause flag."""

    paused = False
    pause_at = datetime(2026, 11, 20, tzinfo=UTC)

    async def group_paused_at(self) -> datetime | None:
        """Return the stored timestamp while the fake group is paused."""
        return self.pause_at if self.paused else None


@pytest.mark.parametrize("shape", ["empty", "last-stockout"])
@pytest.mark.parametrize("pause", [True, False], ids=["paused", "unpaused"])
async def test_pause_commit_during_terminal_capacity_pass_parks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shape: str, pause: bool
) -> None:
    """Pause can commit during the last capacity operation before refusal."""
    h = _reserving(tmp_path, set())
    reservations = h.reservations
    assert isinstance(reservations, FakeReservations)
    observer = PauseObserver()
    spec = h.spec()
    reserve = reservations.reserve

    async def no_positions(*args, **kwargs):
        """Return an empty regional placement pass after the group control commits."""
        observer.paused = pause
        return []

    async def stockout(*args, **kwargs):
        """Commit group control during the last of the four reservation probes."""
        result = await reserve(*args, **kwargs)
        assert result is None
        if len(reservations.attempts) == 4:
            observer.paused = pause
        return result

    async def binding(*args, **kwargs):
        """Keep the regional quota exhausted during the final capacity read."""
        return BindingMetric("CPUS", 0.0, 32.0, quota_blocked=True)

    if shape == "empty":
        monkeypatch.setattr(h.runner, "_positions", no_positions)
        monkeypatch.setattr(runner_module, "binding_metric", binding)
    else:
        monkeypatch.setattr(reservations, "reserve", stockout)

    current = await h.launch(spec, observer=observer)
    assert len(reservations.attempts) == (0 if shape == "empty" else 4)
    assert current.job_id == spec.job_id and h.batch.requests == []
    if pause:
        assert current.status is RunStatus.RUNNING and current.parked_for_pause
        assert current.failure_reason is None and current.next_look_at is None
    else:
        assert current.status is RunStatus.FAILED and not current.parked_for_pause
        assert current.failure_reason == "placement_no_capacity"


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


async def test_delayed_pause_wake_keeps_the_placement_budget_at_the_committed_pause(
    tmp_path: Path,
) -> None:
    """A delayed worker still credits the interval after the group commits Pause."""
    h = _quota_bound(tmp_path)
    observer = PauseObserver()
    handle = await h.launch(h.spec(), observer=observer)
    first = _typed(handle)
    assert first.agent.job_name and first.placement_started_at
    h.batch.set_state(first.agent.job_name, SCHEDULED, at=h.now)
    limit = h.settings.placement_total_seconds
    observer.pause_at = h.now + timedelta(seconds=limit - 60)
    observer.paused = True
    h.now += timedelta(seconds=limit + 60)
    handle = await h.runner.status(handle, observer=observer)
    handle = await h.runner.status(handle, observer=observer)
    assert handle.parked_for_pause

    observer.paused = False
    resumed = await h.runner.status(handle, observer=observer)
    assert resumed.status is RunStatus.RUNNING and resumed.failure_reason is None
    assert resumed.job_id == handle.job_id and len(h.batch.requests) == 2
    assert _typed(resumed).placement_started_at == (
        first.placement_started_at + (h.now - observer.pause_at)
    )


@pytest.mark.parametrize("has_positions", [True, False], ids=["positions", "empty"])
@pytest.mark.parametrize("pauses", [True, False], ids=["pause", "no-pause"])
async def test_pause_during_capacity_reads_precedes_placement_expiry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    has_positions: bool,
    pauses: bool,
) -> None:
    """A budget check after capacity reads honors a Pause committed before expiry."""
    h = _quota_bound(tmp_path)
    observer = PauseObserver()
    handle = await h.runner.submit(h.spec())
    positions = h.runner._positions
    limit = h.settings.placement_total_seconds

    async def finish_after_deadline(*args, **kwargs):
        """Return the capacity result after a possible group Pause."""
        found = await positions(*args, **kwargs)
        assert found
        observer.pause_at = h.now + timedelta(seconds=limit - 60)
        observer.paused = pauses
        h.now += timedelta(seconds=limit + 60)
        return found if has_positions else []

    with monkeypatch.context() as delayed:
        delayed.setattr(h.runner, "_positions", finish_after_deadline)
        handle = await h.runner.status(handle, observer=observer)
    assert h.batch.requests == []
    if not pauses:
        assert handle.status is RunStatus.FAILED
        assert handle.failure_reason == "capacity_unavailable"
        return

    assert handle.parked_for_pause and handle.failure_reason is None
    observer.paused = False
    resumed = await h.runner.status(handle, observer=observer)
    assert resumed.job_id == handle.job_id and resumed.status is RunStatus.RUNNING
    assert len(h.batch.requests) == 1


async def test_pause_suspends_an_existing_quota_hold_clock(tmp_path: Path) -> None:
    """A previously quota-held trial survives a Pause longer than the quota ceiling."""
    h = _quota_bound(tmp_path)
    assert h.capacity is not None
    h.capacity.project[GLOBAL_CPUS_METRIC] = (32.0, 32.0)
    observer = PauseObserver()
    handle = await h.launch(h.spec(), observer=observer)
    held_at = _typed(handle).agent.quota_held_at
    assert held_at is not None
    h.now += timedelta(seconds=30)
    observer.pause_at = h.now
    observer.paused = True
    handle = await h.runner.status(handle, observer=observer)
    assert handle.parked_for_pause

    parked_for = timedelta(seconds=h.settings.quota_hold_total_seconds + 60)
    h.now += parked_for
    observer.paused = False
    resumed = await h.runner.status(handle, observer=observer)
    assert resumed.job_id == handle.job_id and resumed.status is RunStatus.RUNNING
    assert _typed(resumed).agent.quota_held_at == held_at + parked_for
    assert resumed.placement_held and h.batch.requests == []


async def test_pause_during_image_preparation_credits_the_overlap_once(
    tmp_path: Path,
) -> None:
    """Image preparation and Pause share one continuous stop of the budget."""
    h = _quota_bound(tmp_path)
    observer = PauseObserver()
    handle = await h.runner.submit(h.spec())
    first = _typed(handle).placement_started_at
    assert first is not None
    h.now += timedelta(minutes=5)
    preparing_at = h.now

    async def finish_interrupted_preparation() -> None:
        """Commit Pause midway through waiting for the runner image."""
        observer.pause_at = h.now + timedelta(minutes=1)
        observer.paused = True
        h.now += timedelta(minutes=2)

    with runner_launch_preparation(finish_interrupted_preparation):
        handle = await h.runner.status(handle, observer=observer)
    assert handle.parked_for_pause and h.batch.requests == []
    observer.paused = False
    h.now += timedelta(minutes=3)
    resumed = await h.runner.status(handle, observer=observer)
    assert _typed(resumed).placement_started_at == first + (h.now - preparing_at)
    assert len(h.batch.requests) == 1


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


async def test_pause_after_create_intent_prevents_the_provider_request(
    tmp_path: Path,
) -> None:
    """Use the final Pause check after the replacement intent is already durable."""
    h = _quota_bound(tmp_path)
    assert isinstance(h.reservations, FakeReservations)
    observer = PauseObserver()

    async def ready() -> None:
        """Allow the runner image checkpoint to proceed."""

    async def pause_on_intent(payload: str, preparing: bool) -> None:
        """Commit Pause between the durable intent write and Batch create."""
        typed = GcpBatchHandle.model_validate_json(payload)
        if typed.advance_pending is not None:
            assert not preparing and h.reservations.held
            observer.paused = True

    with runner_launch_preparation(ready, checkpoint=pause_on_intent):
        handle = await h.launch(h.spec(), observer=observer)
    assert observer.paused and handle.parked_for_pause
    assert h.batch.requests == [] and h.reservations.held == {}
    assert len(h.reservations.released) == 1


async def test_pause_adopts_a_batch_create_whose_response_was_lost(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Recover the accepted create and keep its hold until cancellation settles."""
    h = _quota_bound(tmp_path)
    assert isinstance(h.reservations, FakeReservations)
    h.batch.async_cancel = True
    observer = PauseObserver()
    spec = h.spec()
    create = h.batch.create_job

    async def lose_response(request):
        """Accept the Batch create and lose the worker's response."""
        await create(request)
        raise RuntimeError("create response lost")

    with monkeypatch.context() as lost:
        lost.setattr(h.batch, "create_job", lose_response)
        with pytest.raises(RuntimeError, match="create response lost"):
            await h.launch(spec, observer=observer)
    handle = await h.runner.read_handle(spec.job_id)
    assert handle is not None and _typed(handle).advance_pending is not None
    [name] = h.batch.jobs
    [hold] = h.reservations.held

    observer.paused = True
    handle = await h.runner.status(handle, observer=observer)
    assert _typed(handle).agent.job_name == name
    assert h.batch.cancelled == [name] and len(h.batch.requests) == 1
    assert hold in h.reservations.held and not handle.parked_for_pause
    h.batch.set_state(name, CANCELLED)
    parked = await h.runner.status(handle, observer=observer)
    assert parked.parked_for_pause and h.reservations.held == {}


@pytest.mark.parametrize(
    "case",
    ["launch", "launch-stale-lookup", "move", "move-with-unrecorded-predecessor"],
)
@pytest.mark.parametrize(
    "reserve_first_on_restart", [True, False], ids=["reservation-client", "fallback"]
)
async def test_pause_releases_exact_precreate_orphan_holds_after_restart(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    case: str,
    reserve_first_on_restart: bool,
) -> None:
    """A replacement worker can park only after checking its predecessor's hold."""
    h = _quota_bound(tmp_path)
    reservations = h.reservations
    assert isinstance(reservations, FakeReservations)
    observer = PauseObserver()
    spec = h.spec()
    during_move = case.startswith("move")
    predecessor = None
    if during_move:
        handle = await h.launch(spec, observer=observer)
        typed = _typed(handle)
        first = typed.agent
        assert first.job_name and first.region and first.zone and first.machine_type
        predecessor = first.reservation
        assert predecessor is not None
        if case == "move-with-unrecorded-predecessor":
            typed.agent = first.model_copy(
                update={"reservation": None, "reservation_state": None}
            )
        typed.advance_pending = AdvanceTarget(
            candidate_index=0,
            region=first.region,
            zone=first.zone,
            machine_type=first.machine_type,
        )
        h.batch.set_state(first.job_name, CANCELLED)
        if case == "move-with-unrecorded-predecessor":
            typed.agent = runner_module._merge_view(
                typed.agent, await h.batch.get_job(first.job_name)
            )
        await h.runner._write_handle(typed)
    else:
        handle = await h.runner.submit(spec)
    accepted = list(h.batch.requests)
    reserve = reservations.reserve

    async def lose_insert(name: str, *, zone: str, machine_type: str):
        """Leave Compute's hold in place after losing the insert response."""
        assert await reserve(name, zone=zone, machine_type=machine_type)
        raise RuntimeError("reservation insert response lost")

    if case == "move-with-unrecorded-predecessor":
        # Seed the two holds left by an older worker before Pause takes over.
        assert predecessor is not None
        zone, machine_type = reservations.held[predecessor]
        attempt = _typed(handle).agent.attempt + 1
        next_hold = f"{batch_job_id(spec.job_id, BatchPhase.AGENT, attempt)}-res"
        assert await reserve(next_hold, zone=zone, machine_type=machine_type)
    else:
        with monkeypatch.context() as lost:
            lost.setattr(reservations, "reserve", lose_insert)
            with pytest.raises(RuntimeError, match="reservation insert response lost"):
                await h.runner.status(handle, observer=observer)
    prior_releases = list(reservations.released)
    [orphan] = [name for name in reservations.held if name != predecessor]
    pending_holds = list(reservations.held)
    if during_move:
        assert orphan.endswith("-agent-r1-res")
    reservations.held[f"{orphan}-other"] = reservations.held[orphan]
    h.settings = h.settings.model_copy(
        update={"reserve_first": reserve_first_on_restart}
    )
    _restart_preparation_runner(h, tmp_path / "replacement-worker")
    handle = await h.runner.read_handle(spec.job_id)
    assert handle is not None and _typed(handle).agent.reservation is None
    assert (_typed(handle).advance_pending is not None) == during_move
    assert h.batch.requests == accepted

    async def cleanup(name: str) -> bool:
        """Delete only the exact hold handed to the Pause cleanup client."""
        assert name in (orphan, predecessor)
        hold = await reservations.find(name)
        if hold is None:
            return False
        await reservations.release(name, zone=hold.zone)
        return True

    if case == "launch-stale-lookup":
        find = reservations.find
        old_hold = await find(orphan)
        assert old_hold is not None

        async def find_stale_hold(name: str) -> ReservationHold | None:
            """Let Compute's listing briefly show the just-released hold."""
            return old_hold if name == orphan else await find(name)

        monkeypatch.setattr(reservations, "find", find_stale_hold)

    observer.paused = True
    if not reserve_first_on_restart:
        clients = await h.runner.client_channels()
        monkeypatch.setattr(
            h.runner,
            "_clients",
            replace(clients, reservations=None, release_pause_reservation=cleanup),
        )
    saved = h.handles.rows[handle.job_id]
    reservations.release_errors = [TimeoutError("delete unconfirmed")]
    with pytest.raises(TimeoutError, match="delete unconfirmed"):
        await h.runner.status(handle, observer=observer)
    assert h.handles.rows[handle.job_id] == saved
    assert orphan in reservations.held and h.batch.requests == accepted

    parked = await h.runner.status(handle, observer=observer)
    assert parked.parked_for_pause and parked.job_id == handle.job_id
    assert sorted(reservations.released) == sorted([*prior_releases, *pending_holds])
    assert set(reservations.held) == {f"{orphan}-other"}
    assert h.batch.requests == accepted


async def test_resume_releases_unrecorded_predecessor_after_pause_delete_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reserve-first Resume clears the stopped predecessor's exact orphan hold."""
    h = _quota_bound(tmp_path)
    reservations = h.reservations
    assert isinstance(reservations, FakeReservations)
    observer = PauseObserver()
    spec = h.spec()
    handle = await h.launch(spec, observer=observer)
    typed = _typed(handle)
    old = typed.agent
    assert old.job_name and old.reservation and old.zone and old.machine_type
    assert old.region
    typed.agent = old.model_copy(
        update={"reservation": None, "reservation_state": None}
    )
    typed.advance_pending = AdvanceTarget(
        candidate_index=0,
        region=old.region,
        zone=old.zone,
        machine_type=old.machine_type,
    )
    await h.runner._write_handle(typed)
    h.batch.set_state(old.job_name, CANCELLED)

    next_hold = f"{batch_job_id(spec.job_id, BatchPhase.AGENT, old.attempt + 1)}-res"
    assert await reservations.reserve(
        next_hold, zone=old.zone, machine_type=old.machine_type
    )
    unrelated = f"{old.reservation}-other"
    reservations.held[unrelated] = reservations.held[old.reservation]
    observer.paused = True
    reservations.release_errors = [TimeoutError("pause delete unconfirmed")]
    with pytest.raises(TimeoutError, match="pause delete unconfirmed"):
        await h.runner.status(handle, observer=observer)
    saved = await h.runner.read_handle(spec.job_id)
    assert saved is not None and _typed(saved).user_paused_at is None
    assert set(reservations.held) == {old.reservation, next_hold, unrelated}
    assert len(h.batch.requests) == 1

    observer.paused = False
    _restart_preparation_runner(h, tmp_path / "resume-worker")
    reservations.release_errors = [TimeoutError("resume delete unconfirmed")]
    with pytest.raises(TimeoutError, match="resume delete unconfirmed"):
        await h.runner.status(saved, observer=observer)
    assert len(h.batch.requests) == 1
    assert set(reservations.held) == {old.reservation, next_hold, unrelated}

    create = h.batch.create_job

    async def create_after_cleanup(request):
        """Check release before the replacement reaches Batch."""
        assert old.reservation not in reservations.held
        return await create(request)

    monkeypatch.setattr(h.batch, "create_job", create_after_cleanup)
    resumed = await h.runner.status(saved, observer=observer)
    assert resumed.job_id == spec.job_id and not resumed.parked_for_pause
    assert resumed.status is RunStatus.RUNNING and len(h.batch.requests) == 2
    assert reservations.released == [old.reservation]
    assert h.batch.requests[-1].reservation == next_hold
    assert set(reservations.held) == {next_hold, unrelated}


async def test_pause_releases_the_next_attempt_hold_without_a_move_intent(
    tmp_path: Path,
) -> None:
    """An existing Batch job can leave a next-attempt hold without a move record."""
    h = _quota_bound(tmp_path)
    reservations = h.reservations
    assert isinstance(reservations, FakeReservations)
    h.batch.async_cancel = True
    observer = PauseObserver()
    spec = h.spec()
    handle = await h.launch(spec, observer=observer)
    typed = _typed(handle)
    first = typed.agent
    assert first.job_name and first.reservation and first.zone and first.machine_type
    await reservations.release(first.reservation, zone=first.zone)
    orphan = f"{batch_job_id(spec.job_id, BatchPhase.AGENT, first.attempt + 1)}-res"
    assert await reservations.reserve(
        orphan, zone=first.zone, machine_type=first.machine_type
    )
    typed.agent = first.model_copy(
        update={"reservation": None, "reservation_state": None}
    )
    assert typed.advance_pending is None
    await h.runner._write_handle(typed)

    observer.paused = True
    handle = await h.runner.status(handle, observer=observer)
    assert h.batch.cancelled == [first.job_name]
    assert orphan in reservations.held
    h.batch.set_state(first.job_name, CANCELLED)
    parked = await h.runner.status(handle, observer=observer)
    assert parked.parked_for_pause and parked.job_id == spec.job_id
    assert orphan in reservations.released and reservations.held == {}
    assert len(h.batch.requests) == 1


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


async def test_batch_success_wins_a_pending_pause_cancel(tmp_path: Path) -> None:
    """A completed agent still passes its output to the grader while paused."""
    h = _quota_bound(tmp_path)
    h.batch.async_cancel = True
    observer = PauseObserver()
    spec = h.spec()
    handle = await h.launch(spec, observer=observer)
    first = _typed(handle).agent
    assert first.job_name is not None
    observer.paused = True
    handle = await h.runner.status(handle, observer=observer)
    assert _typed(handle).pause_cancel_requested_at is not None
    assert h.batch.cancelled == [first.job_name]

    await h.ship_done(spec.job_id, BatchPhase.AGENT)
    h.batch.set_state(first.job_name, SUCCEEDED, at=h.now)
    handle = await h.runner.status(handle, observer=observer)
    typed = _typed(handle)
    assert typed.pause_cancel_requested_at is None and not handle.parked_for_pause
    assert typed.agent.output_digest and typed.phase is BatchPhase.GRADER
    assert typed.grader is not None and typed.grader.job_name is not None

    await h.ship_done(spec.job_id, BatchPhase.GRADER)
    h.batch.set_state(typed.grader.job_name, SUCCEEDED, at=h.now)
    completed = await h.runner.status(handle, observer=observer)
    assert completed.status is RunStatus.SUCCEEDED and completed.job_id == spec.job_id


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


async def test_missing_batch_job_after_pause_cancel_parks_the_same_trial(
    tmp_path: Path,
) -> None:
    """A provider 404 after the cancel intent settles Pause without a failure."""
    h = _quota_bound(tmp_path)
    assert isinstance(h.reservations, FakeReservations)
    h.batch.async_cancel = True
    observer = PauseObserver()
    handle = await h.launch(h.spec(), observer=observer)
    first = _typed(handle).agent
    assert first.job_name is not None
    observer.paused = True
    handle = await h.runner.status(handle, observer=observer)
    assert h.batch.cancelled == [first.job_name]
    assert _typed(handle).pause_cancel_requested_at is not None

    del h.batch.jobs[first.job_name]
    parked = await h.runner.status(handle, observer=observer)
    assert parked.parked_for_pause and parked.status is RunStatus.RUNNING
    assert parked.failure_reason is None and parked.failure_retryable is None
    assert parked.job_id == handle.job_id and h.reservations.held == {}
    assert len(h.batch.requests) == 1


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
