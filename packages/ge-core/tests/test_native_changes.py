"""Native watches cover directory creation, replacement, content and shutdown."""

import asyncio
import math
import threading
import time
from functools import partial
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from ge_core.adapters.local_runner import _runner_state_event
from ge_core.filesystem_events import _AsyncTreeChanges, _NativeTreeChanges
from ge_core.live.vm import _live_source_event


def test_native_roots_tolerate_a_stale_exists_result(
    tmp_path: Path, monkeypatch
) -> None:
    """A removed parent falls back to its ancestor without ending publication."""
    missing = tmp_path / "removed"
    exists = Path.exists

    def stale_exists(path):
        """Represent removal between the old existence check and stat."""
        return path == missing or exists(path)

    monkeypatch.setattr(Path, "exists", stale_exists)
    changes = _NativeTreeChanges([missing / "output"])
    try:
        assert set(changes._identities) == {tmp_path}
    finally:
        changes.close()


def test_native_subscribe_retries_a_removed_root(tmp_path: Path, monkeypatch) -> None:
    """A native subscription racing a rename retries against the surviving ancestor."""
    from ge_core import filesystem_events as vm

    root = tmp_path / "parent"
    root.mkdir()
    changes = _NativeTreeChanges([root / "output"])
    notify = vm.RustNotify
    calls = 0

    def raced_subscribe(*args):
        """Rename the selected root after stat but before the native subscription."""
        nonlocal calls
        calls += 1
        if calls == 1:
            root.rename(tmp_path / "retired")
            raise FileNotFoundError(root)
        return notify(*args)

    monkeypatch.setattr(vm, "RustNotify", raced_subscribe)
    try:
        changes._subscribe()
        assert calls == 2
        assert set(changes._identities) == {tmp_path}
    finally:
        changes.close()


def test_native_submillisecond_wait_stays_bounded() -> None:
    """A positive sub-millisecond deadline cannot become an infinite native wait."""
    changes = _NativeTreeChanges.__new__(_NativeTreeChanges)
    changes._stop = threading.Event()
    changes._notify = MagicMock()
    changes._notify.watch.return_value = "timeout"
    assert changes.wait(0.0001) == set()
    assert changes._notify.watch.call_args.args[2] == 1


def _native_ready(changes: _NativeTreeChanges, marker: Path) -> None:
    """Drain queued startup events through an observed native marker notification."""
    marker.touch()
    deadline = time.monotonic() + 2
    while True:
        remaining = deadline - time.monotonic()
        assert remaining > 0
        events = changes._notify.watch(25, 10, math.ceil(remaining * 1000), None)
        assert not isinstance(events, str)
        if any(Path(path) == marker for _, path in events):
            return


def test_runner_state_watch_filters_logs_and_observes_atomic_receipt(
    tmp_path: Path,
) -> None:
    """Ignore output churn while retaining receipt and runtime handoff events."""
    job = tmp_path / "job"
    job.mkdir()
    changes = _NativeTreeChanges([job], predicate=partial(_runner_state_event, job))
    try:
        _native_ready(changes, job / "native-ready")
        (job / "harbor.log").write_text("output")
        assert changes.wait(0.1) == set()
        staged = job / ".exit_code.123.tmp"
        staged.write_text("0")
        staged.replace(job / "exit_code")
        assert changes.wait(2)
        assert (job / "exit_code").read_text() == "0"
        _native_ready(changes, job / "native-ready-again")
        job.rename(tmp_path / "retired")
        job.mkdir()
        assert changes.wait(2)
        staged = job / ".runtime.json.next.tmp"
        staged.write_text("new identity")
        staged.replace(job / "runtime.json")
        assert changes.wait(2)
    finally:
        changes.close()


def test_runner_state_watch_accepts_a_live_named_work_parent(tmp_path: Path) -> None:
    """A configured work directory named .ge-live still receives receipts."""
    job = tmp_path / ".ge-live" / "job"
    job.mkdir(parents=True)
    changes = _NativeTreeChanges([job], predicate=partial(_runner_state_event, job))
    try:
        _native_ready(changes, job / "native-ready")
        receipt = job / "exit_code"
        receipt.write_text("0")
        assert receipt in changes.wait(2)
    finally:
        changes.close()


def test_native_changes_follow_creation_replacement_and_content(tmp_path: Path) -> None:
    """An absent target remains watched as its parents and source files appear."""
    output = tmp_path / "jobs" / "output"
    changes = _NativeTreeChanges([output])
    try:
        _native_ready(changes, tmp_path / "native-ready")
        assert changes.wait(0.02) == set()
        output.mkdir(parents=True)
        source = output / "stream"
        source.write_text("first")
        assert changes.wait(2)
        replacement = output / "replacement"
        replacement.write_text("second")
        assert replacement in changes.wait(2)
        _native_ready(changes, output / "staged-ready")
        replacement.replace(source)
        assert source in changes.wait(2)
        source.write_text("third")
        assert changes.wait(2)
        assert source.read_text() == "third"
        renamed = output.with_name("old")
        output.rename(renamed)
        output.mkdir()
        assert changes.wait(2)
        (output / "new-stream").write_text("new")
        assert changes.wait(2)
    finally:
        changes.close()


def test_native_changes_exclude_generated_live_files(tmp_path: Path) -> None:
    """Publishing previews cannot trigger repeated scans of their own writes."""
    output = tmp_path / "output"
    output.mkdir()
    generated = output / ".ge-live"
    generated.mkdir()
    source = generated / "steps.jsonl"
    source.write_text("")
    changes = _NativeTreeChanges([tmp_path / "output"], predicate=_live_source_event)
    try:
        changes.wait(0.05)
        source.write_text("generated preview")
        assert changes.wait(0.05) == set()
        assert "Recommended" in repr(changes._notify)
    finally:
        changes.close()


async def test_async_native_changes_release_waiter_and_descriptors(
    tmp_path: Path,
) -> None:
    """Cancellation cleanup joins the kernel waiter and closes every descriptor."""
    changes = _AsyncTreeChanges([tmp_path / "output"])
    (tmp_path / "output").mkdir()
    await asyncio.wait_for(changes.changed.wait(), 2)
    await changes.close()
    assert not changes._thread.is_alive()
    with pytest.raises(RuntimeError, match="closed"):
        changes.native._notify.watch(25, 10, 1, None)
