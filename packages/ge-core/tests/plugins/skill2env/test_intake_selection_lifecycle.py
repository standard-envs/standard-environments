"""Exact selection and cancellation-safe source preparation."""

import asyncio
import tempfile
import threading
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from test_intake_feedback import archive_bytes, github_fixture

from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.plugins.skill2env import sources
from ge_core.plugins.skill2env._upstream import bundle


@pytest.mark.parametrize(
    "operation",
    [
        "_prepare_snapshot",
        "_extract_upload",
        "_load_json_metadata",
        "_verify_blob",
        "temporary",
    ],
)
async def test_cancelled_intake_joins_file_worker_before_cleanup(
    tmp_path, monkeypatch, operation
):
    """Repeated cancellation keeps active worker files alive until work finishes."""
    parent = tmp_path / "intake"
    parent.mkdir()
    monkeypatch.setattr(sources, "intake_root", lambda: parent)
    target = tempfile if operation == "temporary" else sources
    attribute = "TemporaryDirectory" if operation == "temporary" else operation
    original = getattr(target, attribute)
    original_cleanup = tempfile.TemporaryDirectory.cleanup
    entered, release, finished = threading.Event(), threading.Event(), threading.Event()
    cleanups = []

    def cleanup(directory):
        """Observe actual intake removal without replacing its filesystem work."""
        if Path(directory.name).is_relative_to(parent):
            cleanups.append(directory.name)
        return original_cleanup(directory)

    def blocked(*args, **kwargs):
        """Pause the real worker before its next filesystem access."""
        cleanups.clear()
        entered.set()
        try:
            assert release.wait(5)
            return original(*args, **kwargs)
        finally:
            finished.set()

    monkeypatch.setattr(tempfile.TemporaryDirectory, "cleanup", cleanup)
    monkeypatch.setattr(target, attribute, blocked)
    storage = LocalFileStorage(tmp_path / "store")
    persist = AsyncMock(wraps=storage.put_dir_layered)
    monkeypatch.setattr(storage, "put_dir_layered", persist)
    files = {"skill/SKILL.md": b"Review a project."}
    if operation in {"_load_json_metadata", "_verify_blob"}:
        github_fixture(monkeypatch, files)
        preview = sources.preview_github(
            storage, "https://github.com/a/b/tree/main/skill"
        )
    else:
        preview = sources.preview_upload(storage, archive_bytes(files))
    pending = asyncio.create_task(preview)
    try:
        async with asyncio.timeout(2):
            while not entered.is_set() and not pending.done():
                await asyncio.sleep(0.001)
        assert entered.is_set()
        pending.cancel()
        await asyncio.sleep(0)
        pending.cancel()
        await asyncio.sleep(0.05)
        assert not pending.done()
        assert not cleanups
        if operation != "temporary":
            assert list(parent.iterdir())
        persist.assert_not_awaited()
    finally:
        release.set()
        await asyncio.gather(pending, return_exceptions=True)
        assert await asyncio.to_thread(finished.wait, 2)
    assert pending.cancelled()
    assert not list(parent.iterdir())
    persist.assert_not_awaited()


async def test_full_github_inventory_is_selected_once_on_a_worker(
    tmp_path, monkeypatch
):
    """Unselected repository entries cannot monopolize the API event loop."""
    github_fixture(monkeypatch, {"skill/SKILL.md": b"Review a project."})
    original = sources._json_url
    loop_thread = threading.get_ident()
    threads, path_reads = [], {}

    class ObservedEntry(dict):
        """Record actual selection reads of entries that are never downloaded."""

        def get(self, key, default=None):
            """Observe inventory access while preserving ordinary mapping values."""
            threads.append(threading.get_ident())
            if key == "path":
                path_reads[id(self)] = path_reads.get(id(self), 0) + 1
            return super().get(key, default)

    async def inventory(client, url):
        """Add a large valid unselected tail after actual JSON decoding."""
        value = await original(client, url)
        if "/git/trees/" in url:
            value["tree"].extend(
                ObservedEntry(path=f"elsewhere/{index}", type="blob", mode="100644")
                for index in range(5000)
            )
        return value

    monkeypatch.setattr(sources, "_json_url", inventory)
    result = await sources.preview_github(
        LocalFileStorage(tmp_path / "store"), "https://github.com/a/b/tree/main/skill"
    )
    assert result[0].file_count == 1
    assert threads and all(thread != loop_thread for thread in threads)
    assert len(path_reads) == 5000 and set(path_reads.values()) == {1}


