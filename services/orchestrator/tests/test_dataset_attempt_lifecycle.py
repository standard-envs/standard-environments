"""Heartbeat, per-attempt work dir and sweep behaviour of the dataset activities."""

from __future__ import annotations

import asyncio
import contextvars
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from datetime import timedelta
from pathlib import Path, PurePosixPath
from types import SimpleNamespace
from uuid import uuid4

import pytest
from temporalio import activity
from temporalio.exceptions import ApplicationError
from test_dataset_activities import (
    _curated_fixture,
    _workflow_input,
    _write_valid_catalog,
)

from ge_api.services.dataset_admission import validate_dataset_admission
from ge_api.services.harbor_dataset_curate import CurationRefused
from ge_orchestrator.dataset_activities import (
    DatasetActivities,
    _curate_atomically,
    _expected_manifest_digest,
)
from ge_orchestrator.dataset_attempts import (
    _ATTEMPT_CANCELLED,
    _attempt_root,
    _CancelFlag,
    _heartbeating,
    _marker,
    _sweep_stale_attempts,
)
from ge_orchestrator.dataset_attempts import (
    _HEARTBEAT_INTERVAL as _PRODUCTION_INTERVAL,
)
from ge_orchestrator.dataset_workflow import _HEARTBEAT_TIMEOUT, DatasetWorkflowInput


def _heartbeat_context(tmp_path: Path):
    """A curate context over a valid catalog, plus its envelope paths."""
    catalog_root = tmp_path / "catalog"
    definition, _ = _write_valid_catalog(catalog_root)
    final_root = tmp_path / "envelopes" / "run-id"
    context = SimpleNamespace(
        source_root=catalog_root / "enterpriseops",
        source_tasks_path=PurePosixPath("tasks"),
        envelope_root=final_root,
        definition=SimpleNamespace(**definition.model_dump(mode="json")),
        run=SimpleNamespace(source_published_at=None),
        pipeline=definition,
    )
    activities = DatasetActivities(
        settings=SimpleNamespace(  # type: ignore[arg-type]
            dataset_catalog_root=catalog_root
        )
    )
    return activities, context, final_root


