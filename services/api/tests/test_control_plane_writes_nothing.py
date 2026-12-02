"""SN-U14 runtime guard: control-plane flows write nothing to disk outside the
test's object store, in any thread (`ge_api.testing.recorded_disk_writes`)."""

from __future__ import annotations

import asyncio
import os
import shutil
from pathlib import Path

from ge_api.testing import as_user, recorded_disk_writes, write_bundle
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Principal, Role


async def test_the_recorder_reports_a_write_in_any_thread_but_not_the_store(
    tmp_path: Path,
) -> None:
    """A write from a worker thread is caught; the store and reads are not."""
    store = tmp_path / "blobs"
    store.mkdir()
    (tmp_path / "read.txt").write_text("x")

    with recorded_disk_writes(store) as writes:
        await asyncio.to_thread((tmp_path / "scratch.txt").write_text, "x")
        (store / "object").write_bytes(b"x")
        (tmp_path / "read.txt").read_text()

    assert writes == [f"open {os.path.realpath(tmp_path / 'scratch.txt')}"]








