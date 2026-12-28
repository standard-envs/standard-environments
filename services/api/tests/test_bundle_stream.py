"""SN-U5: a `.tar.gz` upload is stored as it streams, refusing what it cannot store."""

from __future__ import annotations

import ast
import asyncio
import gzip
import io
import os
import queue
import tarfile
import threading
import tracemalloc
from collections.abc import Iterable, Iterator
from pathlib import Path

import pytest

from ge_api.services import bundle_stream
from ge_api.services.bundle_stream import UploadRefused, store_streamed_bundle
from ge_api.testing import write_bundle
from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.layer_manifest import LayerEntry, digest_bytes

MIB = 1024 * 1024


async def _chunks(data: bytes, size: int = 64 * 1024):
    """*data* in request-body-sized chunks."""
    for start in range(0, len(data), size):
        yield data[start : start + size]


async def _file_chunks(path: Path, size: int = MIB):
    """The file at *path* in chunks."""
    with path.open("rb") as handle:
        while chunk := handle.read(size):
            yield chunk


def _archive(build) -> bytes:
    """A tar.gz written by *build*."""
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w:gz") as tar:
        build(tar)
    return raw.getvalue()


def _add_bytes(tar: tarfile.TarFile, name: str, data: bytes) -> None:
    """Add *data* to *tar* as the regular file *name*."""
    info = tarfile.TarInfo(name)
    info.size = len(data)
    tar.addfile(info, io.BytesIO(data))


async def test_a_hard_link_member_is_refused_by_name(tmp_path) -> None:
    """A hard link member is refused by name."""

    def build(tar: tarfile.TarFile) -> None:
        """A task.toml and a hard link to it."""
        _add_bytes(tar, "task.toml", b'[task]\nname = "a/b"\n')
        link = tarfile.TarInfo("tests/alias.sh")
        link.type = tarfile.LNKTYPE
        link.linkname = "task.toml"
        tar.addfile(link)

    with pytest.raises(UploadRefused, match="tests/alias.sh"):
        await store_streamed_bundle(
            LocalFileStorage(tmp_path / "cas"), _chunks(_archive(build))
        )


@pytest.mark.parametrize("name", ["/etc/passwd", "../escape.txt", "a/../../b"])
async def test_a_member_outside_the_bundle_is_refused(tmp_path, name) -> None:
    """A member outside the bundle is refused."""

    def build(tar: tarfile.TarFile) -> None:
        """A task.toml and one member named *name*."""
        _add_bytes(tar, "task.toml", b'[task]\nname = "a/b"\n')
        _add_bytes(tar, name, b"x")

    with pytest.raises(UploadRefused, match="unsafe path"):
        await store_streamed_bundle(
            LocalFileStorage(tmp_path / "cas"), _chunks(_archive(build))
        )


async def test_an_upload_past_the_unpacked_cap_stops_before_storing_it(
    tmp_path,
) -> None:
    """An upload past the unpacked cap stops before storing it."""

    def build(tar: tarfile.TarFile) -> None:
        """A task.toml and a 3 MiB file."""
        _add_bytes(tar, "task.toml", b'[task]\nname = "a/b"\n')
        _add_bytes(tar, "environment/big.bin", b"\0" * (3 * MIB))

    storage = LocalFileStorage(tmp_path / "cas")
    with pytest.raises(UploadRefused, match="unpacks past"):
        await store_streamed_bundle(
            storage, _chunks(_archive(build)), max_unpacked=2 * MIB
        )
    stored = [digest async for digest in storage.iter_digests()]
    assert len(stored) == 1  # task.toml only; the over-cap member never landed


async def test_a_large_world_streams_in_bounded_memory(tmp_path) -> None:
    """A large world streams in bounded memory."""
    root = write_bundle(tmp_path / "t", name="apex-agents/big")
    world = root / "environment/filesystem/meeting.mp4"
    world.parent.mkdir(parents=True)
    with world.open("wb") as handle:
        for _ in range(40):
            handle.write(os.urandom(MIB))
    archive = tmp_path / "bundle.tar.gz"
    # Random bytes do not compress: stored gzip blocks keep the archive 40 MiB and the
    # stream still inflates it, without the compressor's second of work.
    with tarfile.open(archive, mode="w:gz", compresslevel=0) as tar:
        tar.add(root, arcname=".")
    storage = LocalFileStorage(tmp_path / "cas")
    expected = await LocalFileStorage(tmp_path / "expected").put_dir_layered(root)

    tracemalloc.start()
    try:
        streamed = await store_streamed_bundle(storage, _file_chunks(archive))
        _current, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert streamed.manifest.digest == expected.digest
    assert peak < 24 * MIB


async def test_uploads_filling_the_default_thread_pool_still_finish(tmp_path) -> None:
    """The archive readers do not sit on the threads storage needs: with a
    two-thread default pool, two concurrent uploads both complete."""
    import asyncio
    from concurrent.futures import ThreadPoolExecutor

    from ge_api.services.bundles import archive_dir

    body = archive_dir(write_bundle(tmp_path / "bundle"))
    storage = LocalFileStorage(tmp_path / "cas")
    loop = asyncio.get_running_loop()
    pool = ThreadPoolExecutor(max_workers=2)
    loop.set_default_executor(pool)
    try:
        uploads = [store_streamed_bundle(storage, _chunks(body)) for _ in range(2)]
        stored = await asyncio.wait_for(asyncio.gather(*uploads), timeout=20)
    finally:
        pool.shutdown(wait=False, cancel_futures=True)

    assert stored[0].manifest.digest == stored[1].manifest.digest