async def test_activity_heartbeats_while_blocking_thread_work_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Heartbeats keep flowing during `to_thread` work and stop with the activity."""
    activities, context, _ = _heartbeat_context(tmp_path)
    beats: list[int] = []

    async def load_context(request: DatasetWorkflowInput):
        """Return the fixed context."""
        return context

    async def record_update(run_id: str, **values: object) -> None:
        """Discard the run update."""
        del run_id, values

    def slow_curate(source_root, out_root, **kwargs):
        """Block a worker thread, as a long copy does."""
        del source_root, kwargs
        time.sleep(0.3)
        return _curated_fixture(Path(out_root))

    monkeypatch.setattr(
        "ge_orchestrator.dataset_attempts._HEARTBEAT_INTERVAL",
        timedelta(milliseconds=20),
    )
    monkeypatch.setattr(activity, "in_activity", lambda: True)
    monkeypatch.setattr(activity, "heartbeat", lambda *details: beats.append(1))
    monkeypatch.setattr(activities, "_context", load_context)
    monkeypatch.setattr(activities, "_update", record_update)
    monkeypatch.setattr(
        "ge_orchestrator.dataset_activities.curate_dataset", slow_curate
    )

    await activities.curate(_workflow_input(run_id="run-id", definition_id="d"))

    assert len(beats) >= 5
    # The 20 ms above is test-only: the real interval must stay far inside the timeout.
    assert 5 * _PRODUCTION_INTERVAL <= _HEARTBEAT_TIMEOUT
    settled = len(beats)
    await asyncio.sleep(0.1)
    assert len(beats) == settled


async def test_curate_sweeps_only_work_dirs_too_old_to_be_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A SIGKILLed attempt's dir goes after a day; a recent one may be live."""
    activities, context, final_root = _heartbeat_context(tmp_path)
    final_root.parent.mkdir(parents=True)
    now = int(time.time())
    dead = final_root.with_name(f".run-id.curating-{now - 3 * 86400}-deadbeef")
    maybe_live = final_root.with_name(f".run-id.curating-{now - 60}-cafe0001")
    other_run = final_root.with_name(
        f".other-run.revalidating-{now - 3 * 86400}-ab12cd34"
    )
    other_run.mkdir()
    orphan_marker = final_root.with_name(f".gone.curating-{now - 900}-0a0a0a0a.alive")
    orphan_marker.touch()
    os.utime(orphan_marker, (now - 900, now - 900))
    legacy_dead = final_root.with_name(".legacy-run.curating")
    legacy_recent = final_root.with_name(".legacy-run.revalidating")
    for legacy in (legacy_dead, legacy_recent):
        legacy.mkdir()
    os.utime(legacy_dead, (now - 3 * 86400, now - 3 * 86400))
    for leftover in (dead, maybe_live):
        (leftover / "tasks").mkdir(parents=True)
        (leftover / "tasks" / "half-copied").write_bytes(b"x")

    async def load_context(request: DatasetWorkflowInput):
        """Return the fixed context."""
        return context

    async def record_update(run_id: str, **values: object) -> None:
        """Discard the run update."""
        del run_id, values

    def curate(source_root, out_root, **kwargs):
        """Build the fixture envelope at the attempt root."""
        del source_root, kwargs
        return _curated_fixture(Path(out_root))

    monkeypatch.setattr(activities, "_context", load_context)
    monkeypatch.setattr(activities, "_update", record_update)
    monkeypatch.setattr("ge_orchestrator.dataset_activities.curate_dataset", curate)

    await activities.curate(_workflow_input(run_id="run-id", definition_id="d"))

    assert final_root.joinpath("harbor-dataset-manifest.v1.json").is_file()
    assert not dead.exists()
    assert not other_run.exists()
    assert not orphan_marker.exists()
    assert not legacy_dead.exists()
    assert legacy_recent.exists()
    assert maybe_live.joinpath("tasks", "half-copied").is_file()


async def test_overlapping_curation_attempts_leave_one_correct_envelope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A late attempt neither deletes the finished one's dir nor clobbers its result."""
    _, context, final_root = _heartbeat_context(tmp_path)
    catalog_root = tmp_path / "catalog"
    report = validate_dataset_admission(catalog_root, context.pipeline, mode="full")
    first_started = threading.Event()
    release_first = threading.Event()
    seen: list[Path] = []

    def curate(source_root, out_root, **kwargs):
        """Hold the first attempt open while the second one runs to completion."""
        del source_root, kwargs
        seen.append(Path(out_root))
        envelope = _curated_fixture(Path(out_root))
        if len(seen) == 1:
            first_started.set()
            assert release_first.wait(timeout=30)
        return envelope

    monkeypatch.setattr("ge_orchestrator.dataset_activities.curate_dataset", curate)
    first = asyncio.create_task(asyncio.to_thread(_curate_atomically, context, report))
    await asyncio.to_thread(first_started.wait, 30)

    second = await asyncio.to_thread(_curate_atomically, context, report)

    assert seen[0].is_dir()  # the second attempt did not delete the first's dir
    assert final_root.joinpath("harbor-dataset-manifest.v1.json").is_file()
    release_first.set()
    late = await first
    assert late.root == second.root == final_root
    assert final_root.joinpath("admission-report.v1.json").is_file()
    assert not list(final_root.parent.glob(".run-id.curating-*"))
    assert len(seen) == 2


