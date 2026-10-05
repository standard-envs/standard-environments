"""Normalize admitted metadata and keep catalog parsing cancellable off the loop."""

import asyncio
import tempfile
import threading
from pathlib import Path

import httpx
import pytest
from test_intake_feedback import archive_bytes

from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.plugins.skill2env import sources
from ge_core.plugins.skill2env._upstream.bundle import load_skill_bundle


@pytest.mark.parametrize(
    "folder,frontmatter,expected",
    [
        (
            "parent/review",
            "description: '  helpful  '",
            ("review", "helpful", "unknown"),
        ),
        ("parent/review", "name: ''", ("review", "", "unknown")),
        ("parent/review", "name: '   '", ("review", "", "unknown")),
        ("", "description: ''", ("skill", "", "unknown")),
        (
            "review",
            "name: '  clean  '\ndescription: '  helpful  '\nlicense: '  MIT  '",
            ("clean", "helpful", "MIT"),
        ),
        ("review", "name: clean\nlicense: '   '", ("clean", "", "unknown")),
        (
            "review",
            "name: clean\nlicense: {id: MIT, approved: true}",
            ("clean", "", '{"approved": true, "id": "MIT"}'),
        ),
    ],
)
async def test_snapshot_preview_matches_normalized_stored_bundle(
    tmp_path, folder, frontmatter, expected
):
    """Normalize display fields while retaining exact source bytes and inventory."""
    staged = []

    class Storage(LocalFileStorage):
        """Observe the actual selected root before persisting its ordinary manifest."""

        async def put_dir_layered(self, root):
            """Record the upstream fallback root while keeping actual storage writes."""
            staged.append(root.name)
            return await super().put_dir_layered(root)

    storage = Storage(tmp_path / "store")
    content = ("---\n" + frontmatter + "\n---\nReview work.\n").encode()
    prefix = folder + "/" if folder else ""
    data = archive_bytes(
        {prefix + "SKILL.md": content, prefix + "asset.bin": b"\x00asset"}
    )
    first = (await sources.preview_upload(storage, data))[0]
    again = (await sources.preview_upload(storage, data))[0]
    selected_name = Path(folder).name if folder else "skill"
    assert (first.name, first.description, first.license) == expected
    assert (again.name, again.description, again.license) == expected
    assert staged == [selected_name, selected_name]
    assert first.manifest_digest == again.manifest_digest
    assert first.bundle_digest == again.bundle_digest
    assert first.file_count == 2 and first.size_bytes == len(content) + 6
    restored = tmp_path / "restored" / selected_name
    await storage.materialise_dir(first.manifest_digest, restored)
    assert (restored / "SKILL.md").read_bytes() == content
    assert (restored / "asset.bin").read_bytes() == b"\x00asset"
    assert sorted(path.name for path in restored.iterdir()) == ["SKILL.md", "asset.bin"]
    bundle = load_skill_bundle(restored)
    assert bundle.digest == first.bundle_digest
    assert (bundle.name, bundle.description, bundle.license) == expected


@pytest.fixture
def catalog_transport(tmp_path, monkeypatch):
    """Serve real GitHub catalog metadata and CSV without any external networking."""
    parent = tmp_path / "intake"
    parent.mkdir()
    monkeypatch.setattr(sources, "intake_root", lambda: parent)
    monkeypatch.setattr(sources, "_catalog_cache", None)
    monkeypatch.setattr(sources, "_catalog_lock", asyncio.Lock())
    state = {
        "csv": b"license,source_link,local_path,skill_id\nMIT,https://github.com/a/b,SkillHub/skills/review/SKILL.md,review\n"
    }
    requests = []
    original = httpx.AsyncClient

    def respond(request):
        """Return one pinned index and refuse downloads of skill contents."""
        requests.append(str(request.url))
        if request.url.host == "api.github.com":
            assert request.url.path.endswith("/commits/HEAD")
            return httpx.Response(200, json={"sha": "a" * 40})
        assert request.url.path.endswith(
            "/" + "a" * 40 + "/SkillHub/skillhub_source_licenses.csv"
        )
        return httpx.Response(200, content=state["csv"])

    def client(**kwargs):
        """Preserve the actual streaming HTTP client with an in-process transport."""
        return original(**kwargs, transport=httpx.MockTransport(respond))

    monkeypatch.setattr(sources.httpx, "AsyncClient", client)
    return state, requests, parent


@pytest.mark.parametrize(
    "missing", ["skill_id", "license", "source_link", "local_path"]
)
async def test_catalog_missing_required_values_never_poison_cache(
    catalog_transport, missing
):
    """Reject omitted CSV cells before caching and recover on the next valid fetch."""
    state, requests, parent = catalog_transport
    values = {
        "skill_id": "review",
        "license": "MIT",
        "source_link": "https://github.com/a/b",
        "local_path": "SkillHub/skills/review/SKILL.md",
    }
    order = [key for key in values if key != missing] + [missing]
    state["csv"] = (
        ",".join(order) + "\n" + ",".join(values[key] for key in order[:-1]) + "\n"
    ).encode()
    with pytest.raises(ValueError, match="invalid SkillHub index"):
        await sources.search_skillhub("review")
    assert sources._catalog_cache is None
    assert not list(parent.iterdir())
    state["csv"] = (
        ",".join(order) + "\n" + ",".join(values[key] for key in order) + "\n"
    ).encode()
    rows, total = await sources.search_skillhub("review")
    assert total == 1 and rows[0]["name"] == "review"
    assert all(
        isinstance(rows[0][field], str)
        for field in ("name", "license", "path", "source_url")
    )
    assert len(requests) == 4
    assert not list(parent.iterdir())