async def test_an_upload_holding_a_shared_source_finishes_beside_many_waiting_on_it(
    tmp_path,
) -> None:
    """Every upload finishes when many wait on a source one upload holds: that upload
    gets a reader to drain into, however many wait (2026-10-29 imports)."""
    from ge_api.services.bundles import archive_dir

    body = archive_dir(write_bundle(tmp_path / "bundle"))
    storage = LocalFileStorage(tmp_path / "cas")
    # One GitHub read slot stands in for the import worker's shared read slots.
    source = asyncio.Semaphore(1)
    gate, holding, all_parked = asyncio.Event(), asyncio.Event(), asyncio.Event()
    parked: list[bool] = []
    waiting = 32

    async def waiter():
        """Part of the archive, then the rest once the gate opens and the source is
        free."""
        yield body[:512]
        parked.append(True)
        if len(parked) == waiting:
            all_parked.set()
        await gate.wait()
        async with source:
            async for chunk in _chunks(body[512:], size=64):
                yield chunk

    async def holder():
        """The whole archive in chunks too many to queue, read holding the source."""
        async with source:
            holding.set()
            async for chunk in _chunks(body, size=64):
                yield chunk

    waiters = [
        asyncio.ensure_future(store_streamed_bundle(storage, waiter()))
        for _ in range(waiting)
    ]
    await asyncio.wait_for(all_parked.wait(), timeout=20)
    held = asyncio.ensure_future(store_streamed_bundle(storage, holder()))
    await asyncio.wait_for(holding.wait(), timeout=20)
    gate.set()
    uploads = [held, *waiters]
    _, stuck = await asyncio.wait(uploads, timeout=20)
    for upload in stuck:
        upload.cancel()
    # One cancel each, awaited whole, so a stuck run ends its reader threads.
    await asyncio.gather(*uploads, return_exceptions=True)

    assert not stuck, f"{len(stuck)} of {len(uploads)} uploads never finished"
    assert {upload.result().manifest.digest for upload in uploads} == {
        held.result().manifest.digest
    }


async def test_a_storage_failure_is_not_reported_as_a_bad_archive(tmp_path) -> None:
    """Review (layer 2): a store that fails mid-upload surfaces its own error, not
    a 422 telling the contributor their archive is unreadable."""
    from ge_api.services.bundles import archive_dir

    class FailingStore(LocalFileStorage):
        """A store whose every write fails like a full disk."""

        async def put_bytes(self, data, content_type=None):  # type: ignore[override]
            """Fail as the disk would."""
            raise OSError(28, "No space left on device")

    body = archive_dir(write_bundle(tmp_path / "bundle"))

    with pytest.raises(OSError, match="No space left") as raised:
        await store_streamed_bundle(FailingStore(tmp_path / "cas"), _chunks(body))
    assert not isinstance(raised.value, UploadRefused)