async def test_cancelled_attempt_installs_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An attempt whose activity was cancelled drops its work instead of publishing."""
    _, context, final_root = _heartbeat_context(tmp_path)
    report = validate_dataset_admission(
        tmp_path / "catalog", context.pipeline, mode="full"
    )
    cancelled = _CancelFlag()
    cancelled.set()
    monkeypatch.setattr(
        "ge_orchestrator.dataset_activities.curate_dataset",
        lambda source_root, out_root, **kwargs: _curated_fixture(Path(out_root)),
    )
    token = _ATTEMPT_CANCELLED.set(cancelled)
    try:
        with pytest.raises(RuntimeError, match="cancelled"):
            _curate_atomically(context, report)
    finally:
        _ATTEMPT_CANCELLED.reset(token)

    assert not final_root.exists()
    assert not list(final_root.parent.glob(".run-id.curating-*"))


async def test_cancelling_the_activity_raises_the_flag_its_thread_work_checks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The wrapper tells thread work, which cannot be interrupted, to stop."""
    monkeypatch.setattr(activity, "in_activity", lambda: True)
    monkeypatch.setattr(activity, "heartbeat", lambda *details: None)
    flags: list[threading.Event | None] = []

    @_heartbeating
    async def work() -> None:
        """Wait to be cancelled, keeping the flag a worker thread would see."""
        flags.append(_ATTEMPT_CANCELLED.get())
        await asyncio.Event().wait()

    task = asyncio.create_task(work())
    while not flags:
        await asyncio.sleep(0.01)
    assert flags[0] is not None and not flags[0].is_set()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    # The wrapper sets the flag on the loop; the bound only guards a regression.
    assert await asyncio.to_thread(flags[0].wait, 5), "the flag was never raised"


def _attempt_dir(
    final_root: Path, kind: str, started: int, *, beat_seconds_ago: int | None
) -> Path:
    """A work dir named for `started`, with a marker last touched as stated."""
    root = final_root.with_name(f".run-id.{kind}-{started}-{uuid4().hex[:6]}")
    (root / "tasks").mkdir(parents=True)
    if beat_seconds_ago is not None:
        marker = _marker(root)
        marker.touch()
        stamp = time.time() - beat_seconds_ago
        os.utime(marker, (stamp, stamp))
    return root


