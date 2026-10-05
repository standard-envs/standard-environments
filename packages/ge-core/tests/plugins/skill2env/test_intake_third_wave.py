"""Disk-spool cancellation and aggregate inode admission for external skills."""

import asyncio
import threading
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
from test_intake_feedback import archive_bytes

from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.plugins.skill2env import sources


@pytest.fixture
def observed_spool(tmp_path, monkeypatch):
    """Wrap a real spool and record thread use and writes crossing cancellation."""
    destination = tmp_path / "spool"
    original_open = Path.open
    loop_thread = threading.get_ident()
    operations = []
    entered, release = threading.Event(), threading.Event()
    handles = []

    class Spool:
        """Expose real file operations while making slow disk writes observable."""

        def __init__(self, file):
            """Keep the underlying real file and record all lifecycle operations."""
            self.file = file

        def __enter__(self):
            """Support the original production context-manager lifecycle."""
            return self

        def __exit__(self, *args):
            """Close the real spool through the same observable boundary."""
            self.close()

        def write(self, data):
            """Block worker writes until the test allows their completion."""
            operations.append(("write", threading.get_ident()))
            if threading.get_ident() != loop_thread:
                entered.set()
                assert release.wait(timeout=5), "test did not release disk write"
            return self.file.write(data)

        def close(self):
            """Record closure so cancellation cannot hide a write-after-close race."""
            operations.append(("close", threading.get_ident()))
            self.file.close()

    def open_spool(path, *args, **kwargs):
        """Wrap only the selected write spool while leaving test reads intact."""
        file = original_open(path, *args, **kwargs)
        if path == destination and args == ("wb",):
            operations.append(("open", threading.get_ident()))
            file = Spool(file)
            handles.append(file)
        return file

    monkeypatch.setattr(Path, "open", open_spool)
    return destination, loop_thread, operations, entered, release, handles


async def test_spool_lifecycle_runs_off_event_loop(observed_spool):
    """The API loop remains schedulable while actual disk writes are blocked."""
    destination, loop_thread, operations, entered, release, _ = observed_spool
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(200, content=b"asset")
        )
    ) as client:
        download = asyncio.create_task(
            sources._read_url(
                client,
                "https://raw.githubusercontent.com/a/b/revision/asset",
                64,
                destination,
            )
        )
        try:
            for _ in range(100):
                if entered.is_set() or download.done():
                    break
                await asyncio.sleep(0.001)
            assert entered.is_set(), "disk write did not leave the event loop"
            assert not download.done()
        finally:
            release.set()
            await download
    assert destination.read_bytes() == b"asset"
    assert [kind for kind, _ in operations] == ["open", "write", "close"]
    assert all(thread != loop_thread for _, thread in operations)


async def test_cancelled_spool_waits_for_write_before_close(observed_spool):
    """Repeated cancellation cannot close a spool while its worker still writes."""
    destination, _, operations, entered, release, handles = observed_spool
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(200, content=b"asset")
        )
    ) as client:
        download = asyncio.create_task(
            sources._read_url(
                client,
                "https://raw.githubusercontent.com/a/b/revision/asset",
                64,
                destination,
            )
        )
        try:
            for _ in range(100):
                if entered.is_set() or download.done():
                    break
                await asyncio.sleep(0.001)
            assert entered.is_set(), "disk write did not leave the event loop"
            download.cancel()
            await asyncio.sleep(0)
            download.cancel()
            await asyncio.sleep(0.01)
            assert not handles[0].file.closed
            assert not download.done()
        finally:
            release.set()
            if not download.done():
                with pytest.raises(asyncio.CancelledError):
                    await download
            else:
                await download
    assert handles[0].file.closed
    assert [kind for kind, _ in operations] == ["open", "write", "close"]
    assert destination.read_bytes() == b"asset"


async def test_cancelled_open_closes_the_eventually_created_spool(
    observed_spool, monkeypatch
):
    """Cancellation during a slow open cannot leave its eventual file handle behind."""
    destination, loop_thread, operations, _, release_write, handles = observed_spool
    entered, release = threading.Event(), threading.Event()
    open_spool = Path.open

    def blocked_open(path, *args, **kwargs):
        """Delay only the selected spool open on its disk worker."""
        if (
            path == destination
            and args == ("wb",)
            and threading.get_ident() != loop_thread
        ):
            entered.set()
            assert release.wait(timeout=5), "test did not release spool open"
        return open_spool(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", blocked_open)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(200, content=b"asset")
        )
    ) as client:
        download = asyncio.create_task(
            sources._read_url(
                client,
                "https://raw.githubusercontent.com/a/b/revision/asset",
                64,
                destination,
            )
        )
        try:
            for _ in range(100):
                if entered.is_set() or download.done():
                    break
                await asyncio.sleep(0.001)
            assert entered.is_set(), "spool open did not leave the event loop"
            download.cancel()
            await asyncio.sleep(0)
            assert not download.done()
        finally:
            release.set()
            release_write.set()
            if not download.done():
                with pytest.raises(asyncio.CancelledError):
                    await download
            else:
                await download
    assert handles[0].file.closed
    assert [kind for kind, _ in operations] == ["open", "close"]


async def test_empty_nested_snapshots_refuse_before_next_copy(tmp_path, monkeypatch):
    """Zero-byte descendants cannot multiply retained file and directory inodes."""
    monkeypatch.setattr(sources, "MAX_SOURCE_FILES", 5)
    intake = tmp_path / "intake"
    intake.mkdir()
    monkeypatch.setattr(sources, "intake_root", lambda: intake)
    files = {
        "parent/SKILL.md": b"",
        "parent/child/SKILL.md": b"",
        "parent/child/asset": b"",
    }
    copied = []
    copy = sources.shutil.copy

    def tracked_copy(source, destination):
        """Observe copying without changing its actual on-disk semantics."""
        copied.append(destination)
        return copy(source, destination)

    monkeypatch.setattr(sources.shutil, "copy", tracked_copy)
    storage = LocalFileStorage(tmp_path / "store")
    persist = AsyncMock(wraps=storage.put_dir_layered)
    monkeypatch.setattr(storage, "put_dir_layered", persist)
    with pytest.raises(ValueError, match="aggregate.*staging.*entry limit"):
        await sources.preview_upload(storage, archive_bytes(files))
    assert len(copied) == 3
    assert all(not path.exists() for path in copied)
    assert list(intake.iterdir()) == []
    persist.assert_not_awaited()


@pytest.mark.parametrize("extra_budget", [0, 1])
async def test_entry_budget_preserves_recursive_assets_and_licenses(
    tmp_path, monkeypatch, extra_budget
):
    """Exact aggregate admission retains parent references and ancestor licenses."""
    monkeypatch.setattr(sources, "MAX_SOURCE_FILES", 10 + extra_budget)
    files = {
        "LICENSE": b"",
        "parent/SKILL.md": b"",
        "parent/child/SKILL.md": b"",
        "parent/child/asset": b"",
    }
    storage = LocalFileStorage(tmp_path / "store")
    result = await sources.preview_upload(storage, archive_bytes(files))
    assert {source.skill_path for source in result} == {"parent", "parent/child"}
    assert sum(source.file_count for source in result) == 7
    for index, source in enumerate(result):
        restored = tmp_path / f"restored-{index}"
        await storage.materialise_dir(source.manifest_digest, restored)
        assert (restored / "source-licenses/LICENSE").read_bytes() == b""
        assert (restored / "SKILL.md").read_bytes() == b""
        asset = "child/asset" if source.skill_path == "parent" else "asset"
        assert (restored / asset).read_bytes() == b""
