"""Committed eval tasks found in a git tree and packed as the bundle store reads them,
against tree bodies recorded from GitHub on 2026-10-10."""

from __future__ import annotations

import asyncio
import gzip
import io
import json
import tarfile
from collections.abc import AsyncGenerator, AsyncIterator, Callable
from pathlib import Path

import httpx
import pytest

from ge_core import repo_tasks
from ge_core.github_app import GithubApp, GithubAppConfig, GithubFileMissing, TreeEntry
from ge_core.layer_manifest import LayerEntry
from ge_core.repo_tasks import (
    FILES_IN_FLIGHT,
    TaskFolder,
    bounded,
    folder_files,
    packed,
    task_folders,
)

FIXTURES = Path(__file__).parent / "fixtures" / "github-app-2026-10-10"
CONFIG = GithubAppConfig(
    app_id=1, slug="t", private_key="k", client_id="c", client_secret="s"
)


def recorded(name: str) -> dict:
    """One recorded GitHub body."""
    return json.loads((FIXTURES / f"{name}.json").read_text())


def entry(path: str, kind: str = "blob", mode: str = "100644", size: int = 1):
    """A tree entry; only blobs carry a size."""
    return TreeEntry(
        path=path,
        mode=mode,
        kind=kind,
        sha=f"sha-{path}",
        size=size if kind == "blob" else 0,
    )


def github(status: int, body: object) -> GithubApp:
    """An App whose every request gets *status* and *body*."""

    def answer(request: httpx.Request) -> httpx.Response:
        """The one planned answer."""
        if isinstance(body, bytes):
            return httpx.Response(status, content=body)
        return httpx.Response(status, json=body)

    return GithubApp(CONFIG, httpx.AsyncClient(transport=httpx.MockTransport(answer)))


async def test_a_recorded_folder_tree_reads_as_entries() -> None:
    """GitHub's recursive listing of one task folder keeps paths, modes and sizes."""
    entries = await github(200, recorded("git_tree_folder")).tree("t", "o/r", "x")
    blobs = {item.path: item for item in entries if item.kind == "blob"}
    assert blobs["task.toml"].size == 3974
    assert blobs["solution/solve.sh"].mode == "100755"
    assert {item.path for item in entries if item.kind == "tree"} >= {"tests/rubric"}


async def test_an_unknown_tree_is_missing_and_a_truncated_one_is_refused() -> None:
    """GitHub's 422 for an unknown sha is missing; a partial listing is never used."""
    with pytest.raises(GithubFileMissing):
        await github(422, recorded("git_tree_unknown")).tree("t", "o/r", "0" * 40)
    with pytest.raises(ValueError, match="truncated"):
        await github(200, {"sha": "x", "tree": [], "truncated": True}).tree(
            "t", "o/r", "x"
        )


async def test_an_unknown_blob_is_missing() -> None:
    """GitHub answers an unknown blob with 404."""
    with pytest.raises(GithubFileMissing):
        async for _ in github(404, b"").blob("t", "o/r", "0" * 40):
            pass


def test_task_folders_are_found_under_the_root_and_never_nested() -> None:
    """A `task.toml` makes a folder a task; one inside a task belongs to that task."""
    entries = [
        entry("evals", "tree"),
        entry("evals/tasks", "tree"),
        entry("evals/tasks/b", "tree"),
        entry("evals/tasks/b/task.toml"),
        entry("evals/tasks/a", "tree"),
        entry("evals/tasks/a/task.toml"),
        entry("evals/tasks/a/fixtures", "tree"),
        entry("evals/tasks/a/fixtures/task.toml"),
        entry("other", "tree"),
        entry("other/task.toml"),
    ]
    assert task_folders(entries, "evals") == [
        TaskFolder("evals/tasks/a", "sha-evals/tasks/a"),
        TaskFolder("evals/tasks/b", "sha-evals/tasks/b"),
    ]
    assert task_folders(entries, "missing") == []


def test_folder_files_keep_regular_files_and_set_the_gate_result_aside() -> None:
    """Links and submodules are skipped; the gate result is not part of the version."""
    listing = folder_files(
        [
            entry("task.toml"),
            entry("solve.sh", mode="100755"),
            entry("link", mode="120000"),
            entry("vendor", "commit", mode="160000"),
            entry("gate.json"),
            entry("tests", "tree"),
        ],
        "gate.json",
    )
    assert [item.path for item in listing.files] == ["task.toml", "solve.sh"]
    assert listing.evidence is not None and listing.evidence.path == "gate.json"