async def test_a_finished_envelope_reclaims_only_attempts_that_stopped_beating(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Liveness is the marker, not the start time: a long-running retry survives."""
    _, context, final_root = _heartbeat_context(tmp_path)
    report = validate_dataset_admission(
        tmp_path / "catalog", context.pipeline, mode="full"
    )
    final_root.parent.mkdir(parents=True)
    now = int(time.time())
    abandoned = [
        _attempt_dir(final_root, "curating", now - 7200, beat_seconds_ago=1800),
        _attempt_dir(final_root, "revalidating", now - 7200, beat_seconds_ago=1800),
    ]
    live_retry = _attempt_dir(final_root, "curating", now - 7200, beat_seconds_ago=20)
    monkeypatch.setattr(
        "ge_orchestrator.dataset_activities.curate_dataset",
        lambda source_root, out_root, **kwargs: _curated_fixture(Path(out_root)),
    )

    _curate_atomically(context, report)

    assert not abandoned[0].exists()
    assert not _marker(abandoned[0]).exists()
    assert live_retry.exists()
    abandoned[0].mkdir()
    _marker(abandoned[0]).touch()
    os.utime(_marker(abandoned[0]), (now - 1800, now - 1800))
    _expected_manifest_digest(context, report)
    assert not any(path.exists() for path in abandoned)
    assert live_retry.exists()


async def test_the_heartbeat_keeps_an_attempts_marker_fresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The marker a sweep reads is refreshed by the same loop that beats."""
    monkeypatch.setattr(activity, "in_activity", lambda: True)
    monkeypatch.setattr(activity, "heartbeat", lambda *details: None)
    monkeypatch.setattr(
        "ge_orchestrator.dataset_attempts._HEARTBEAT_INTERVAL",
        timedelta(milliseconds=20),
    )
    marked: list[Path] = []

    @_heartbeating
    async def work() -> None:
        """Register an attempt dir, then outlast several beats."""
        root = _attempt_root(tmp_path / "envelopes" / "run-id", "curating")
        marker = _marker(root)
        os.utime(marker, (1, 1))
        marked.append(marker)
        await asyncio.sleep(0.2)

    await work()

    assert marked[0].stat().st_mtime > time.time() - 60


def test_a_sweep_survives_another_sweep_removing_a_dir_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A dir gone between the listing and the age check is skipped, not an error."""
    ghost = tmp_path / ".run-id.curating"
    monkeypatch.setattr(Path, "glob", lambda self, pattern: iter([ghost]))
    monkeypatch.setattr(Path, "is_dir", lambda self: True)

    _sweep_stale_attempts(tmp_path, ".*.curating")


def test_a_late_attempt_with_a_different_manifest_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only an identical finished envelope lets a late attempt drop its copy."""
    _, context, final_root = _heartbeat_context(tmp_path)
    report = validate_dataset_admission(
        tmp_path / "catalog", context.pipeline, mode="full"
    )
    final_root.mkdir(parents=True)
    (final_root / "harbor-dataset-manifest.v1.json").write_text('{"other": 1}')
    monkeypatch.setattr(
        "ge_orchestrator.dataset_activities.curate_dataset",
        lambda source_root, out_root, **kwargs: _curated_fixture(Path(out_root)),
    )

    with pytest.raises(CurationRefused, match="incomplete_envelope_requires_operator"):
        _curate_atomically(context, report)

    assert final_root.joinpath("harbor-dataset-manifest.v1.json").read_text() == (
        '{"other": 1}'
    )
    assert not list(final_root.parent.glob(".run-id.curating-*"))


def test_a_cancelled_attempt_stops_curation_between_members(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The cancel flag reaches `curate_dataset`, whose loop polls it per member."""
    _, context, _ = _heartbeat_context(tmp_path)
    report = validate_dataset_admission(
        tmp_path / "catalog", context.pipeline, mode="full"
    )
    polled: list[bool] = []

    def curate(source_root, out_root, *, should_stop, **kwargs):
        """Report what the polled flag says before and after cancellation."""
        del source_root, kwargs
        polled.append(should_stop())
        cancelled.set()
        polled.append(should_stop())
        return _curated_fixture(Path(out_root))

    cancelled = _CancelFlag()
    monkeypatch.setattr("ge_orchestrator.dataset_activities.curate_dataset", curate)
    token = _ATTEMPT_CANCELLED.set(cancelled)
    try:
        with pytest.raises(RuntimeError, match="cancelled"):
            _curate_atomically(context, report)
    finally:
        _ATTEMPT_CANCELLED.reset(token)

    assert polled == [False, True]


async def test_a_failing_marker_refresh_does_not_stop_the_heartbeat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The marker is best effort; a utime error must not end the beating."""
    beats: list[int] = []
    monkeypatch.setattr(activity, "in_activity", lambda: True)
    monkeypatch.setattr(activity, "heartbeat", lambda *details: beats.append(1))
    monkeypatch.setattr(
        "ge_orchestrator.dataset_attempts._HEARTBEAT_INTERVAL",
        timedelta(milliseconds=20),
    )

    def refuse(path, times=None):
        """Fail like a read-only or foreign-owned marker."""
        raise PermissionError(path)

    monkeypatch.setattr("ge_orchestrator.dataset_attempts.os.utime", refuse)

    @_heartbeating
    async def work() -> str:
        """Register a marker, then outlast several beats."""
        _attempt_root(tmp_path / "envelopes" / "run-id", "curating")
        await asyncio.sleep(0.2)
        return "done"

    assert await work() == "done"
    assert len(beats) >= 4


def test_a_cancel_during_an_install_is_immediate_and_the_install_completes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The flag is set without the lock; an install past its check still finishes."""
    _, context, final_root = _heartbeat_context(tmp_path)
    report = validate_dataset_admission(
        tmp_path / "catalog", context.pipeline, mode="full"
    )
    installing = threading.Event()
    release = threading.Event()
    flag = _CancelFlag()

    def slow_install(attempt_root: Path, target: Path) -> None:
        """Hold the install open the way a slow rename would."""
        installing.set()
        assert release.wait(timeout=30)
        attempt_root.rename(target)

    monkeypatch.setattr(
        "ge_orchestrator.dataset_activities.curate_dataset",
        lambda source_root, out_root, **kwargs: _curated_fixture(Path(out_root)),
    )
    monkeypatch.setattr(
        "ge_orchestrator.dataset_activities._install_envelope", slow_install
    )
    token = _ATTEMPT_CANCELLED.set(flag)
    try:
        worker = threading.Thread(
            target=contextvars.copy_context().run,
            args=(_curate_atomically, context, report),
        )
        worker.start()
        assert installing.wait(timeout=30)
        flag.set()  # returns at once although the install holds the lock
        release.set()
        worker.join(timeout=30)
    finally:
        _ATTEMPT_CANCELLED.reset(token)

    assert final_root.joinpath("harbor-dataset-manifest.v1.json").is_file()


async def test_a_cancel_just_before_the_install_never_installs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The wrapper raises the flag on the loop, so the install check always sees it."""
    _, context, final_root = _heartbeat_context(tmp_path)
    report = validate_dataset_admission(
        tmp_path / "catalog", context.pipeline, mode="full"
    )
    at_barrier = threading.Event()
    proceed = threading.Event()
    monkeypatch.setattr(activity, "in_activity", lambda: True)
    monkeypatch.setattr(activity, "heartbeat", lambda *details: None)

    def curate(source_root, out_root, **kwargs):
        """Pause just before the thread would reach its install check."""
        del source_root, kwargs
        envelope = _curated_fixture(Path(out_root))
        at_barrier.set()
        assert proceed.wait(timeout=30)
        return envelope

    monkeypatch.setattr("ge_orchestrator.dataset_activities.curate_dataset", curate)
    finished = threading.Event()
    errors: list[BaseException] = []

    def curate_in_thread() -> None:
        """The curate activity's thread body, noting how it ended."""
        try:
            _curate_atomically(context, report)
        except BaseException as exc:
            errors.append(exc)
        finally:
            finished.set()

    @_heartbeating
    async def work() -> None:
        """Await the curation thread the way the curate activity does."""
        await asyncio.to_thread(curate_in_thread)

    task = asyncio.create_task(work())
    await asyncio.to_thread(at_barrier.wait, 30)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    proceed.set()  # the thread resumes only after the wrapper has returned
    assert await asyncio.to_thread(finished.wait, 30)

    assert [str(error) for error in errors] == ["curation attempt was cancelled"]
    assert not final_root.exists()
    assert not list(final_root.parent.glob(".run-id.curating-*"))


def test_cancelling_does_not_block_the_event_loop_during_an_install(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cancel arriving mid-install must not stall every other activity's beat."""
    monkeypatch.setattr(activity, "in_activity", lambda: True)
    monkeypatch.setattr(activity, "heartbeat", lambda *details: None)
    flags: list[_CancelFlag] = []
    outcome: list[bool] = []

    @_heartbeating
    async def work() -> None:
        """Expose the flag a worker thread would hold, then wait to be cancelled."""
        flag = _ATTEMPT_CANCELLED.get()
        assert flag is not None
        flags.append(flag)
        await asyncio.Event().wait()

    async def scenario() -> None:
        """Cancel while the install lock is held and report the loop stayed free."""
        task = asyncio.create_task(work())
        while not flags:
            await asyncio.sleep(0.01)
        flags[0].install_guard.acquire()  # an install in flight holds this
        try:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, timeout=2)
            outcome.append(flags[0].is_set())
        finally:
            flags[0].install_guard.release()
        outcome.append(True)

    # A blocked loop never returns, so the scenario runs where it can be abandoned.
    runner = threading.Thread(target=lambda: asyncio.run(scenario()), daemon=True)
    runner.start()
    runner.join(timeout=5)
    if runner.is_alive():
        with suppress(RuntimeError):
            flags[0].install_guard.release()  # unwedge the abandoned loop
        runner.join(timeout=5)
        pytest.fail("cancelling blocked the event loop while an install held the lock")

    assert outcome == [True, True]


async def test_an_attempt_that_cannot_refresh_its_marker_stops_with_a_named_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Never keep working in a dir a sweep may remove once the marker has gone stale."""
    clock = [1_000_000.0]
    monkeypatch.setattr("ge_orchestrator.dataset_attempts._now", lambda: clock[0])
    monkeypatch.setattr(activity, "in_activity", lambda: True)
    monkeypatch.setattr(activity, "heartbeat", lambda *details: None)
    monkeypatch.setattr(
        "ge_orchestrator.dataset_attempts._HEARTBEAT_INTERVAL",
        timedelta(milliseconds=20),
    )

    def refuse(path, times=None):
        """Fail like a marker on a read-only or foreign-owned file."""
        raise PermissionError(path)

    monkeypatch.setattr("ge_orchestrator.dataset_attempts.os.utime", refuse)
    flags: list[_CancelFlag] = []

    @_heartbeating
    async def work() -> None:
        """Register a marker, then run while the fake clock passes the half window."""
        _attempt_root(tmp_path / "envelopes" / "run-id", "curating")
        flag = _ATTEMPT_CANCELLED.get()
        assert flag is not None
        flags.append(flag)
        for _ in range(100):
            clock[0] += 120
            await asyncio.sleep(0.03)

    with pytest.raises(ApplicationError) as caught:
        await work()

    assert caught.value.type == "curating_marker_stale"
    assert await asyncio.to_thread(flags[0].wait, 5), "the flag was never raised"
    assert clock[0] < 1_000_000.0 + 100 * 120  # stopped well before the work ended


def test_a_failing_sweep_still_drops_the_attempts_marker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Housekeeping that raises must not leave the attempt's own marker behind."""
    _, context, final_root = _heartbeat_context(tmp_path)
    report = validate_dataset_admission(
        tmp_path / "catalog", context.pipeline, mode="full"
    )

    def refuse(*args, **kwargs):
        """Fail like a sweep that cannot stat a marker."""
        raise PermissionError("marker")

    monkeypatch.setattr(
        "ge_orchestrator.dataset_activities._sweep_finished_run", refuse
    )
    monkeypatch.setattr(
        "ge_orchestrator.dataset_activities._sweep_stale_attempts", refuse
    )

    with pytest.raises(PermissionError):
        _expected_manifest_digest(context, report)
    with pytest.raises(PermissionError):
        _curate_atomically(context, report)

    assert not list(final_root.parent.glob(".run-id.*"))


def _run_bounded(scenario, release: threading.Event) -> object:
    """Run an async scenario where a blocked loop can be abandoned, not hang CI."""
    outcome: list[object] = []
    runner = threading.Thread(
        target=lambda: outcome.append(asyncio.run(scenario())), daemon=True
    )
    runner.start()
    runner.join(timeout=5)
    if runner.is_alive():
        release.set()  # unwedge the abandoned loop
        runner.join(timeout=5)
        pytest.fail("a stalled marker refresh blocked the event loop")
    return outcome[0]


def test_a_stalled_marker_refresh_does_not_freeze_the_heartbeat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """utime hanging on the envelope filesystem must not stop other beats."""
    release = threading.Event()
    beats: list[int] = []
    monkeypatch.setattr(activity, "in_activity", lambda: True)
    monkeypatch.setattr(activity, "heartbeat", lambda *details: beats.append(1))
    monkeypatch.setattr(
        "ge_orchestrator.dataset_attempts._HEARTBEAT_INTERVAL",
        timedelta(milliseconds=20),
    )

    armed = threading.Event()

    def hang(path, times=None):
        """Block like a stalled network filesystem, once the marker exists."""
        if armed.is_set():
            release.wait(timeout=30)

    monkeypatch.setattr("ge_orchestrator.dataset_attempts.os.utime", hang)

    @_heartbeating
    async def work() -> None:
        """Register a marker, then outlast several beats."""
        _attempt_root(tmp_path / "envelopes" / "run-id", "curating")
        armed.set()
        await asyncio.sleep(0.3)

    async def scenario() -> int:
        """Run the work with the refresh hanging, then let the refresh go."""
        try:
            await work()
        finally:
            release.set()
        return len(beats)

    assert _run_bounded(scenario, release) >= 4  # type: ignore[operator]


def test_a_stalled_marker_refresh_counts_toward_the_stale_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A refresh that never returns is a failed refresh: the attempt stops, named."""
    release = threading.Event()
    clock = [1_000_000.0]
    monkeypatch.setattr("ge_orchestrator.dataset_attempts._now", lambda: clock[0])
    monkeypatch.setattr(activity, "in_activity", lambda: True)
    monkeypatch.setattr(activity, "heartbeat", lambda *details: None)
    monkeypatch.setattr(
        "ge_orchestrator.dataset_attempts._HEARTBEAT_INTERVAL",
        timedelta(milliseconds=20),
    )

    armed = threading.Event()

    def hang(path, times=None):
        """Block like a stalled network filesystem, once the marker exists."""
        if armed.is_set():
            release.wait(timeout=30)

    monkeypatch.setattr("ge_orchestrator.dataset_attempts.os.utime", hang)

    @_heartbeating
    async def work() -> None:
        """Register a marker, then run while the fake clock passes the half window."""
        _attempt_root(tmp_path / "envelopes" / "run-id", "curating")
        armed.set()
        for _ in range(100):
            clock[0] += 120
            await asyncio.sleep(0.03)

    async def scenario() -> str | None:
        """Report the error type the stalled attempt stopped with."""
        try:
            await work()
        except ApplicationError as exc:
            return exc.type
        finally:
            release.set()
        return None

    assert _run_bounded(scenario, release) == "curating_marker_stale"


def test_busy_curation_threads_cannot_starve_the_marker_refresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The refresh has its own pool, so a saturated default pool never delays it."""
    release = threading.Event()
    monkeypatch.setattr(activity, "in_activity", lambda: True)
    monkeypatch.setattr(activity, "heartbeat", lambda *details: None)
    monkeypatch.setattr(
        "ge_orchestrator.dataset_attempts._HEARTBEAT_INTERVAL",
        timedelta(milliseconds=20),
    )
    marker_times: list[float] = []

    @_heartbeating
    async def work() -> None:
        """Register an aged marker, then outlast several beats."""
        root = _attempt_root(tmp_path / "envelopes" / "run-id", "curating")
        os.utime(_marker(root), (1, 1))
        await asyncio.sleep(0.3)
        marker_times.append(_marker(root).stat().st_mtime)

    async def scenario() -> None:
        """Fill the default pool with blocked curation work, then run the activity."""
        loop = asyncio.get_running_loop()
        loop.set_default_executor(ThreadPoolExecutor(max_workers=1))
        busy = loop.run_in_executor(None, release.wait, 30)
        try:
            await work()
        finally:
            release.set()
            await busy

    _run_bounded(scenario, release)

    assert marker_times[0] > time.time() - 60


def test_stalled_marker_refreshes_strand_at_most_the_pool_size(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Many hung refreshes across attempts never create more than two threads."""
    release = threading.Event()
    armed = threading.Event()
    monkeypatch.setattr(activity, "in_activity", lambda: True)
    beats: list[int] = []
    monkeypatch.setattr(activity, "heartbeat", lambda *details: beats.append(1))
    monkeypatch.setattr(
        "ge_orchestrator.dataset_attempts._HEARTBEAT_INTERVAL",
        timedelta(milliseconds=20),
    )

    def hang(path, times=None):
        """Block like a stalled network filesystem, once the markers exist."""
        if armed.is_set():
            release.wait(timeout=30)

    monkeypatch.setattr("ge_orchestrator.dataset_attempts.os.utime", hang)

    @_heartbeating
    async def work() -> None:
        """Register five markers, then outlast many beats."""
        for index in range(5):
            _attempt_root(tmp_path / "envelopes" / f"run-{index}", "curating")
        armed.set()
        await asyncio.sleep(0.4)

    async def scenario() -> None:
        """Run the work with every refresh hanging, then release them."""
        try:
            await work()
        finally:
            release.set()

    _run_bounded(scenario, release)

    threads = [
        thread.name
        for thread in threading.enumerate()
        if thread.name.startswith("curating-marker")
    ]
    assert len(threads) == 2
    # One bounded wait covers all five markers, so beats stay about one interval apart.
    assert len(beats) >= 7
