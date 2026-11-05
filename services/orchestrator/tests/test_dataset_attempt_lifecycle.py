"""Heartbeat, per-attempt work dir and sweep behaviour of the dataset activities."""

from __future__ import annotations

import asyncio
import errno
import fcntl
import logging
import os
import select
import subprocess
import sys
import threading
import time
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from datetime import timedelta
from pathlib import Path, PurePosixPath
from types import SimpleNamespace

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
from ge_api.services.harbor_dataset_import import ImportLimits, _offload
from ge_core.ports.identity import Role
from ge_orchestrator.dataset_activities import (
    DatasetActivities,
    _curate_atomically,
    _expected_manifest_digest,
)
from ge_orchestrator.dataset_attempts import (
    _ATTEMPT_CANCELLED,
    _attempt_dir,
    _heartbeating,
    _sweep_abandoned_attempts,
    _try_run_lock,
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
            dataset_catalog_root=catalog_root,
            dataset_envelope_root=final_root.parent,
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
    monkeypatch.setattr(activity, "wait_for_cancelled", asyncio.Event().wait)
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


def _work_dir(envelopes: Path, name: str, *, age: timedelta = timedelta(0)) -> Path:
    """A half-copied work dir called `name`, last modified `age` ago."""
    work_dir = envelopes / name
    (work_dir / "tasks").mkdir(parents=True)
    (work_dir / "tasks" / "half-copied").write_bytes(b"x")
    stamp = time.time() - age.total_seconds()
    os.utime(work_dir, (stamp, stamp))
    return work_dir


@contextmanager
def _held(work_dir: Path) -> Iterator[None]:
    """Hold `work_dir`'s lock the way its still-running attempt does."""
    descriptor = os.open(work_dir, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(descriptor)


async def test_curate_sweeps_only_work_dirs_no_running_attempt_holds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Liveness is the attempt's lock, not age: an old live dir stays, dead ones go."""
    activities, context, final_root = _heartbeat_context(tmp_path)
    envelopes = final_root.parent
    envelopes.mkdir(parents=True)
    days = timedelta(days=3)
    dead = _work_dir(envelopes, ".run-id.curating-0123456789ab")
    dead_old = _work_dir(envelopes, ".run-id.revalidating-0123456789ac", age=days)
    other_run = _work_dir(envelopes, ".other-run.curating-ba9876543210")
    live = _work_dir(envelopes, ".run-id.curating-cafecafecafe", age=days)
    legacy_dead = _work_dir(envelopes, ".legacy-run.curating", age=days)
    legacy_recent = _work_dir(envelopes, ".legacy-run.revalidating")
    elsewhere = _work_dir(tmp_path, "elsewhere", age=days)
    (envelopes / ".linked.curating-aaaaaaaaaaaa").symlink_to(elsewhere)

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

    with _held(live):
        await activities.curate(_workflow_input(run_id="run-id", definition_id="d"))

    assert final_root.joinpath("harbor-dataset-manifest.v1.json").is_file()
    assert not any(path.exists() for path in (dead, dead_old, other_run, legacy_dead))
    assert legacy_recent.exists()
    assert live.joinpath("tasks", "half-copied").is_file()
    assert elsewhere.joinpath("tasks", "half-copied").is_file()


_HOLD_AN_ATTEMPT = """
import sys, time
from pathlib import Path
from ge_orchestrator.dataset_attempts import _attempt_dir
with _attempt_dir(Path(sys.argv[1]), "curating") as root:
    (root / "half-copied").write_bytes(b"x")
    print(root, flush=True)
    time.sleep(120)
"""


def test_a_killed_workers_work_dir_is_swept_as_soon_as_its_process_is_gone(
    tmp_path: Path,
) -> None:
    """The kernel drops a SIGKILLed attempt's lock, so the next sweep takes its dir."""
    final_root = tmp_path / "envelopes" / "run-id"
    holder = subprocess.Popen(
        [sys.executable, "-c", _HOLD_AN_ATTEMPT, str(final_root)],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout is not None
        started, _, _ = select.select([holder.stdout], [], [], 60)
        assert started, "the holding attempt never reported its work dir"
        work_dir = Path(holder.stdout.readline().strip())
        assert work_dir.joinpath("half-copied").is_file()
        _sweep_abandoned_attempts(final_root.parent)
        assert work_dir.joinpath("half-copied").is_file()  # its attempt is alive
    finally:
        holder.kill()
        holder.wait(timeout=30)

    _sweep_abandoned_attempts(final_root.parent)

    assert not work_dir.exists()


def test_an_attempt_whose_new_dir_a_sweep_took_first_never_works_in_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A sweep between the mkdir and the lock removes the dir: the attempt must stop."""
    final_root = tmp_path / "envelopes" / "run-id"
    real_flock = fcntl.flock
    swept: list[bool] = []

    def sweep_first(descriptor: int, operation: int) -> None:
        """Let one overlapping sweep run before the attempt takes its lock."""
        if not swept:
            swept.append(True)
            _sweep_abandoned_attempts(final_root.parent)
        real_flock(descriptor, operation)

    monkeypatch.setattr("ge_orchestrator.dataset_attempts.fcntl.flock", sweep_first)

    with pytest.raises(FileNotFoundError), _attempt_dir(final_root, "curating"):
        pytest.fail("the attempt went on in a dir a sweep had removed")

    assert not list(final_root.parent.iterdir())


async def test_revalidation_reclaims_abandoned_work_dirs_legacy_names_included(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A retry that only revalidates still frees what killed attempts left behind."""
    _, context, final_root = _heartbeat_context(tmp_path)
    report = validate_dataset_admission(
        tmp_path / "catalog", context.pipeline, mode="full"
    )
    envelopes = final_root.parent
    envelopes.mkdir(parents=True)
    days = timedelta(days=3)
    abandoned = [
        _work_dir(envelopes, ".run-id.curating-0123456789ab"),
        _work_dir(envelopes, ".run-id.curating", age=days),
        _work_dir(envelopes, ".run-id.revalidating", age=days),
    ]
    live = _work_dir(envelopes, ".run-id.curating-cafecafecafe", age=days)
    monkeypatch.setattr(
        "ge_orchestrator.dataset_activities.curate_dataset",
        lambda source_root, out_root, **kwargs: _curated_fixture(Path(out_root)),
    )

    with _held(live):
        _expected_manifest_digest(context, report)

    assert not any(path.exists() for path in abandoned)
    assert live.joinpath("tasks", "half-copied").is_file()
    assert not list(envelopes.glob(".run-id.revalidating-*"))


async def test_an_install_landing_between_the_envelope_checks_is_not_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An overlapping attempt that installs mid-check leaves an envelope to match."""
    activities, context, final_root = _heartbeat_context(tmp_path)
    manifest = final_root / "harbor-dataset-manifest.v1.json"
    real_is_file = Path.is_file

    def install_while_looking(self: Path) -> bool:
        """The other attempt renames its envelope in just after this check reads."""
        if self == manifest and not final_root.exists():
            _curated_fixture(final_root)
            return False
        return real_is_file(self)

    async def load_context(request: DatasetWorkflowInput):
        """Return the fixed context."""
        return context

    async def record_update(run_id: str, **values: object) -> None:
        """Discard the run update."""
        del run_id, values

    monkeypatch.setattr(activities, "_context", load_context)
    monkeypatch.setattr(activities, "_update", record_update)
    monkeypatch.setattr(
        "ge_orchestrator.dataset_activities.curate_dataset",
        lambda source_root, out_root, **kwargs: _curated_fixture(Path(out_root)),
    )
    monkeypatch.setattr(Path, "is_file", install_while_looking)

    await activities.curate(_workflow_input(run_id="run-id", definition_id="d"))

    assert manifest.read_text() == "{}"
    assert not list(final_root.parent.glob(".run-id.curating-*"))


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


async def test_an_install_landing_between_the_check_and_the_rename_is_matched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The rename that loses to another attempt's install accepts its equal envelope."""
    _, context, final_root = _heartbeat_context(tmp_path)
    report = validate_dataset_admission(
        tmp_path / "catalog", context.pipeline, mode="full"
    )
    real_rename = os.rename
    at_rename = threading.Event()
    proceed = threading.Event()
    renames: list[Path] = []

    def rename_after_the_other_install(source, target) -> None:
        """Hold the first attempt between its existence check and its rename."""
        renames.append(Path(source))
        if len(renames) == 1:
            at_rename.set()
            assert proceed.wait(timeout=30)
        real_rename(source, target)

    monkeypatch.setattr(
        "ge_orchestrator.dataset_activities.curate_dataset",
        lambda source_root, out_root, **kwargs: _curated_fixture(Path(out_root)),
    )
    monkeypatch.setattr(
        "ge_orchestrator.dataset_attempts.os.rename", rename_after_the_other_install
    )
    late = asyncio.create_task(asyncio.to_thread(_curate_atomically, context, report))
    assert await asyncio.to_thread(at_rename.wait, 30)
    assert not final_root.exists()  # the late attempt passed its existence check

    first = await asyncio.to_thread(_curate_atomically, context, report)
    assert final_root.joinpath("harbor-dataset-manifest.v1.json").is_file()
    proceed.set()
    late_result = await late

    assert first.root == late_result.root == final_root
    assert len(renames) == 2
    assert not renames[0].exists()  # the late attempt dropped its copy
    assert final_root.joinpath("admission-report.v1.json").is_file()
    assert not list(final_root.parent.glob(".run-id.curating-*"))


async def test_cancelled_attempt_installs_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An attempt whose activity was cancelled drops its work instead of publishing."""
    _, context, final_root = _heartbeat_context(tmp_path)
    report = validate_dataset_admission(
        tmp_path / "catalog", context.pipeline, mode="full"
    )
    cancelled = threading.Event()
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


async def test_the_admission_scan_is_handed_the_attempts_cancel_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cancelled prepare's full-tree scan polls the same flag curation polls."""
    activities, context, _ = _heartbeat_context(tmp_path)
    handed: list[object] = []

    class _Scanned(Exception):
        """Stop the activity once the scan has been started."""

    def scan(catalog_root, definition, *, mode, limits, should_stop):
        """Record the stop callback the activity hands the scan."""
        del catalog_root, definition, mode, limits
        handed.append(should_stop)
        raise _Scanned

    monkeypatch.setattr(
        "ge_orchestrator.dataset_activities.validate_dataset_admission", scan
    )
    monkeypatch.setattr(
        "ge_orchestrator.dataset_activities._admission_contract", lambda d: d
    )
    monkeypatch.setattr(
        "ge_orchestrator.dataset_activities.ImportLimits.from_settings",
        lambda settings: None,
    )
    flag = threading.Event()
    token = _ATTEMPT_CANCELLED.set(flag)
    try:
        with pytest.raises(_Scanned):
            await activities._full_admission_report(context)  # type: ignore[arg-type]
    finally:
        _ATTEMPT_CANCELLED.reset(token)

    assert handed == [flag.is_set]


async def test_cancelling_the_activity_raises_the_flag_its_thread_work_checks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The wrapper tells thread work, which cannot be interrupted, to stop."""
    monkeypatch.setattr(activity, "in_activity", lambda: True)
    monkeypatch.setattr(activity, "wait_for_cancelled", asyncio.Event().wait)
    monkeypatch.setattr(activity, "heartbeat", lambda *details: None)
    flags: list[threading.Event | None] = []
    started = asyncio.Event()

    @_heartbeating
    async def work() -> None:
        """Wait to be cancelled, keeping the flag a worker thread would see."""
        flags.append(_ATTEMPT_CANCELLED.get())
        started.set()
        await asyncio.Event().wait()

    task = asyncio.create_task(work())
    await asyncio.wait_for(started.wait(), timeout=5)
    assert flags[0] is not None and not flags[0].is_set()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    # The wrapper sets the flag on the loop; the bound only guards a regression.
    assert await asyncio.to_thread(flags[0].wait, 5), "the flag was never raised"


async def test_a_cancel_request_raises_the_flag_while_work_waits_out_its_thread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The importer waits out its thread on a cancel, so the cancel reaches the
    wrapper only after that thread ends; the request itself must raise the flag."""
    requested = asyncio.Event()
    monkeypatch.setattr(activity, "in_activity", lambda: True)
    monkeypatch.setattr(activity, "heartbeat", lambda *details: None)
    monkeypatch.setattr(activity, "wait_for_cancelled", requested.wait)
    started = threading.Event()
    stopped: list[bool] = []

    def copy() -> None:
        """Copy until the attempt's flag says stop, as the snapshot reader does."""
        flag = _ATTEMPT_CANCELLED.get()
        assert flag is not None
        started.set()
        stopped.append(flag.wait(5))

    @_heartbeating
    async def work() -> None:
        """Offload the copy the way the importer does."""
        await _offload(copy)

    task = asyncio.create_task(work())
    assert await asyncio.to_thread(started.wait, 30)
    requested.set()  # Temporal records the request, then cancels the task
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert stopped == [True]


def test_a_sweep_survives_another_sweep_removing_a_dir_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A dir gone between the listing and the age check is skipped, not an error."""
    ghost = tmp_path / ".run-id.curating-0123456789ab"
    monkeypatch.setattr(Path, "iterdir", lambda self: iter([ghost]))

    _sweep_abandoned_attempts(tmp_path)


@pytest.mark.parametrize(
    "code",
    [errno.ELOOP, errno.ENOTDIR, errno.EACCES, errno.EIO],
    ids=["symlink-posix", "symlink-linux", "unreadable", "io-error"],
)
def test_an_entry_the_sweep_cannot_open_is_skipped_not_fatal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    code: int,
) -> None:
    """A symlink or unreadable dir is warned about and kept; the sweep goes on."""
    envelopes = tmp_path / "envelopes"
    dead = _work_dir(envelopes, ".run-id.curating-0123456789ab")
    elsewhere = _work_dir(tmp_path, "elsewhere")
    stuck = envelopes / ".stuck.curating-aaaaaaaaaaaa"
    if code in (errno.ELOOP, errno.ENOTDIR):
        stuck.symlink_to(elsewhere)
    else:
        stuck = _work_dir(envelopes, stuck.name)
    real_open = os.open

    def refuse_the_stuck_entry(path, flags, *args, **kwargs):
        """Refuse the stuck entry with `code`, as the kernel would."""
        if Path(path) == stuck:
            raise OSError(code, os.strerror(code), str(path))
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(Path, "iterdir", lambda self: iter([stuck, dead]))
    monkeypatch.setattr(
        "ge_orchestrator.dataset_attempts.os.open", refuse_the_stuck_entry
    )

    with caplog.at_level(logging.WARNING, logger="ge_orchestrator.dataset_attempts"):
        _sweep_abandoned_attempts(envelopes)

    assert not dead.exists()
    assert stuck.joinpath("tasks", "half-copied").is_file()
    assert stuck.name in caplog.text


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

    cancelled = threading.Event()
    monkeypatch.setattr("ge_orchestrator.dataset_activities.curate_dataset", curate)
    token = _ATTEMPT_CANCELLED.set(cancelled)
    try:
        with pytest.raises(RuntimeError, match="cancelled"):
            _curate_atomically(context, report)
    finally:
        _ATTEMPT_CANCELLED.reset(token)

    assert polled == [False, True]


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
    monkeypatch.setattr(activity, "wait_for_cancelled", asyncio.Event().wait)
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


def test_a_failing_sweep_still_removes_the_attempts_own_work_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Housekeeping that raises must not leave the attempt's own work dir behind."""
    _, context, final_root = _heartbeat_context(tmp_path)
    report = validate_dataset_admission(
        tmp_path / "catalog", context.pipeline, mode="full"
    )

    def refuse(*args, **kwargs):
        """Fail like a sweep that cannot list the envelope root."""
        raise PermissionError("envelopes")

    monkeypatch.setattr(
        "ge_orchestrator.dataset_activities._sweep_abandoned_attempts", refuse
    )

    with pytest.raises(PermissionError):
        _expected_manifest_digest(context, report)
    with pytest.raises(PermissionError):
        _curate_atomically(context, report)

    assert not list(final_root.parent.glob(".run-id.*"))


def _stale_attempt_setup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[DatasetActivities, Path, list[int], list[int], threading.Event, object]:
    """A curate activity whose curation thread runs until the returned event is set,
    with its heartbeats and context loads recorded."""
    activities, context, final_root = _heartbeat_context(tmp_path)
    beats: list[int] = []
    loads: list[int] = []
    release = threading.Event()
    started = threading.Event()

    async def load_context(request: DatasetWorkflowInput):
        """Count the load, which an attempt makes only once it holds the run lock."""
        loads.append(1)
        return context

    async def record_update(run_id: str, **values: object) -> None:
        """Discard the run update."""
        del run_id, values

    def blocked_curate(source_root, out_root, **kwargs):
        """Run until released, as a long copy does; a cancel cannot interrupt it."""
        del source_root, kwargs
        started.set()
        release.wait(30)
        return _curated_fixture(Path(out_root))

    monkeypatch.setattr(
        "ge_orchestrator.dataset_attempts._HEARTBEAT_INTERVAL",
        timedelta(milliseconds=20),
    )
    monkeypatch.setattr(
        "ge_orchestrator.dataset_attempts._ATTEMPT_LOCK_POLL",
        timedelta(milliseconds=10),
    )
    monkeypatch.setattr(activity, "in_activity", lambda: True)
    monkeypatch.setattr(activity, "wait_for_cancelled", asyncio.Event().wait)
    monkeypatch.setattr(activity, "heartbeat", lambda *details: beats.append(1))
    monkeypatch.setattr(activities, "_context", load_context)
    monkeypatch.setattr(activities, "_update", record_update)
    monkeypatch.setattr(
        "ge_orchestrator.dataset_activities.curate_dataset", blocked_curate
    )
    return activities, final_root, beats, loads, release, started


async def _cancel_once_its_thread_runs(
    activities: DatasetActivities, started: threading.Event
) -> None:
    """Start a curate attempt, then cancel it while its curation thread runs on."""
    stale = asyncio.create_task(
        activities.curate(_workflow_input(run_id="run-id", definition_id="d"))
    )
    assert await asyncio.to_thread(started.wait, 30)
    stale.cancel()
    with pytest.raises(asyncio.CancelledError):
        await stale


async def test_a_retry_waits_for_a_stale_attempts_thread_then_proceeds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cancelled attempt's thread keeps the run lock until it exits; the retry
    heartbeats while it waits, then runs."""
    activities, final_root, beats, loads, release, started = _stale_attempt_setup(
        tmp_path, monkeypatch
    )
    lock_path = final_root.parent / ".run-id.attempt.lock"
    await _cancel_once_its_thread_runs(activities, started)

    retry = asyncio.create_task(
        activities.curate(_workflow_input(run_id="run-id", definition_id="d"))
    )
    beats_before = len(beats)
    await asyncio.sleep(0.3)

    assert not retry.done()
    assert loads == [1]  # the retry has not started its work
    assert len(beats) - beats_before >= 5
    assert lock_path.exists()

    release.set()
    await asyncio.wait_for(retry, timeout=30)

    assert loads == [1, 1]
    assert final_root.joinpath("harbor-dataset-manifest.v1.json").is_file()
    assert not lock_path.exists()


async def test_a_retry_whose_stale_attempt_never_ends_fails_with_a_named_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The wait is bounded: past it the retry fails, final, naming the lock wait."""
    activities, final_root, _, loads, release, started = _stale_attempt_setup(
        tmp_path, monkeypatch
    )
    monkeypatch.setattr(
        "ge_orchestrator.dataset_attempts._ATTEMPT_LOCK_WAIT",
        timedelta(milliseconds=200),
    )
    lock_path = final_root.parent / ".run-id.attempt.lock"
    await _cancel_once_its_thread_runs(activities, started)

    try:
        with pytest.raises(ApplicationError) as caught:
            await activities.curate(_workflow_input(run_id="run-id", definition_id="d"))
    finally:
        release.set()

    assert caught.value.type == "dataset_attempt_lock_timeout"
    assert caught.value.non_retryable
    assert loads == [1]
    for _ in range(300):  # the stale thread ends once released, and unlocks
        if not lock_path.exists():
            break
        await asyncio.sleep(0.1)
    assert not lock_path.exists()


def test_a_sweep_removes_a_killed_workers_run_lock_but_not_a_held_one(
    tmp_path: Path,
) -> None:
    """A run lock outlives only a killed worker; one an attempt holds stays."""
    left = tmp_path / ".run-a.attempt.lock"
    held = tmp_path / ".run-b.attempt.lock"
    left.write_bytes(b"")
    held.write_bytes(b"")
    descriptor = os.open(held, os.O_RDWR)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        _sweep_abandoned_attempts(tmp_path)
    finally:
        os.close(descriptor)

    assert not left.exists()
    assert held.exists()


def test_an_attempt_that_locked_a_released_lock_file_defers_to_its_successor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Between opening the lock file and locking it, its holder released and
    unlinked it and another attempt locked a new one: the new one decides."""
    lock_path = tmp_path / ".run-id.attempt.lock"
    lock_path.write_bytes(b"")
    real_flock = fcntl.flock
    successor: list[int] = []

    def flock_after_a_handover(descriptor: int, operation: int) -> None:
        """Hand the run over to a successor just before the first lock lands."""
        if not successor:
            os.unlink(lock_path)
            successor.append(os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600))
            real_flock(successor[0], fcntl.LOCK_EX | fcntl.LOCK_NB)
        real_flock(descriptor, operation)

    monkeypatch.setattr(fcntl, "flock", flock_after_a_handover)
    try:
        assert _try_run_lock(lock_path, create=True) is None
    finally:
        os.close(successor[0])
    monkeypatch.undo()

    descriptor = _try_run_lock(lock_path, create=True)
    assert descriptor is not None
    os.close(descriptor)


async def test_the_publish_import_reads_through_the_attempts_cancel_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cancelled publish waits out its snapshot copy, which polls the same flag
    curation polls."""
    activities, context, _ = _heartbeat_context(tmp_path)
    context.run = SimpleNamespace(
        manifest_digest="sha256:" + "0" * 64, requested_by="admin"
    )
    handed: list[object] = []

    class _Built(Exception):
        """Stop the publish once the importer has been built."""

    def importer(**kwargs: object) -> None:
        """Record the stop callback the reader was given."""
        handed.append(kwargs["reader"]._should_stop)  # type: ignore[attr-defined]
        raise _Built

    async def nothing(*args: object, **kwargs: object) -> None:
        """Skip the admission report checks this test is not about."""
        del args, kwargs

    class Session:
        """A session whose one user is an admin."""

        async def get(self, model: object, identity: object) -> SimpleNamespace:
            """Return the admin."""
            del model, identity
            return SimpleNamespace(user_id="admin", role=Role.ADMIN, display_name="A")

    @asynccontextmanager
    async def session_scope(settings: object) -> AsyncIterator[Session]:
        """Hand out the admin session."""
        del settings
        yield Session()

    module = "ge_orchestrator.dataset_activities"
    monkeypatch.setattr(activities, "_load_admission_report", nothing)
    monkeypatch.setattr(activities, "_require_retained_report", nothing)
    monkeypatch.setattr(f"{module}.session_scope", session_scope)
    monkeypatch.setattr(f"{module}.get_settings", lambda: SimpleNamespace())
    monkeypatch.setattr(f"{module}.build_object_storage", lambda settings: None)
    monkeypatch.setattr(f"{module}.PostgresDatasetPublisher", lambda **kwargs: None)
    monkeypatch.setattr(f"{module}.HarborDatasetImporter", importer)
    monkeypatch.setattr(
        f"{module}.ImportLimits.from_settings", lambda settings: ImportLimits()
    )
    flag = threading.Event()
    token = _ATTEMPT_CANCELLED.set(flag)
    try:
        with pytest.raises(_Built):
            await activities._publish_once(context, "run-id", at_stage="publish")  # type: ignore[arg-type]
    finally:
        _ATTEMPT_CANCELLED.reset(token)

    assert handed == [flag.is_set]