@pytest.mark.parametrize("identifier", ["", "   "])
async def test_catalog_empty_identifier_is_actionable(catalog_transport, identifier):
    """An empty or whitespace display ID never enters the advisory cache."""
    state, _, _ = catalog_transport
    state["csv"] = (
        "license,source_link,local_path,skill_id\nMIT,https://github.com/a/b,SkillHub/skills/review/SKILL.md,"
        + identifier
        + "\n"
    ).encode()
    with pytest.raises(ValueError, match="invalid SkillHub index"):
        await sources.search_skillhub("review")
    assert sources._catalog_cache is None


@pytest.fixture
def observed_catalog_parser(catalog_transport, monkeypatch):
    """Pause the actual CSV parser worker and observe spool cleanup thread use."""
    _, _, parent = catalog_transport
    loop_thread = threading.get_ident()
    entered, release = threading.Event(), threading.Event()
    parser_threads, cleanup_threads, paths = [], [], []
    original_reader, original_cleanup = (
        sources.csv.DictReader,
        tempfile.TemporaryDirectory.cleanup,
    )

    def reader(handle, *args, **kwargs):
        """Pause only an off-loop parser so broken production cannot stall the test."""
        parser_threads.append(threading.get_ident())
        paths.append(Path(handle.name))
        entered.set()
        if threading.get_ident() != loop_thread:
            assert release.wait(5)
            assert paths[-1].is_file(), "cleanup removed an in-flight parser's spool"
        return original_reader(handle, *args, **kwargs)

    def cleanup(directory):
        """Observe catalog spool removal while keeping actual cleanup."""
        if paths and Path(directory.name) == paths[0].parent:
            cleanup_threads.append(threading.get_ident())
        return original_cleanup(directory)

    monkeypatch.setattr(sources.csv, "DictReader", reader)
    monkeypatch.setattr(tempfile.TemporaryDirectory, "cleanup", cleanup)
    return entered, release, parser_threads, cleanup_threads, paths, loop_thread, parent


async def parser_entered(entered, pending):
    """Bound the parser-entry witness while allowing the loop to schedule work."""
    async with asyncio.timeout(2):
        while not entered.is_set() and not pending.done():
            await asyncio.sleep(0.001)
    assert entered.is_set()


async def test_catalog_parser_and_cleanup_leave_event_loop(observed_catalog_parser):
    """The loop remains schedulable while actual CSV parsing waits on its worker."""
    entered, release, parser_threads, cleanup_threads, _, loop_thread, parent = (
        observed_catalog_parser
    )
    pending = asyncio.create_task(sources.search_skillhub("review"))
    try:
        await parser_entered(entered, pending)
        await asyncio.sleep(0)
        assert not pending.done()
        assert parser_threads and all(
            thread != loop_thread for thread in parser_threads
        )
    finally:
        release.set()
        rows, total = await asyncio.wait_for(pending, 2)
    assert total == 1 and rows[0]["source_revision"] == "a" * 40
    assert cleanup_threads and all(thread != loop_thread for thread in cleanup_threads)
    assert not list(parent.iterdir())


async def test_catalog_cancellation_waits_for_parser_before_cleanup(
    observed_catalog_parser,
):
    """Repeated cancellation retains the parser's spool until its disk work finishes."""
    entered, release, parser_threads, cleanup_threads, paths, loop_thread, parent = (
        observed_catalog_parser
    )
    pending = asyncio.create_task(sources.search_skillhub("review"))
    try:
        await parser_entered(entered, pending)
        assert parser_threads and all(
            thread != loop_thread for thread in parser_threads
        )
        pending.cancel()
        await asyncio.sleep(0)
        pending.cancel()
        await asyncio.sleep(0)
        assert not pending.done()
        assert paths[0].is_file() and not cleanup_threads
        assert sources._catalog_cache is None
    finally:
        release.set()
        await asyncio.gather(pending, return_exceptions=True)
    assert pending.cancelled()
    assert cleanup_threads and all(thread != loop_thread for thread in cleanup_threads)
    assert not list(parent.iterdir())
    assert sources._catalog_cache is None


@pytest.mark.parametrize("mode", ["wb", "r"])
async def test_catalog_spool_io_failure_is_actionable_and_retryable(
    catalog_transport, monkeypatch, mode
):
    """Actual index open failures leave no cache or spool and allow a fresh retry."""
    _, requests, parent = catalog_transport
    original = Path.open

    def fail(path, *args, **kwargs):
        """Fail only the CSV download or parser file access."""
        requested = args[0] if args else kwargs.get("mode", "r")
        if path.name == "index.csv" and requested == mode:
            raise OSError("intake volume unavailable")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", fail)
    with pytest.raises(ValueError, match="SkillHub index.*spooled"):
        await sources.search_skillhub("review")
    assert sources._catalog_cache is None
    assert not list(parent.iterdir())
    monkeypatch.setattr(Path, "open", original)
    rows, total = await sources.search_skillhub("review")
    assert total == 1 and rows[0]["name"] == "review"
    assert len(requests) == 4
    assert not list(parent.iterdir())