@pytest.mark.parametrize("operation", ["mkdir", "copy", "bundle"])
async def test_snapshot_io_failure_refuses_before_persistence(
    tmp_path, monkeypatch, operation
):
    """Preparation I/O failures remain actionable and never store partial sources."""
    storage = LocalFileStorage(tmp_path / "store")
    persist = AsyncMock(wraps=storage.put_dir_layered)
    monkeypatch.setattr(storage, "put_dir_layered", persist)

    def fail(*args, **kwargs):
        """Simulate disk exhaustion at the selected staging boundary."""
        raise OSError("disk full")

    if operation == "mkdir":
        original = Path.mkdir

        def mkdir(path, *args, **kwargs):
            """Fail only the selected snapshot root after upload extraction."""
            if path.name == "skill":
                fail()
            return original(path, *args, **kwargs)

        monkeypatch.setattr(Path, "mkdir", mkdir)
    elif operation == "copy":
        monkeypatch.setattr(sources.shutil, "copy", fail)
    else:
        monkeypatch.setattr(bundle, "load_skill_bundle", fail)
    with pytest.raises(ValueError, match="snapshot.*prepared"):
        await sources.preview_upload(
            storage, archive_bytes({"skill/SKILL.md": b"Review a project."})
        )
    persist.assert_not_awaited()


@pytest.mark.parametrize("descendants", [1, 33])
async def test_skillhub_retains_one_selected_root_and_all_its_assets(
    tmp_path, monkeypatch, descendants
):
    """Nested entry documents retain their bytes without becoming extra selections."""
    path = "SkillHub/skills/selected"
    row = {
        "path": path,
        "license": "MIT",
        "source_url": "https://github.com/author/selected",
        "source_revision": "a" * 40,
    }
    monkeypatch.setattr(sources, "_catalog", AsyncMock(return_value=[row]))
    files = {f"{path}/SKILL.md": b"Selected workflow."}
    files.update(
        {
            f"{path}/child-{index}/SKILL.md": b"Nested asset."
            for index in range(descendants)
        }
    )
    github_fixture(monkeypatch, files, ref="a" * 40)
    storage = LocalFileStorage(tmp_path / "store")
    persist = AsyncMock(wraps=storage.put_dir_layered)
    monkeypatch.setattr(storage, "put_dir_layered", persist)
    result = await sources.preview_skillhub(storage, path)
    assert len(result) == 1
    persist.assert_awaited_once()
    assert result[0].skill_path == path
    assert result[0].license == "MIT"
    assert result[0].original_source_url == row["source_url"]
    assert result[0].file_count == descendants + 1
    restored = tmp_path / "restored"
    await storage.materialise_dir(result[0].manifest_digest, restored)
    assert (restored / "SKILL.md").read_bytes() == b"Selected workflow."
    for index in range(descendants):
        assert (restored / f"child-{index}/SKILL.md").read_bytes() == b"Nested asset."


@pytest.mark.parametrize(
    "kind", ["tree", "blob", "override", "encoded_tree", "encoded_blob"]
)
async def test_skill_document_named_directory_is_an_exact_selection(
    tmp_path, monkeypatch, kind
):
    """Tree targets and folder overrides stay distinct from entry-document blob URLs."""
    files = {
        "foo/SKILL.md/SKILL.md": b"Selected workflow.",
        "foo/sibling/SKILL.md": b"Unrelated sibling.",
    }
    github_fixture(monkeypatch, files)
    is_blob = kind in {"blob", "encoded_blob"}
    suffix = "/SKILL.md" if is_blob else ""
    url_kind = "blob" if is_blob else "tree"
    if kind.startswith("encoded_"):
        url_kind = "%62lob" if is_blob else "%74ree"
    kwargs = {"skill_path": "foo/SKILL.md"} if kind == "override" else {}
    result = await sources.preview_github(
        LocalFileStorage(tmp_path / "store"),
        f"https://github.com/a/b/{url_kind}/main/foo/SKILL.md{suffix}",
        **kwargs,
    )
    assert len(result) == 1
    assert result[0].skill_path == "foo/SKILL.md"
    assert result[0].file_count == 1


@pytest.mark.parametrize("kind", ["skillhub", "blob"])
async def test_skillhub_missing_selected_document_cannot_admit_a_descendant(
    tmp_path, monkeypatch, kind
):
    """A stale catalog row cannot substitute a descendant for its missing entry."""
    path = "SkillHub/skills/selected"
    monkeypatch.setattr(
        sources,
        "_catalog",
        AsyncMock(
            return_value=[
                {
                    "path": path,
                    "license": "MIT",
                    "source_url": "https://github.com/author/selected",
                    "source_revision": "a" * 40,
                }
            ]
        ),
    )
    github_fixture(
        monkeypatch, {f"{path}/child/SKILL.md": b"Nested asset."}, ref="a" * 40
    )
    storage = LocalFileStorage(tmp_path / "store")
    persist = AsyncMock(wraps=storage.put_dir_layered)
    monkeypatch.setattr(storage, "put_dir_layered", persist)
    with pytest.raises(ValueError, match="contains no SKILL.md"):
        if kind == "skillhub":
            await sources.preview_skillhub(storage, path)
        else:
            await sources.preview_github(
                storage, f"https://github.com/a/b/blob/{'a' * 40}/{path}/SKILL.md"
            )
    persist.assert_not_awaited()