def _reader(contents: dict[str, bytes]):
    """Read each entry's bytes from *contents*, in two chunks."""

    async def read(item: TreeEntry) -> AsyncGenerator[bytes]:
        """Yield the file's bytes split in half."""
        data = contents[item.path]
        yield data[: len(data) // 2]
        yield data[len(data) // 2 :]

    return read


async def _collect(stream: AsyncIterator[bytes]) -> bytes:
    """Every chunk of *stream*, joined."""
    return b"".join([chunk async for chunk in stream])


async def test_packed_is_a_tar_gz_with_each_file_its_mode_and_no_owner() -> None:
    """The packed folder opens as a gzip tar holding exactly the files, owner zeroed."""
    contents = {"task.toml": b"x" * 700, "tests/test.sh": b"#!/bin/sh\n"}
    files = [
        entry("task.toml", size=700),
        entry("tests/test.sh", mode="100755", size=10),
    ]
    data = await _collect(packed(files, _reader(contents)))
    with tarfile.open(fileobj=io.BytesIO(gzip.decompress(data))) as archive:
        members = {member.name: member for member in archive.getmembers()}
        assert set(members) == set(contents)
        assert members["tests/test.sh"].mode == 0o755
        assert members["task.toml"].uid == 0 and members["task.toml"].mtime == 0
        for name, body in contents.items():
            extracted = archive.extractfile(members[name])
            assert extracted is not None and extracted.read() == body


@pytest.mark.parametrize("actual", [b"short", b"x" * 20])
async def test_a_file_not_its_tree_size_is_refused(actual: bytes) -> None:
    """A blob shorter or longer than its tree entry never becomes a version."""
    files = [entry("task.toml", size=10)]
    with pytest.raises(ValueError, match="not the 10 bytes"):
        await _collect(packed(files, _reader({"task.toml": actual})))


def test_the_repository_root_is_a_task_root() -> None:
    """`output = "."` reads tasks from the repository's root, as `relative_repo_path`
    allows."""
    entries = [entry("a", "tree"), entry("a/task.toml"), entry("task.toml")]
    assert [folder.path for folder in task_folders(entries, ".")] == ["a"]


def test_links_and_submodules_are_named_for_refusal() -> None:
    """A version cannot hold them, so the folder lists them instead of dropping them."""
    listing = folder_files(
        [
            entry("task.toml"),
            entry("link", mode="120000"),
            entry("vendor", "commit", mode="160000"),
        ],
        "gate.json",
    )
    assert listing.skipped == ("link", "vendor")


def test_a_root_spelled_with_dot_segments_still_matches() -> None:
    """`./evals` and `evals/./tasks` are valid roots; git paths never carry `./`."""
    entries = [entry("evals/tasks/a", "tree"), entry("evals/tasks/a/task.toml")]
    assert [f.path for f in task_folders(entries, "./evals")] == ["evals/tasks/a"]
    assert [f.path for f in task_folders(entries, "evals/./tasks")] == ["evals/tasks/a"]


async def test_a_blob_read_cut_short_is_closed_at_once() -> None:
    """Refusing an oversized blob closes its stream then, not when it is collected."""
    closed: list[str] = []

    async def read(file: TreeEntry) -> AsyncGenerator[bytes]:
        """Twice the tree's size, recording when GitHub's response would be released."""
        try:
            yield b"x" * 10
            yield b"x" * 10
        finally:
            closed.append(file.path)

    stream = packed([entry("task.toml", size=10)], read)
    with pytest.raises(ValueError, match="not the 10 bytes"):
        async for _ in stream:
            assert closed == []
    assert closed == ["task.toml"]


@pytest.mark.parametrize("window", [1, 2, FILES_IN_FLIGHT])
async def test_a_folder_reads_several_files_from_github_at_once(
    window: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """GitHub's answers for the next files start while one file streams, so a folder of
    many small files waits a round trip per batch, never past FILES_IN_FLIGHT."""
    live: set[str] = set()
    peak = 0

    async def read(file: TreeEntry) -> AsyncGenerator[bytes]:
        """Two chunks a round trip apart, counting the reads open at once."""
        nonlocal peak
        live.add(file.path)
        peak = max(peak, len(live))
        try:
            await asyncio.sleep(0.01)
            yield b"x"
            await asyncio.sleep(0.01)
            yield b"y"
        finally:
            live.discard(file.path)

    monkeypatch.setattr(repo_tasks, "FILES_IN_FLIGHT", window)
    files = [entry(f"f{i}", size=2) for i in range(20)]
    data = await _collect(packed(files, read))
    with tarfile.open(fileobj=io.BytesIO(gzip.decompress(data))) as archive:
        assert archive.getnames() == [file.path for file in files]
    assert peak == window and live == set()


def _tracked() -> tuple[
    set[str], set[str], Callable[[TreeEntry], AsyncGenerator[bytes]]
]:
    """A reader recording which reads began and which were closed; f2 is short."""
    started: set[str] = set()
    closed: set[str] = set()

    async def read(file: TreeEntry) -> AsyncGenerator[bytes]:
        """One byte, none for f2, and a record of its start and close."""
        started.add(file.path)
        try:
            await asyncio.sleep(0)
            yield b"" if file.path == "f2" else b"x"
        finally:
            closed.add(file.path)

    return started, closed, read


async def test_a_failed_read_closes_every_read_already_started() -> None:
    """A refusal mid-folder releases every GitHub answer opened ahead of it."""
    started, closed, read = _tracked()
    files = [entry(f"f{i}") for i in range(FILES_IN_FLIGHT + 4)]
    with pytest.raises(ValueError, match="f2 is not the 1 bytes"):
        await _collect(packed(files, read))
    assert len(started) > 3 and closed == started


async def test_a_pack_stopped_at_a_header_closes_every_read_started() -> None:
    """A consumer that stops after the first header leaves no GitHub answer open."""
    started, closed, read = _tracked()
    stream = packed([entry(f"f{i}", size=4096) for i in range(4)], read)
    assert await anext(stream)
    await stream.aclose()
    assert started and closed == started


async def test_a_pack_cancelled_as_a_read_opens_closes_it_at_once() -> None:
    """Cancelled just after GitHub's first chunk arrives but before the pack resumes,
    the read is closed then, not later by the garbage collector."""
    started: set[str] = set()
    closed: set[str] = set()
    opened = asyncio.Event()

    async def read(file: TreeEntry) -> AsyncGenerator[bytes]:
        """One byte after a round trip, signalling the moment it is ready."""
        started.add(file.path)
        try:
            await asyncio.sleep(0.01)
            opened.set()
            yield b"x"
        finally:
            closed.add(file.path)

    async def consume() -> None:
        """Drain the pack."""
        await _collect(packed([entry("f0")], read))

    task = asyncio.create_task(consume())
    await opened.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert closed == started == {"f0"}


async def test_a_github_error_opening_a_file_ahead_reaches_the_import_unchanged() -> (
    None
):
    """A read that GitHub refuses before its first chunk raises its own error, which the
    import retries or reports, and every other read opened ahead is closed."""
    started: set[str] = set()
    closed: set[str] = set()
    refused = httpx.HTTPStatusError(
        "503",
        request=httpx.Request("GET", "https://api.github.com"),
        response=httpx.Response(503),
    )

    async def read(file: TreeEntry) -> AsyncGenerator[bytes]:
        """One byte, but GitHub answers 503 for f3."""
        started.add(file.path)
        try:
            await asyncio.sleep(0.01)
            if file.path == "f3":
                raise refused
            yield b"x"
        finally:
            closed.add(file.path)

    files = [entry(f"f{i}") for i in range(FILES_IN_FLIGHT + 4)]
    with pytest.raises(httpx.HTTPStatusError) as raised:
        await _collect(packed(files, read))
    assert raised.value is refused
    assert "f3" in started and closed == started


async def test_folders_packing_at_once_share_one_github_bound() -> None:
    """Concurrent folders, and concurrent imports, never hold more GitHub reads open
    than one shared bound, and they all finish."""
    live = 0
    peak = 0

    async def read(file: TreeEntry) -> AsyncGenerator[bytes]:
        """Two chunks a round trip apart, counting reads open across every folder."""
        nonlocal live, peak
        live += 1
        peak = max(peak, live)
        try:
            await asyncio.sleep(0.005)
            yield b"x"
            await asyncio.sleep(0.005)
            yield b"y"
        finally:
            live -= 1

    slots = asyncio.Semaphore(5)
    folders = [[entry(f"{n}/f{i}", size=2) for i in range(12)] for n in range(4)]
    packs = await asyncio.gather(
        *(_collect(packed(files, bounded(read, slots))) for files in folders)
    )
    assert all(packs) and peak == 5 and live == 0


async def test_a_failed_or_cancelled_folder_gives_back_its_github_slots() -> None:
    """Reads closed by a refusal or a cancel free their shared slots, so the next
    folder on the worker can still take every slot."""
    slots = asyncio.Semaphore(3)
    held = asyncio.Event()

    async def read(file: TreeEntry) -> AsyncGenerator[bytes]:
        """Short for f1; waits forever on g files once all three slots are held."""
        if file.path.startswith("g"):
            held.set()
            await asyncio.Event().wait()
        yield b"" if file.path == "f1" else b"x"

    with pytest.raises(ValueError, match="f1 is not the 1 bytes"):
        await _collect(packed([entry(f"f{i}") for i in range(6)], bounded(read, slots)))
    stuck = asyncio.create_task(
        _collect(packed([entry(f"g{i}") for i in range(6)], bounded(read, slots)))
    )
    await held.wait()
    stuck.cancel()
    with pytest.raises(asyncio.CancelledError):
        await stuck
    assert slots._value == 3
    async with asyncio.timeout(1):
        for _ in range(3):
            await slots.acquire()


def test_many_sibling_folders_are_found_in_linear_time() -> None:
    """Ten times the folders costs about ten times the time; the old scan cost 100."""
    import time

    def best(count: int) -> float:
        """The fastest of three scans of *count* sibling tasks."""
        entries = [
            item
            for index in range(count)
            for item in (
                entry(f"evals/t{index}", "tree"),
                entry(f"evals/t{index}/task.toml"),
            )
        ]
        times = []
        for _ in range(3):
            started = time.perf_counter()
            assert len(task_folders(entries, "evals")) == count
            times.append(time.perf_counter() - started)
        return min(times)

    assert best(20_000) / best(2_000) < 40


DIGEST = "sha256:" + "b" * 64


def test_a_pointer_names_a_manifest_by_sha256_and_nothing_else() -> None:
    """A pointer holds a sha256 digest and an optional prefix; anything else fails."""
    pointer = repo_tasks.parse_pointer(
        "p.cas.toml", f'manifest = "{DIGEST}"\n'.encode()
    )
    assert (pointer.manifest, pointer.prefix) == (DIGEST, "")
    for body in (
        'manifest = "sha1:abc"\n',
        f'manifest = "{DIGEST}"\nextra = 1\n',
        "not toml [",
    ):
        with pytest.raises(
            ValueError, match="p.cas.toml is not a content-store pointer"
        ):
            repo_tasks.parse_pointer("p.cas.toml", body.encode())


def test_a_pointer_lists_the_files_under_its_prefix_in_its_own_folder() -> None:
    """Files under the prefix land in the folder the pointer's name gives, keeping the
    executable bit; a sibling folder sharing the prefix's letters stays out."""
    entries = [
        LayerEntry("s/inputs", directory=True),
        LayerEntry("s/inputs/run.json", "sha256:" + "1" * 64, 10, mode=0o644),
        LayerEntry("s/inputs/bin/go", "sha256:" + "2" * 64, 5, mode=0o755),
        LayerEntry("s/inputs2/other.json", "sha256:" + "3" * 64, 3, mode=0o644),
        LayerEntry("s/SKILL.md", "sha256:" + "4" * 64, 7, mode=0o644),
    ]
    pointer = repo_tasks.StorePointer(manifest=DIGEST, prefix="s/inputs")
    found = repo_tasks.pointed_files("environment/inputs.cas.toml", pointer, entries)
    assert [(e.path, e.mode, e.sha, e.size) for e in found] == [
        ("environment/inputs/run.json", "100644", "sha256:" + "1" * 64, 10),
        ("environment/inputs/bin/go", "100755", "sha256:" + "2" * 64, 5),
    ]


def test_a_pointer_whose_prefix_holds_nothing_is_refused() -> None:
    """A prefix naming no file is a mistake, not an empty folder."""
    pointer = repo_tasks.StorePointer(manifest=DIGEST, prefix="missing/")
    with pytest.raises(ValueError, match="holds no file under 'missing/'"):
        repo_tasks.pointed_files("x.cas.toml", pointer, [LayerEntry("a", DIGEST, 1)])


def test_a_pointer_with_no_name_is_refused() -> None:
    """Review (eval cases): a pointer named just `.cas.toml` would put its files at the
    folder's root path with a leading slash, so it names no folder and is refused."""
    pointer = repo_tasks.StorePointer(manifest=DIGEST)
    entries = [LayerEntry("run.json", DIGEST, 1)]
    for path in (".cas.toml", "environment/.cas.toml"):
        with pytest.raises(ValueError, match="names no folder"):
            repo_tasks.pointed_files(path, pointer, entries)
