"""Native watches cover directory creation, replacement, content and shutdown."""

import asyncio
from pathlib import Path

import pytest

from ge_core.live.vm import _AsyncTreeChanges, _NativeTreeChanges


def test_native_changes_follow_creation_replacement_and_content(tmp_path: Path) -> None:
    """An absent target remains watched as its parents and source files appear."""
    output = tmp_path / "jobs" / "output"
    changes = _NativeTreeChanges([output])
    try:
        assert changes.wait(0.02) == set()
        output.mkdir(parents=True)
        source = output / "stream"
        source.write_text("first")
        assert changes.wait(2)
        replacement = output / "replacement"
        replacement.write_text("second")
        replacement.replace(source)
        assert changes.wait(2)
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
    changes = _NativeTreeChanges([tmp_path / "output"])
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
