"""The server's own credential check on uploads (C1): what `se push` refuses on the
author's machine is refused again on what the API stored, before anything indexes it."""

from __future__ import annotations

import asyncio
import io
import tarfile
import threading
import time
import zipfile
from pathlib import Path

import pytest
import sqlalchemy as sa

from ge_api.db.tables import ContentScan, SkillOverlay, Task
from ge_api.services import upload_secrets
from ge_api.services.bundle_stream import UploadRefused
from ge_api.services.bundles import archive_dir
from ge_api.testing import as_user
from ge_core import secret_scan
from ge_core.layer_manifest import LayerEntry
from ge_core.storage_stream import SMALL_OBJECT_BYTES, CorruptObject

OWNER = "dev-contributor"
#: A GitHub token shape from the platform's sensitive-shape registry.
TOKEN = "ghp_" + "a1B2c3D4e5F6g7H8" * 2


def _tar_gz(files: dict[str, bytes]) -> bytes:
    """A `.tar.gz` holding *files* by path."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def _zip(files: dict[str, bytes]) -> bytes:
    """A `.zip` holding *files* by path."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, data in files.items():
            archive.writestr(name, data)
    return buffer.getvalue()


async def _push(client, bundle_dir: Path, *allow: str):
    """POST *bundle_dir* to `/bundles` as the owner, with `allow` globs."""
    return await client.post(
        "/bundles",
        params={"allow": list(allow)},
        files={"bundle": ("b.tar.gz", archive_dir(bundle_dir), "application/gzip")},
        headers=as_user(OWNER),
    )


async def _task_count(session) -> int:
    """How many task versions are indexed."""
    return await session.scalar(sa.select(sa.func.count()).select_from(Task)) or 0








def _skills(root: Path, **extra: str) -> bytes:
    """One skill folder plus any *extra* files by path."""
    (root / "review").mkdir(parents=True)
    (root / "review" / "SKILL.md").write_text("# Review\n")
    for path, text in extra.items():
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text(text)
    return archive_dir(root)






def test_a_task_toml_past_the_toml_bound_is_refused_unread() -> None:
    """Such a task.toml is refused before any byte is read, so a near-2 GiB one
    costs the API no memory."""
    from ge_api.services.bundle_stream import UploadRefused
    from ge_core.layer_manifest import LayerEntry

    class _NoReads:
        """Storage that fails the test on any read."""

        def read_range(self, *_args: object) -> bytes:
            """Refuse the read."""
            raise AssertionError("task.toml was read")

    entries = (LayerEntry("task.toml", "sha256:" + "1" * 64, SMALL_OBJECT_BYTES + 1),)

    with pytest.raises(UploadRefused, match="task.toml is past"):
        upload_secrets._reasons(_NoReads(), entries, set())  # type: ignore[arg-type]


























class _Clock:
    """A `time` stand-in whose clock moves only when a test moves it."""

    def __init__(self, step: float = 0.0) -> None:
        """Start at 0, moving *step* seconds on every read."""
        self.now, self.step = 0.0, step

    def monotonic(self) -> float:
        """The current time, then move on by *step*."""
        self.now += self.step
        return self.now




async def test_a_slowly_streamed_clean_upload_is_not_refused(
    bundle_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An upload whose chunks arrive an hour apart is stored as usual."""
    from ge_api.services.bundle_stream import store_streamed_bundle
    from ge_core.adapters.local_storage import LocalFileStorage

    clock = _Clock()
    monkeypatch.setattr(secret_scan, "time", clock)
    body = archive_dir(bundle_dir)

    async def slow():
        """The archive in small chunks, each an hour after the last."""
        for start in range(0, len(body), 256):
            clock.now += 3600.0
            yield body[start : start + 256]

    streamed = await store_streamed_bundle(
        LocalFileStorage(tmp_path / "cas"),
        slow(),
        member_scan=upload_secrets.member_scan("ge-sk-"),
    )

    assert streamed.flagged == frozenset()


async def test_a_wrapped_bundle_keeps_only_its_own_folders_flagged_paths(
    tmp_path: Path,
) -> None:
    """Flagged paths are matched on the root folder's whole segment: a hidden sibling
    whose name starts the same is left out, and the root's own path is re-rooted."""
    from ge_api.services.bundle_stream import store_streamed_bundle
    from ge_core.adapters.local_storage import LocalFileStorage

    body = _tar_gz(
        {
            "task/task.toml": b'version = "1.0"\n',
            "task/leak.txt": TOKEN.encode(),
            ".task-extra/leak.txt": TOKEN.encode(),
            ".task/other.txt": TOKEN.encode(),
        }
    )

    async def chunks():
        """The archive in one chunk."""
        yield body

    streamed = await store_streamed_bundle(
        LocalFileStorage(tmp_path / "cas"),
        chunks(),
        member_scan=upload_secrets.member_scan("ge-sk-"),
    )

    assert streamed.flagged == frozenset({"leak.txt"})
    assert {entry.path for entry in streamed.entries} >= streamed.flagged


@pytest.mark.parametrize("root", ["", "task/"])
async def test_an_oversized_root_task_toml_is_never_scanned(
    root: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A root task.toml its declared size already refuses streams past no scan, so it
    is never read; the upload is refused for its size."""
    from ge_api.services.bundle_stream import store_streamed_bundle
    from ge_core.adapters.local_storage import LocalFileStorage

    scanned: list[str] = []

    class Recording(upload_secrets.LeakScan):
        """The upload scan, noting each path it is made for."""

        def __init__(self, path: str, *args: object) -> None:
            """Note *path*, then scan as usual."""
            scanned.append(path)
            super().__init__(path, *args)  # type: ignore[arg-type]

    monkeypatch.setattr(upload_secrets, "LeakScan", Recording)
    body = _tar_gz(
        {
            f"{root}task.toml": b"#" * secret_scan.MAX_TASK_TOML_BYTES + b"\n",
            f"{root}notes.txt": b"hello\n",
        }
    )

    async def chunks():
        """The archive in one chunk."""
        yield body

    storage = LocalFileStorage(tmp_path / "cas")
    streamed = await store_streamed_bundle(
        storage, chunks(), member_scan=upload_secrets.member_scan("ge-sk-")
    )

    assert scanned == [f"{root}notes.txt"]
    with pytest.raises(UploadRefused, match="task.toml is past"):
        await upload_secrets.check_upload_secrets(storage, streamed)


async def _stored(storage, files: dict[str, bytes]) -> list[LayerEntry]:
    """*files* put in *storage*, as the entries a layer manifest lists for them."""
    return [
        LayerEntry(path, (await storage.put_bytes(data)).digest, len(data))
        for path, data in files.items()
    ]


def _reads(monkeypatch: pytest.MonkeyPatch, storage) -> list[str]:
    """Every digest read from *storage*, as it is opened."""
    reads: list[str] = []
    original = storage.open_reader

    def spy(digest, *args, **kwargs):
        """Note the read, then read as usual."""
        reads.append(digest)
        return original(digest, *args, **kwargs)

    monkeypatch.setattr(storage, "open_reader", spy)
    return reads