async def test_a_truncated_archive_is_still_refused_as_unreadable(tmp_path) -> None:
    """A gzip stream cut short is the contributor's archive, so it stays a refusal."""
    from ge_api.services.bundles import archive_dir

    body = archive_dir(write_bundle(tmp_path / "bundle"))

    with pytest.raises(UploadRefused, match="readable"):
        await store_streamed_bundle(
            LocalFileStorage(tmp_path / "cas"), _chunks(body[: len(body) // 2])
        )


@pytest.mark.parametrize("junk", [b"\xff", b"\0"])
async def test_bytes_sent_after_the_gzip_ends_are_not_read(tmp_path, junk) -> None:
    """A gzip that ends inside a member is refused there: what follows it could be any
    amount, and nothing limits an upload's packed size."""
    member = tarfile.TarInfo("t/big.bin")
    member.size = 1024 * MIB
    sent = 0

    async def body():
        """A gzip holding one member's header alone, then 40 MiB that is not gzip."""
        nonlocal sent
        yield gzip.compress(member.tobuf())
        for _ in range(40):
            sent += 1
            yield junk * MIB

    with pytest.raises(UploadRefused, match="readable"):
        await store_streamed_bundle(LocalFileStorage(tmp_path / "cas"), body())
    assert sent < 10


async def test_a_body_the_reader_stops_on_is_closed_before_the_refusal(
    tmp_path,
) -> None:
    """When the reader fails early the body is closed then, so a source holding
    connections (an import's reads opened ahead) releases them before the error."""
    closed: list[bool] = []

    async def body():
        """Bytes that are not gzip, then more chunks the reader never wants."""
        try:
            yield b"not a gzip stream" * 64
            for _ in range(1000):
                await asyncio.sleep(0.001)
                yield b"x" * 1024
        finally:
            closed.append(True)

    stream = body()
    with pytest.raises(UploadRefused, match="readable"):
        await store_streamed_bundle(LocalFileStorage(tmp_path / "cas"), stream)
    assert closed == [True]


async def test_an_upload_past_the_entry_cap_is_refused_as_it_streams(tmp_path) -> None:
    """Review (layer 2): a flood of empty members is refused at the cap rather than
    stored one object at a time."""

    def build(tar: tarfile.TarFile) -> None:
        """A task.toml and thirty empty files."""
        _add_bytes(tar, "task.toml", b'[task]\nname = "a/b"\n')
        for index in range(30):
            _add_bytes(tar, f"empty/{index}.txt", b"")

    with pytest.raises(UploadRefused, match="10 entries"):
        await store_streamed_bundle(
            LocalFileStorage(tmp_path / "cas"), _chunks(_archive(build)), max_entries=10
        )


async def test_repeated_member_names_count_toward_the_entry_cap(tmp_path) -> None:
    """Review (Codex, PR 783): one path repeated thirty times is thirty members to
    store, so it is refused at the cap rather than overwriting one slot each time."""

    def build(tar: tarfile.TarFile) -> None:
        """A task.toml written thirty times over."""
        for _ in range(30):
            _add_bytes(tar, "task.toml", b"")

    with pytest.raises(UploadRefused, match="10 entries"):
        await store_streamed_bundle(
            LocalFileStorage(tmp_path / "cas"), _chunks(_archive(build)), max_entries=10
        )


async def test_root_members_count_toward_the_entry_cap(tmp_path) -> None:
    """Review (Codex, PR 783): a member named `.` is still one to parse, so thirty
    of them reach the cap instead of passing it uncounted."""

    def build(tar: tarfile.TarFile) -> None:
        """Thirty archive-root directories, then a task.toml."""
        for _ in range(30):
            info = tarfile.TarInfo(".")
            info.type = tarfile.DIRTYPE
            tar.addfile(info)
        _add_bytes(tar, "task.toml", b"")

    with pytest.raises(UploadRefused, match="10 entries"):
        await store_streamed_bundle(
            LocalFileStorage(tmp_path / "cas"), _chunks(_archive(build)), max_entries=10
        )


async def test_an_oversized_tar_header_is_refused_before_it_is_read(tmp_path) -> None:
    """Security review (Codex, PR 783): tarfile reads a PAX header whole into memory,
    so one declaring more than the header cap is refused by its size."""

    def build(tar: tarfile.TarFile) -> None:
        """A task.toml carrying a 2 MiB PAX comment."""
        info = tarfile.TarInfo("task.toml")
        info.pax_headers = {"comment": "x" * (2 * MIB)}
        tar.addfile(info, io.BytesIO(b""))

    with pytest.raises(UploadRefused, match="header"):
        await store_streamed_bundle(
            LocalFileStorage(tmp_path / "cas"), _chunks(_archive(build))
        )


async def test_a_tree_past_the_reader_entry_limit_is_refused(
    tmp_path, monkeypatch
) -> None:
    """Review (Codex, PR 783): parent directories are filled in, so a tree can list
    more entries than it has members; one the reader cannot list is refused."""
    monkeypatch.setattr(bundle_stream, "MAX_TREE_ENTRIES", 5)

    def build(tar: tarfile.TarFile) -> None:
        """Two files whose parents bring the tree to six entries."""
        _add_bytes(tar, "task.toml", b"")
        _add_bytes(tar, "a/b/c/d/e.txt", b"")

    with pytest.raises(UploadRefused, match="5 entries"):
        await store_streamed_bundle(
            LocalFileStorage(tmp_path / "cas"), _chunks(_archive(build))
        )


def _pax_record(key: str, value: str) -> bytes:
    """One PAX record, whose length prefix counts itself."""
    body = f" {key}={value}\n".encode()
    length = len(body) + 1
    while len(str(length).encode()) + len(body) != length:
        length += 1
    return str(length).encode() + body


async def test_extended_headers_are_capped_together(tmp_path) -> None:
    """Security review (2026-10-08): tarfile keeps global PAX headers for the whole
    stream, so three 600 KiB ones are refused together, not passed one by one."""

    def build(tar: tarfile.TarFile) -> None:
        """Three global headers with distinct keys, then a task.toml."""
        for at in range(3):
            data = _pax_record(f"comment.{at}", "x" * (600 * 1024))
            info = tarfile.TarInfo(f"pax_global_header_{at}")
            info.type = tarfile.XGLTYPE
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
        _add_bytes(tar, "task.toml", b"")

    with pytest.raises(UploadRefused, match="header"):
        await store_streamed_bundle(
            LocalFileStorage(tmp_path / "cas"), _chunks(_archive(build))
        )


async def test_per_member_headers_count_toward_the_unpacked_cap(tmp_path) -> None:
    """Each header resets the per-member cap, so headers before empty members are
    charged as unpacked bytes, or such an upload would decode gigabytes free."""

    def build(tar: tarfile.TarFile) -> None:
        """A task.toml, then empty files each behind a 900 KiB PAX comment."""
        _add_bytes(tar, "task.toml", b"")
        for at in range(4):
            info = tarfile.TarInfo(f"environment/empty{at}")
            info.pax_headers = {"comment": "x" * (900 * 1024)}
            tar.addfile(info, io.BytesIO(b""))

    with pytest.raises(UploadRefused, match="unpacks past"):
        await store_streamed_bundle(
            LocalFileStorage(tmp_path / "cas"),
            _chunks(_archive(build)),
            max_unpacked=2 * MIB,
        )


async def test_header_bytes_are_charged_but_not_reported_as_size(tmp_path) -> None:
    """The same files report the same size whatever headers their tar carries; the
    headers count only against the unpacked limit."""

    def build(comment: str):
        """A task.toml and one file, the file behind a PAX *comment* if any."""

        def add(tar: tarfile.TarFile) -> None:
            """Write the two members."""
            _add_bytes(tar, "task.toml", b"")
            info = tarfile.TarInfo("environment/data.txt")
            info.size = 5
            if comment:
                info.pax_headers = {"comment": comment}
            tar.addfile(info, io.BytesIO(b"hello"))

        return add

    storage = LocalFileStorage(tmp_path / "cas")
    plain = await store_streamed_bundle(storage, _chunks(_archive(build(""))))
    headed = await store_streamed_bundle(storage, _chunks(_archive(build("x" * 4096))))

    assert plain.unpacked_bytes == headed.unpacked_bytes == 5


async def test_a_member_path_past_the_cap_is_refused_as_it_arrives(tmp_path) -> None:
    """Review (Gitar, PR 783): parents of a very long path cost memory with the square
    of its length, so a path past the cap is refused before any parent is built."""

    def build(tar: tarfile.TarFile) -> None:
        """A task.toml, then a file 2,500 folders deep."""
        _add_bytes(tar, "task.toml", b"")
        _add_bytes(tar, "a/" * 2500 + "f.txt", b"")

    with pytest.raises(UploadRefused, match="too long"):
        await store_streamed_bundle(
            LocalFileStorage(tmp_path / "cas"), _chunks(_archive(build))
        )


async def test_a_member_name_that_is_not_utf8_is_refused(tmp_path) -> None:
    """Review (Gitar, PR 783): tarfile decodes a bad byte to a lone surrogate, which
    must be refused as an upload fault, not raise while the path is measured."""
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w:gz", format=tarfile.GNU_FORMAT) as tar:
        _add_bytes(tar, "task.toml", b"")
        _add_bytes(tar, b"caf\xe9.txt".decode("utf-8", "surrogateescape"), b"x")

    with pytest.raises(UploadRefused, match="UTF-8"):
        await store_streamed_bundle(
            LocalFileStorage(tmp_path / "cas"), _chunks(raw.getvalue())
        )


async def test_a_root_member_with_a_payload_is_refused(tmp_path) -> None:
    """Review (Codex, PR 783): a regular file named `.` was skipped before its size
    was charged, so its payload decompressed outside the unpacked cap."""

    def build(tar: tarfile.TarFile) -> None:
        """A regular `.` carrying 2 MiB, then a task.toml."""
        info = tarfile.TarInfo(".")
        info.size = 2 * MIB
        tar.addfile(info, io.BytesIO(b"\0" * (2 * MIB)))
        _add_bytes(tar, "task.toml", b"")

    with pytest.raises(UploadRefused, match="archive root"):
        await store_streamed_bundle(
            LocalFileStorage(tmp_path / "cas"),
            _chunks(_archive(build)),
            max_unpacked=MIB,
        )


async def test_without_an_entry_file_the_tree_is_kept_as_uploaded(tmp_path) -> None:
    """Skill overlays (2026-10-08): their top level is the skill folders, so a lone
    folder is kept, not stripped as a bundle root would be."""

    def build(tar: tarfile.TarFile) -> None:
        """One skill folder with two files."""
        _add_bytes(tar, "review-security/SKILL.md", b"# Security\n")
        _add_bytes(tar, "review-security/references/owasp.md", b"# OWASP\n")

    streamed = await store_streamed_bundle(
        LocalFileStorage(tmp_path / "cas"), _chunks(_archive(build)), entry_file=None
    )

    assert [entry.path for entry in streamed.entries] == [
        "review-security",
        "review-security/SKILL.md",
        "review-security/references",
        "review-security/references/owasp.md",
    ]


#: The source folder holding the `ge_api` package.
_SOURCE = Path(bundle_stream.__file__).parents[2]


def _module_path(name: str) -> Path | None:
    """The file `ge_api` module *name* runs from, or None when it is not one."""
    base = _SOURCE.joinpath(*name.split("."))
    for path in (base.with_suffix(".py"), base / "__init__.py"):
        if path.is_file():
            return path
    return None


def _runs_at_import(nodes: Iterable[ast.AST]) -> Iterator[ast.AST]:
    """Each of *nodes* and every node inside it that runs when its module is imported:
    all blocks but a function body and the `TYPE_CHECKING` branch of an `if`."""
    for node in nodes:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        yield node
        if isinstance(node, ast.If) and ast.unparse(node.test) in {
            "TYPE_CHECKING",
            "typing.TYPE_CHECKING",
        }:
            yield from _runs_at_import(node.orelse)
        else:
            yield from _runs_at_import(ast.iter_child_nodes(node))


def _imported_by(name: str) -> set[str]:
    """Every `ge_api` module importing *name* loads, read from source: the imports each
    module and its packages run at import, followed through."""
    seen: set[str] = set()
    pending = [name]
    while pending:
        current = pending.pop()
        parts = current.split(".")
        for size in range(1, len(parts) + 1):
            module = ".".join(parts[:size])
            path = _module_path(module)
            if module in seen or path is None:
                continue
            seen.add(module)
            package = (
                module if path.name == "__init__.py" else module.rpartition(".")[0]
            )
            for node in _runs_at_import(ast.parse(path.read_text()).body):
                if isinstance(node, ast.Import):
                    pending += [alias.name for alias in node.names]
                elif isinstance(node, ast.ImportFrom):
                    anchor = package.split(".")[
                        : len(package.split(".")) - node.level + 1
                    ]
                    base = ".".join(anchor) if node.level else ""
                    source = ".".join(filter(None, [base, node.module or ""]))
                    pending.append(source)
                    pending += [f"{source}.{alias.name}" for alias in node.names]
    return seen


def test_the_upload_stream_does_not_load_authoring() -> None:
    """Authoring calls the upload credential check, so the stream it rests on must not
    depend back on authoring; its import graph, read from source, never reaches it."""
    loaded = _imported_by("ge_api.services.upload_secrets")

    assert {"ge_api.services.upload_secrets", "ge_api.services.bundle_stream"} <= loaded
    assert "ge_api.services.authoring" not in loaded


class _SlowStore(LocalFileStorage):
    """A store whose small writes take a while, counting how many run at once."""

    running = 0
    most = 0

    async def put_bytes(self, data, content_type=None):  # type: ignore[override]
        """Store *data* after a pause, as a bucket's round trip would."""
        type(self).running += 1
        type(self).most = max(type(self).most, type(self).running)
        try:
            # Later members finish first, so the order entries land in is tested.
            await asyncio.sleep(0.05 if data.startswith(b"first") else 0.01)
            return await super().put_bytes(data, content_type=content_type)
        finally:
            type(self).running -= 1


async def test_small_member_writes_overlap(tmp_path) -> None:
    """A folder of many small files is not stored one bucket round trip at a time
    (a 6,907-file eval case took 504 s that way and timed out its import)."""

    class GatedStore(LocalFileStorage):
        """A store whose writes wait until the window is full, so the test does not
        depend on how fast the runner schedules them."""

        running = most = 0
        full = asyncio.Event()

        async def put_bytes(self, data, content_type=None):  # type: ignore[override]
            """Store *data* once the window is full, or after 5 s."""
            cls = type(self)
            cls.running += 1
            cls.most = max(cls.most, cls.running)
            if cls.running >= bundle_stream.SMALL_PUTS_IN_FLIGHT:
                cls.full.set()
            try:
                try:
                    await asyncio.wait_for(cls.full.wait(), timeout=5)
                except TimeoutError:
                    cls.full.set()  # A window that never fills waits once.
                return await super().put_bytes(data, content_type=content_type)
            finally:
                cls.running -= 1

    def build(tar: tarfile.TarFile) -> None:
        """A task.toml and forty small files."""
        _add_bytes(tar, "task.toml", b'[task]\nname = "a/b"\n')
        for n in range(40):
            _add_bytes(tar, f"inputs/{n}.json", f"{n}".encode())

    stored = await store_streamed_bundle(
        GatedStore(tmp_path / "cas"), _chunks(_archive(build))
    )

    assert GatedStore.most == bundle_stream.SMALL_PUTS_IN_FLIGHT
    assert len([e for e in stored.entries if not e.directory]) == 41


async def test_a_repeated_path_keeps_its_last_member_when_writes_overlap(
    tmp_path,
) -> None:
    """The first copy of a path is written slower than the last; the entry is still
    the last member's, as a tar extraction would leave it."""
    _SlowStore.running = _SlowStore.most = 0

    def build(tar: tarfile.TarFile) -> None:
        """A task.toml and one path written twice."""
        _add_bytes(tar, "task.toml", b'[task]\nname = "a/b"\n')
        _add_bytes(tar, "notes.md", b"first copy")
        _add_bytes(tar, "notes.md", b"last copy")

    storage = _SlowStore(tmp_path / "cas")
    stored = await store_streamed_bundle(storage, _chunks(_archive(build)))

    notes = next(e for e in stored.entries if e.path == "notes.md")
    assert await storage.get_bytes(notes.digest) == b"last copy"


async def test_a_folder_after_a_file_of_its_name_still_wins_when_writes_overlap(
    tmp_path,
) -> None:
    """A file and then a folder at one path leave the folder, as before writes
    overlapped, though the file's write is still running when the folder arrives."""

    def build(tar: tarfile.TarFile) -> None:
        """A task.toml, a file `extra`, then a folder `extra`."""
        _add_bytes(tar, "task.toml", b'[task]\nname = "a/b"\n')
        _add_bytes(tar, "extra", b"first copy")
        folder = tarfile.TarInfo("extra")
        folder.type = tarfile.DIRTYPE
        tar.addfile(folder)

    stored = await store_streamed_bundle(
        _SlowStore(tmp_path / "cas"), _chunks(_archive(build))
    )

    assert next(e for e in stored.entries if e.path == "extra").directory


async def test_a_large_member_after_a_pending_small_one_of_its_path_wins(
    tmp_path,
) -> None:
    """A small file and then a large one at one path leave the large one, though
    the small one's write is still running when the large one arrives."""
    large = b"L" * (bundle_stream.SMALL_OBJECT_BYTES + 1)

    def build(tar: tarfile.TarFile) -> None:
        """A task.toml, a small `data.bin`, then a large `data.bin`."""
        _add_bytes(tar, "task.toml", b'[task]\nname = "a/b"\n')
        _add_bytes(tar, "data.bin", b"first copy")
        _add_bytes(tar, "data.bin", large)

    stored = await store_streamed_bundle(
        _SlowStore(tmp_path / "cas"), _chunks(_archive(build))
    )

    assert next(e for e in stored.entries if e.path == "data.bin").size == len(large)


async def test_a_pending_write_failure_is_not_hidden_by_a_later_refusal(
    tmp_path,
) -> None:
    """A write still running when a later member is refused reports its own
    storage error, which an import retries, not the refusal it would stop on."""

    class OutageStore(LocalFileStorage):
        """A store whose writes fail like a bucket outage, after a round trip."""

        async def put_bytes(self, data, content_type=None):  # type: ignore[override]
            """Fail as an unreachable bucket would."""
            await asyncio.sleep(0.05)
            raise ConnectionError("bucket unreachable")

    def build(tar: tarfile.TarFile) -> None:
        """A task.toml, then a symlink the reader refuses."""
        _add_bytes(tar, "task.toml", b'[task]\nname = "a/b"\n')
        link = tarfile.TarInfo("tests/alias.sh")
        link.type = tarfile.SYMTYPE
        link.linkname = "task.toml"
        tar.addfile(link)

    with pytest.raises(ConnectionError, match="bucket unreachable"):
        await store_streamed_bundle(
            OutageStore(tmp_path / "cas"), _chunks(_archive(build))
        )


def _listed_files() -> dict[str, tuple[bytes, int]]:
    """A small task's files and modes, an executable script among them."""
    return {
        "task.toml": (b'[task]\nname = "a/b"\n', 0o644),
        "instruction.md": (b"Do the thing.\n", 0o644),
        "environment/Dockerfile": (b"FROM python:3.12-slim\n", 0o644),
        "tests/test.sh": (b"#!/bin/sh\nexit 0\n", 0o755),
    }


async def test_a_listed_bundle_writes_the_streamed_manifest(tmp_path) -> None:
    """Files already stored by digest give the very manifest streaming them would, so
    an import that reuses stored files makes the same version."""
    files = _listed_files()

    def build(tar: tarfile.TarFile) -> None:
        """Every file at its mode."""
        for name, (data, mode) in files.items():
            info = tarfile.TarInfo(name)
            info.size, info.mode = len(data), mode
            tar.addfile(info, io.BytesIO(data))

    streamed = await store_streamed_bundle(
        LocalFileStorage(tmp_path / "streamed"), _chunks(_archive(build))
    )
    storage = LocalFileStorage(tmp_path / "listed")
    entries = [
        LayerEntry(name, (await storage.put_bytes(data)).digest, len(data), mode=mode)
        for name, (data, mode) in files.items()
    ]

    listed = await bundle_stream.store_listed_bundle(storage, entries)

    assert listed.manifest.digest == streamed.manifest.digest
    assert listed.entries == streamed.entries
    assert listed.unpacked_bytes == streamed.unpacked_bytes


@pytest.mark.parametrize(
    ("extra", "limits", "refusal"),
    [
        ({"../escape.txt": 1}, {}, "unsafe path"),
        ({"a/" * 2500 + "f.txt": 1}, {}, "too long"),
        ({"x.txt": 1, "y.txt": 1}, {"max_entries": 5}, "5 entries"),
        ({"big.bin": 64}, {"max_unpacked": 100}, "unpacks past"),
    ],
)
async def test_a_listed_bundle_meets_the_streamed_limits(
    tmp_path, extra, limits, refusal
) -> None:
    """A bundle built from stored files is refused by the same limits, in the same
    words, as one streamed in: unsafe and long paths, the entry and unpacked caps."""
    files = {name: data for name, (data, _) in _listed_files().items()}
    files |= {name: b"x" * size for name, size in extra.items()}
    entries = [
        LayerEntry(name, digest_bytes(data), len(data), mode=0o644)
        for name, data in files.items()
    ]

    with pytest.raises(UploadRefused, match=refusal):
        await bundle_stream.store_listed_bundle(
            LocalFileStorage(tmp_path / "cas"), entries, **limits
        )


async def test_a_listed_bundle_without_its_entry_file_is_refused(tmp_path) -> None:
    """A listed bundle with no root task.toml is refused, as a streamed one is."""
    entries = [LayerEntry("notes.txt", digest_bytes(b"n"), 1, mode=0o644)]

    with pytest.raises(UploadRefused, match="no task.toml at its root"):
        await bundle_stream.store_listed_bundle(
            LocalFileStorage(tmp_path / "cas"), entries
        )


def _task_only(tar: tarfile.TarFile) -> None:
    """A bundle holding only its task.toml."""
    _add_bytes(tar, "task.toml", b'[task]\nname = "a/b"\n')


async def test_stored_files_join_the_bundle_by_digest(tmp_path) -> None:
    """A file already stored is listed under its path with its digest and mode, its
    folders added, and nothing is written for it again."""
    from ge_core.layer_manifest import EXECUTABLE_MODE, LayerEntry

    storage = LocalFileStorage(tmp_path / "cas")
    kept = await storage.put_bytes(b"run inputs")
    before = {digest async for digest in storage.iter_digests()}

    streamed = await store_streamed_bundle(
        storage,
        _chunks(_archive(_task_only)),
        stored=[LayerEntry("environment/inputs/run.sh", kept.digest, 10, mode=0o755)],
    )

    entries = {entry.path: entry for entry in streamed.entries}
    assert entries["environment/inputs/run.sh"] == LayerEntry(
        "environment/inputs/run.sh", kept.digest, 10, mode=EXECUTABLE_MODE
    )
    assert entries["environment/inputs"].directory
    assert streamed.unpacked_bytes == len(b'[task]\nname = "a/b"\n') + 10
    after = {digest async for digest in storage.iter_digests()}
    # Only the streamed task.toml and the new manifest were written.
    assert len(after - before) == 2


@pytest.mark.parametrize(
    ("stored", "limits", "refusal"),
    [
        (
            [("environment/a.bin", 3 * MIB)],
            {"max_unpacked": 2 * MIB},
            "unpacks past",
        ),
        (
            [(f"environment/{n}.bin", 1) for n in range(10)],
            {"max_entries": 10},
            "more than 10 entries",
        ),
        ([("../escape.bin", 1)], {}, "unsafe path"),
    ],
    ids=["size", "entries", "path"],
)
async def test_stored_files_meet_the_limits_streamed_ones_do(
    tmp_path, stored, limits, refusal
) -> None:
    """Joining by digest skips the bytes, not the size, entry or path rules."""
    from ge_core.layer_manifest import LayerEntry

    storage = LocalFileStorage(tmp_path / "cas")
    digest = (await storage.put_bytes(b"x")).digest
    with pytest.raises(UploadRefused, match=refusal):
        await store_streamed_bundle(
            storage,
            _chunks(_archive(_task_only)),
            stored=[LayerEntry(path, digest, size) for path, size in stored],
            **limits,
        )


@pytest.mark.parametrize("quiet_seconds", [0.02, 0.04, 0.06])
async def test_a_full_upload_queue_waits_without_rechecking(
    monkeypatch, quiet_seconds: float
) -> None:
    """A stalled storage reader causes one full-queue check until it consumes data."""
    full, release, observed = asyncio.Event(), asyncio.Event(), asyncio.Event()
    checks = 0
    queue_type = queue.Queue

    class Measured(queue_type):
        """Count rejected writes while the storage reader is held."""

        def put_nowait(self, item: object) -> None:
            """Record the full queue without changing its capacity behavior."""
            nonlocal checks
            try:
                super().put_nowait(item)
            except queue.Full:
                checks += 1
                full.set()
                raise

    async def body():
        """Fill the queue and leave another chunk waiting for capacity."""
        for _ in range(bundle_stream._QUEUE_CHUNKS + 1):
            yield b"abc"

    async def store(reader: io.BufferedReader) -> bytes:
        """Hold the reader until the quiet observation finishes."""
        await release.wait()
        return await asyncio.to_thread(reader.read)

    monkeypatch.setattr(queue, "Queue", Measured)
    call = asyncio.create_task(bundle_stream.stream_into(store, body()))
    try:
        await asyncio.wait_for(full.wait(), 1)
        asyncio.get_running_loop().call_later(quiet_seconds, observed.set)
        await observed.wait()
        idle_checks = checks
    finally:
        release.set()
        result = await asyncio.wait_for(call, 1)
    assert result == b"abc" * (bundle_stream._QUEUE_CHUNKS + 1)
    assert idle_checks == 1


@pytest.mark.parametrize("failed", [False, True])
async def test_a_full_upload_queue_wakes_when_the_consumer_stops(
    failed: bool,
) -> None:
    """A store ending without a dequeue releases the blocked producer."""
    release = asyncio.Event()

    async def body():
        """Fill the queue before allowing the consumer to finish."""
        for _ in range(bundle_stream._QUEUE_CHUNKS):
            yield b"abc"
        release.set()
        yield b"def"

    async def store(reader: io.BufferedReader) -> bytes:
        """End without consuming the queued data."""
        await release.wait()
        if failed:
            raise RuntimeError("store failed")
        return b"stored"

    call = bundle_stream.stream_into(store, body())
    if failed:
        with pytest.raises(RuntimeError, match="store failed"):
            await asyncio.wait_for(call, 1)
    else:
        assert await asyncio.wait_for(call, 1) == b"stored"


async def test_a_cancel_after_the_last_chunk_leaves_once_the_store_has_finished() -> (
    None
):
    """Review (PR 1288): a cancel arriving once every chunk is queued waits for the
    store's thread, as a cancel mid-body does, so no upload outlives the call."""
    read, release, finished = threading.Event(), threading.Event(), threading.Event()

    def blocking(reader: io.BufferedReader) -> bytes:
        """Read to the end, then hold until released, as a slow final upload does."""
        data = reader.read()
        read.set()
        release.wait(5)
        finished.set()
        return data

    async def body():
        """One chunk, then the end."""
        yield b"abc"

    async def store(reader: io.BufferedReader) -> bytes:
        """The upload, on a thread a cancel cannot stop."""
        return await asyncio.to_thread(blocking, reader)

    call = asyncio.ensure_future(bundle_stream.stream_into(store, body()))
    try:
        while not read.is_set():
            await asyncio.sleep(0.005)
        call.cancel()
        asyncio.get_running_loop().call_later(0.05, release.set)
        with pytest.raises(asyncio.CancelledError):
            await call
        assert finished.is_set()
    finally:
        release.set()


async def test_a_cancel_while_the_end_waits_for_room_still_ends_the_store(
    monkeypatch,
) -> None:
    """Review (PR 1288): a cancel while the end marker waits on a full queue still
    hands the store its end and waits for it, so its thread never blocks for good."""
    made: list[queue.Queue] = []

    class Recorded(bundle_stream._QueueReader):
        """The stream's reader, keeping its queue for the test's cleanup."""

        def __init__(self, chunks: queue.Queue, on_dequeue) -> None:
            """Note *chunks*."""
            super().__init__(chunks, on_dequeue)
            made.append(chunks)

    monkeypatch.setattr(bundle_stream, "_QueueReader", Recorded)
    release, finished = threading.Event(), threading.Event()
    sent = asyncio.Event()

    def blocking(reader: io.BufferedReader) -> bytes:
        """Wait to be released, then read to the end, as a slow upload does."""
        release.wait(5)
        data = reader.read()
        finished.set()
        return data

    async def body():
        """Enough chunks to fill the queue, then the end."""
        for _ in range(bundle_stream._QUEUE_CHUNKS):
            yield b"abc"
        sent.set()

    async def store(reader: io.BufferedReader) -> bytes:
        """The upload, on a thread a cancel cannot stop."""
        return await asyncio.to_thread(blocking, reader)

    call = asyncio.ensure_future(bundle_stream.stream_into(store, body()))
    try:
        await sent.wait()
        await asyncio.sleep(0.02)
        call.cancel()
        asyncio.get_running_loop().call_later(0.05, release.set)
        with pytest.raises(asyncio.CancelledError):
            await call
        assert finished.is_set()
    finally:
        release.set()
        if not finished.is_set():
            made[0].put(bundle_stream._END, timeout=5)


async def test_a_second_cancel_still_leaves_only_once_the_store_has_finished() -> None:
    """Review (PR 1288): a cancel arriving while the first cancel waits for the store
    does not cut that wait short, so no upload outlives the call."""
    read, release, finished = threading.Event(), threading.Event(), threading.Event()

    def blocking(reader: io.BufferedReader) -> bytes:
        """Read to the end, then hold until released, as a slow final upload does."""
        data = reader.read()
        read.set()
        release.wait(5)
        finished.set()
        return data

    async def body():
        """One chunk, then the end."""
        yield b"abc"

    async def store(reader: io.BufferedReader) -> bytes:
        """The upload, on a thread a cancel cannot stop."""
        return await asyncio.to_thread(blocking, reader)

    call = asyncio.ensure_future(bundle_stream.stream_into(store, body()))
    try:
        while not read.is_set():
            await asyncio.sleep(0.005)
        call.cancel()
        await asyncio.sleep(0.01)
        call.cancel()
        asyncio.get_running_loop().call_later(0.05, release.set)
        with pytest.raises(asyncio.CancelledError):
            await call
        assert finished.is_set()
    finally:
        release.set()


async def test_a_body_whose_close_fails_still_ends_the_store(monkeypatch) -> None:
    """Review (Codex, PR 1288): a body whose close raises still hands the store its end
    and waits for it, so the store's thread never blocks for good."""
    made: list[queue.Queue] = []

    class Recorded(bundle_stream._QueueReader):
        """The stream's reader, keeping its queue for the test's cleanup."""

        def __init__(self, chunks: queue.Queue, on_dequeue) -> None:
            """Note *chunks*."""
            super().__init__(chunks, on_dequeue)
            made.append(chunks)

    class Body:
        """One chunk, then a close that fails, as a dropped connection's can."""

        def __init__(self) -> None:
            """Start before the chunk."""
            self.sent = False

        def __aiter__(self) -> Body:
            """This body is its own iterator."""
            return self

        async def __anext__(self) -> bytes:
            """The chunk, then the end."""
            if self.sent:
                raise StopAsyncIteration
            self.sent = True
            return b"abc"

        async def aclose(self) -> None:
            """Fail to close."""
            raise RuntimeError("close failed")

    monkeypatch.setattr(bundle_stream, "_QueueReader", Recorded)
    finished = threading.Event()

    def blocking(reader: io.BufferedReader) -> bytes:
        """Read to the end."""
        data = reader.read()
        finished.set()
        return data

    async def store(reader: io.BufferedReader) -> bytes:
        """The upload, on a thread a cancel cannot stop."""
        return await asyncio.to_thread(blocking, reader)

    try:
        with pytest.raises(RuntimeError, match="close failed"):
            await bundle_stream.stream_into(store, Body())
        assert finished.is_set()
    finally:
        if not finished.is_set():
            made[0].put(bundle_stream._END, timeout=5)