async def test_github_modes_and_license_remapping_leave_api_loop(tmp_path, monkeypatch):
    """Remaining file permissions and source-map checks run on joined workers."""
    github_fixture(
        monkeypatch,
        {"skill/SKILL.md": b"Review a project.", "LICENSE": b"Original notice."},
    )
    loop_thread = threading.get_ident()
    threads = []
    original_chmod, original_include = Path.chmod, sources._include_license

    def chmod(path, *args, **kwargs):
        """Observe actual spool permissions while preserving their filesystem writes."""
        threads.append(threading.get_ident())
        return original_chmod(path, *args, **kwargs)

    def include(*args, **kwargs):
        """Record the original license-remapping work without replacing it."""
        threads.append(threading.get_ident())
        return original_include(*args, **kwargs)

    monkeypatch.setattr(Path, "chmod", chmod)
    monkeypatch.setattr(sources, "_include_license", include)
    result = await sources.preview_github(
        LocalFileStorage(tmp_path / "store"), "https://github.com/a/b/tree/main/skill"
    )
    assert result[0].file_count == 2
    assert threads and all(thread != loop_thread for thread in threads)


async def test_cancelled_persistence_keeps_snapshot_until_storage_finishes(
    tmp_path, monkeypatch
):
    """Cancellation joins the actual CAS worker before removing its source files."""
    parent = tmp_path / "intake"
    parent.mkdir()
    monkeypatch.setattr(sources, "intake_root", lambda: parent)
    storage = LocalFileStorage(tmp_path / "store")
    original = storage._put_layered_sync
    entered, release, finished = threading.Event(), threading.Event(), threading.Event()
    staged, stored = [], []

    def blocked(directory, *args):
        """Pause actual layered persistence before its first source read."""
        staged.append(directory)
        entered.set()
        try:
            assert release.wait(5)
            result = original(directory, *args)
            stored.append(result)
            return result
        finally:
            finished.set()

    monkeypatch.setattr(storage, "_put_layered_sync", blocked)
    pending = asyncio.create_task(
        sources.preview_upload(
            storage, archive_bytes({"skill/SKILL.md": b"Review work."})
        )
    )
    try:
        async with asyncio.timeout(2):
            while not entered.is_set() and not pending.done():
                await asyncio.sleep(0.001)
        assert entered.is_set()
        pending.cancel()
        await asyncio.sleep(0)
        pending.cancel()
        await asyncio.sleep(0.05)
        assert not pending.done()
        assert (staged[0] / "SKILL.md").read_bytes() == b"Review work."
    finally:
        release.set()
        await asyncio.gather(pending, return_exceptions=True)
        assert await asyncio.to_thread(finished.wait, 2)
    assert pending.cancelled()
    assert not list(parent.iterdir())
    assert len(stored) == 1
    restored = tmp_path / "restored"
    await storage.materialise_dir(stored[0].digest, restored)
    assert (restored / "SKILL.md").read_bytes() == b"Review work."


@pytest.mark.parametrize(
    "kind,descendants",
    [("blob", 1), ("blob", 33), ("encoded_blob", 1), ("tree", 1), ("override", 1)],
)
async def test_blob_entry_selects_one_root_while_folder_discovery_stays_recursive(
    tmp_path, monkeypatch, kind, descendants
):
    """Entry URLs select one root; folder selections retain descendant choices."""
    files = {"foo/SKILL.md": b"Selected workflow."}
    files.update(
        {f"foo/child-{i}/SKILL.md": b"Nested asset." for i in range(descendants)}
    )
    github_fixture(monkeypatch, files)
    storage = LocalFileStorage(tmp_path / "store")
    persist = AsyncMock(wraps=storage.put_dir_layered)
    monkeypatch.setattr(storage, "put_dir_layered", persist)
    is_blob = kind in {"blob", "encoded_blob", "override"}
    segment = "%62lob" if kind == "encoded_blob" else "blob" if is_blob else "tree"
    kwargs = {"skill_path": "foo"} if kind == "override" else {}
    suffix = "/SKILL.md" if is_blob else ""
    result = await sources.preview_github(
        storage, f"https://github.com/a/b/{segment}/main/foo{suffix}", **kwargs
    )
    expected = 1 if kind in {"blob", "encoded_blob"} else descendants + 1
    assert len(result) == persist.await_count == expected
    selected = next(source for source in result if source.skill_path == "foo")
    assert selected.file_count == descendants + 1
    restored = tmp_path / "restored"
    await storage.materialise_dir(selected.manifest_digest, restored)
    assert (restored / "SKILL.md").read_bytes() == b"Selected workflow."
    for i in range(descendants):
        assert (restored / f"child-{i}/SKILL.md").read_bytes() == b"Nested asset."
