"""Filesystem content-addressed storage.

Real sha256 addressing, not a stub with a UUID in it. The digest has to be the
genuine content hash from day one because it is the identity of a task version
(SPEC 2) and because it must match what Harbor computes for the same bundle --
a POC that fakes this hides every dedup and reproducibility bug until the cloud
adapter lands.

Directory archiving is deterministic on purpose: same tree in, same digest out,
across machines and across runs. tar records mtimes, uids, and directory order
by default, so an ordinary `tar czf` gives a different digest every time and
dedup silently stops working. Sorting entries and zeroing metadata is what makes
"a new version is a new digest" mean "changed content", not "ran the packer
again".

Layout is `<root>/sha256/<aa>/<bb>/<hex>`: two levels of fanout, because a flat
directory of a hundred thousand bundles is slow on every filesystem worth
supporting.
"""

from __future__ import annotations

import asyncio
import errno
import gzip
import hashlib
import io
import os
import shutil
import stat
import tarfile
import tempfile
import threading
import time
import uuid
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from contextlib import suppress
from datetime import timedelta
from pathlib import Path
from types import TracebackType
from typing import IO, BinaryIO, cast

from ge_core.file_digest import sha256_file
from ge_core.layer_manifest import (
    CONTENT_TYPE,
    EXECUTABLE_MODE,
    REGULAR_MODE,
    LayerEntry,
    decode_layer_manifest,
    digest_bytes,
    encode_layer_manifest,
    is_archive_member,
    layered_source,
    selected_entries,
)
from ge_core.ports.storage import (
    ObjectFileIdentity,
    StagedObject,
    StoredObject,
    enforce_materialisation_logical_size,
)
from ge_core.publish_progress import file_done
from ge_core.storage_stream import (
    DEFAULT_UPLOAD_CONCURRENCY,
    STREAM_CHUNK_BYTES,
    CorruptObject,
    HashingReader,
    SharedUploads,
    VerifyingReader,
)
from ge_core.thread_work import shielded_thread

_ALGO = "sha256"
_FANOUT = (2, 4)  # <hex[0:2]>/<hex[2:4]>/<hex>


class _HashingWriter:
    """A write-only file wrapper that hashes and counts on the way past.

    Exists so packing a directory costs one pass rather than two: the
    alternative is writing the archive and then re-reading it to hash it, which
    on a corpus of this size is a hundred gigabytes of pointless IO. Only the
    handful of methods `gzip.GzipFile` actually calls are implemented -- this is
    a sink, not a general file object, and pretending otherwise would invite
    someone to seek on it.

    **It must never expose a string `name`, and that is load-bearing.**
    `GzipFile` reads `fileobj.name` and stamps it into the gzip header's FNAME
    field (verified: `open(path)` as the sink sets FLG=0x8 and embeds the
    basename). A random temp filename in the header would make identical
    content hash differently on every run, and content addressing would quietly
    stop working.

    Two things prevent that, and only one is obvious. `os.fdopen` yields a
    handle whose `.name` is the integer descriptor, which `GzipFile` rejects as
    a filename -- so the current code would be safe even unwrapped. That is an
    accident of how the temp file is opened, not a decision, and switching to
    `open(tmp_path, "wb")` would silently break determinism. This wrapper makes
    it a decision by hiding the attribute regardless, and the test pinning
    `put_dir`'s bytes against `archive_dir`'s is what catches a regression in
    either.
    """

    def __init__(self, handle: IO[bytes]) -> None:
        self._handle = handle
        self._hasher = hashlib.sha256()
        self.size_bytes = 0

    def write(self, data: bytes) -> int:
        self._hasher.update(data)
        written = self._handle.write(data)
        self.size_bytes += written
        return written

    def flush(self) -> None:
        self._handle.flush()

    @property
    def digest(self) -> str:
        return f"{_ALGO}:{self._hasher.hexdigest()}"

    def __enter__(self) -> _HashingWriter:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self._handle.close()


def _file_version(status: os.stat_result) -> str:
    """Which file a staged path held: a write puts a new file there, so a new inode."""
    return f"{status.st_ino}-{status.st_mtime_ns}"


def _sha256_file(path: Path) -> str:
    """`sha256:<hex>` of one file, streamed by `ge_core.file_digest.sha256_file`."""
    return f"{_ALGO}:{sha256_file(path)[0]}"


class LocalFileStorage:
    """`ObjectStorage` over a local directory."""

    def is_transient(self, error: BaseException) -> bool:
        """Local disk failures are not outages a retry gets past."""
        return False

    def __init__(
        self, root: Path, *, upload_concurrency: int = DEFAULT_UPLOAD_CONCURRENCY
    ) -> None:
        """Open the store at *root*; *upload_concurrency* must be positive."""
        if upload_concurrency < 1:
            raise ValueError("upload_concurrency must be positive")
        self._root = Path(root)
        self._root.mkdir(parents=True, exist_ok=True)
        self._upload_concurrency = upload_concurrency
        self._uploads = SharedUploads()
        self._bytes_read = 0
        self._bytes_read_lock = threading.Lock()

    @property
    def bytes_read(self) -> int:
        """CAS object payload bytes read through this adapter, as on GCS; staged
        reads are not counted."""
        return self._bytes_read

    def _count_read(self, size: int) -> None:
        """Add one leaf read's payload; reads finish on several threads."""
        with self._bytes_read_lock:
            self._bytes_read += size

    @property
    def upload_concurrency(self) -> int:
        """The `StorageSettings.upload_concurrency` this store was opened with."""
        return self._upload_concurrency

    # -- addressing ------------------------------------------------------

    @staticmethod
    def digest_of(data: bytes) -> str:
        return f"{_ALGO}:{hashlib.sha256(data).hexdigest()}"

    def _path_for(self, digest: str) -> Path:
        algo, _, hexdigest = digest.partition(":")
        if algo != _ALGO or len(hexdigest) != 64:
            raise ValueError(f"expected 'sha256:<64 hex>', got {digest!r}")
        return (
            self._root
            / algo
            / hexdigest[: _FANOUT[0]]
            / hexdigest[_FANOUT[0] : _FANOUT[1]]
            / hexdigest
        )

    # -- writes ----------------------------------------------------------

    def _put_bytes_sync(
        self, data: bytes, content_type: str | None, newly_stored: bool = False
    ) -> StoredObject:
        """Link the complete sibling into CAS once, even across concurrent writers."""
        digest = self.digest_of(data)
        target = self._path_for(digest)
        created = False
        if not target.exists():
            target.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(dir=target.parent, suffix=".tmp")
            try:
                with os.fdopen(fd, "wb") as handle:
                    handle.write(data)
                with suppress(FileExistsError):
                    os.link(tmp_name, target)
                    created = True
            finally:
                Path(tmp_name).unlink(missing_ok=True)
        size = len(data) if not newly_stored or created else 0
        return StoredObject(digest=digest, size_bytes=size, content_type=content_type)

    async def put_bytes(
        self,
        data: bytes,
        *,
        content_type: str | None = None,
        newly_stored: bool = False,
    ) -> StoredObject:
        """Report payload size or only the bytes this writer created."""
        if not newly_stored:
            return await asyncio.to_thread(self._put_bytes_sync, data, content_type)

        async def publish() -> bool:
            """Only the process that linked the new file can report its size."""
            result = await asyncio.to_thread(
                self._put_bytes_sync, data, content_type, True
            )
            return result.size_bytes > 0

        digest = self.digest_of(data)
        created = await self._uploads.create(digest, publish)
        return StoredObject(
            digest=digest,
            size_bytes=len(data) if created else 0,
            content_type=content_type,
        )

    def _put_file_sync(
        self, source: Path, expected_digest: str, content_type: str | None
    ) -> StoredObject:
        """Stream one regular file into CAS without holding it in memory.

        The caller already knows the digest it expects -- a standalone
        inventory object, or a bundle prepared ahead of the transaction that
        indexes it -- so this checks *before* publication and copies through a
        staging file, then rehashes that staged copy and checks again before
        the atomic rename. The second check is what catches a source mutated
        out from under a long-running copy; without it, a caller could get
        back a receipt for content that no longer exists on disk.
        """
        source = Path(source)
        digest = _sha256_file(source)
        if digest != expected_digest:
            raise ValueError(
                f"expected digest {expected_digest!r} does not match "
                f"computed digest {digest!r} for {source}"
            )
        target = self._path_for(digest)
        if target.exists():
            return StoredObject(
                digest=digest,
                size_bytes=target.stat().st_size,
                content_type=content_type,
            )
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(dir=target.parent, suffix=".tmp")
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "wb") as stage, source.open("rb") as incoming:
                shutil.copyfileobj(incoming, stage)
            if _sha256_file(tmp_path) != digest:
                raise ValueError(f"staged source changed for {digest}")
            size_bytes = tmp_path.stat().st_size
            os.replace(tmp_path, target)
        except BaseException:
            tmp_path.unlink(missing_ok=True)
            raise
        return StoredObject(
            digest=digest, size_bytes=size_bytes, content_type=content_type
        )

    async def put_file(
        self,
        source: Path,
        *,
        expected_digest: str,
        content_type: str | None = None,
    ) -> StoredObject:
        return await asyncio.to_thread(
            self._put_file_sync, source, expected_digest, content_type
        )

    def _put_stream_sync(
        self, reader: IO[bytes], size: int, content_type: str | None
    ) -> StoredObject:
        """Copy *reader* to a temp file in the store and publish it at its digest."""
        staging = self._root / "tmp"
        staging.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(dir=staging, suffix=".tmp")
        tmp_path = Path(tmp_name)
        hashing = HashingReader(reader)
        try:
            with os.fdopen(fd, "wb") as stage:
                shutil.copyfileobj(hashing, stage, STREAM_CHUNK_BYTES)
            if hashing.size != size:
                raise CorruptObject("stream length does not match its declared size")
            target = self._path_for(hashing.digest)
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.exists():
                tmp_path.unlink()
            else:
                os.replace(tmp_path, target)
        except BaseException:
            tmp_path.unlink(missing_ok=True)
            raise
        return StoredObject(
            digest=hashing.digest, size_bytes=size, content_type=content_type
        )

    def _sweep_staging_sync(self, older_than: timedelta) -> int:
        """Delete store temp files older than *older_than*; return how many."""
        staging = self._root / "tmp"
        if not staging.is_dir():
            return 0
        cutoff = time.time() - older_than.total_seconds()
        deleted = 0
        for path in staging.iterdir():
            if path.is_file() and path.stat().st_mtime < cutoff:
                path.unlink(missing_ok=True)
                deleted += 1
        return deleted

    async def sweep_staging(self, *, older_than: timedelta) -> int:
        """Delete staging files a crashed write left in the store's own `tmp`."""
        return await asyncio.to_thread(self._sweep_staging_sync, older_than)

    async def put_stream(
        self,
        reader: IO[bytes],
        *,
        size: int,
        content_type: str | None = None,
    ) -> StoredObject:
        """Store *size* bytes read from *reader* at their content address."""
        if size < 0:
            raise ValueError("size must not be negative")
        return await asyncio.to_thread(
            self._put_stream_sync, reader, size, content_type
        )

    @staticmethod
    def _pack_dir_into(
        source: Path, sink: IO[bytes], overrides: Mapping[str, bytes] | None = None
    ) -> None:
        """Write a reproducible tar.gz of *source* into *sink*.

        Every source of nondeterminism is pinned: entry order (sorted), mtime,
        uid/gid, owner names, and the gzip header's own timestamp. Permissions
        are normalized to 0644/0755 so a contributor's umask does not change a
        task's digest.

        Factored out of `archive_dir` so the same byte-for-byte packing serves
        both the in-memory caller and the streaming one. Two packers would be
        two digests for one tree, and the disagreement would surface months
        later as dedup that silently stopped working.
        """
        source = Path(source)
        if not source.is_dir():
            raise NotADirectoryError(source)

        # mtime=0 -- gzip stamps the current time into its header otherwise,
        # which alone would make every archive of the same tree differ.
        with (
            gzip.GzipFile(fileobj=sink, mode="wb", mtime=0) as gz,
            tarfile.open(fileobj=gz, mode="w") as tar,
        ):
            for path in sorted(source.rglob("*"), key=lambda p: p.as_posix()):
                if not is_archive_member(path.lstat().st_mode):
                    continue
                info = tar.gettarinfo(str(path), arcname=str(path.relative_to(source)))
                info.mtime = 0
                info.uid = info.gid = 0
                info.uname = info.gname = ""
                info.mode = 0o755 if path.is_dir() else 0o644
                if info.islnk():
                    # Archive format v2 (D3, SPEC 12): hardlink-blind.
                    #
                    # `gettarinfo` tracks inodes and emits LNKTYPE for the second
                    # path pointing at one it has already seen, so archive bytes
                    # depended on the tree's *aliasing structure* rather than on
                    # its content -- two trees with identical files packed to
                    # different bytes if one happened to share an inode. That
                    # makes materialising from per-file storage impossible to
                    # round-trip byte-for-byte, because a CAS materialiser
                    # writes each file independently and creates no aliases.
                    #
                    # Writing the content every time costs archive size and buys
                    # a digest that is a pure function of content. The dedup
                    # those hardlinks bought is not lost -- it moved to the
                    # layer store, where it belongs and works across tasks
                    # rather than only within one.
                    info.type = tarfile.REGTYPE
                    info.linkname = ""
                    info.size = path.stat().st_size
                if path.is_dir():
                    tar.addfile(info)
                elif overrides and info.name in overrides:
                    data = overrides[info.name]
                    info.size = len(data)
                    tar.addfile(info, io.BytesIO(data))
                else:
                    with path.open("rb") as handle:
                        tar.addfile(info, handle)

    @staticmethod
    def archive_dir(source: Path) -> bytes:
        """Pack a directory into a reproducible tar.gz, in memory.

        Fine for a hand-written bundle and for tests. `put_dir` deliberately
        does *not* use it -- see there.
        """
        raw = io.BytesIO()
        LocalFileStorage._pack_dir_into(source, raw)
        return raw.getvalue()

    def _put_dir_sync(
        self, source: Path, overrides: Mapping[str, bytes] | None = None
    ) -> StoredObject:
        """Pack, hash, and store a directory without ever holding it in memory.

        The obvious implementation is `put_bytes(archive_dir(source))`, and it
        works right up until a real bundle arrives. The apex-agents corpus has
        single tasks of 2.0 GB, which that path would materialize twice -- once
        in the `BytesIO` and again in `getvalue()`'s copy -- for a peak near
        4 GB on one task, times 480 tasks back to back.

        So the archive is written straight to a temp file inside the store,
        hashed as it streams past, and moved into place under its digest. Memory
        stays flat regardless of bundle size. The bytes are identical to what
        `archive_dir` produces -- same packer, different sink -- which is what
        keeps the digest a property of the content rather than of the code path
        that happened to store it.
        """
        source = Path(source)
        if not source.is_dir():
            raise NotADirectoryError(source)

        staging = self._root / "tmp"
        staging.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(dir=staging, suffix=".tar.gz")
        tmp_path = Path(tmp_name)
        try:
            counter = _HashingWriter(os.fdopen(fd, "wb"))
            with counter:
                # `_HashingWriter` deliberately exposes only the write/flush
                # surface GzipFile uses; the cast narrows a typeshed mismatch,
                # not the runtime contract documented on the class.
                self._pack_dir_into(source, cast("IO[bytes]", counter), overrides)
            digest = counter.digest
            size_bytes = counter.size_bytes

            target = self._path_for(digest)
            if target.exists():
                # Content-addressed writes are idempotent by definition:
                # identical bytes are already at this address.
                tmp_path.unlink(missing_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                os.replace(tmp_path, target)
        except BaseException:
            tmp_path.unlink(missing_ok=True)
            raise
        return StoredObject(
            digest=digest, size_bytes=size_bytes, content_type="application/gzip"
        )

    async def put_dir(
        self, source: Path, *, overrides: Mapping[str, bytes] | None = None
    ) -> StoredObject:
        """Store the archive, substituting file contents during packing."""
        return await asyncio.to_thread(self._put_dir_sync, source, overrides)

    # -- reads -----------------------------------------------------------

    # --- layers (SPEC 12, D23, ticket 005) --------------------------------

    def _put_layered_sync(self, source: Path, resolve_links: bool) -> StoredObject:
        """Store a directory as per-file blobs plus a manifest.

        Each distinct file lands once under its own sha256; a task that shares
        world content with 400 others contributes those bytes zero additional
        times. The returned digest addresses the *manifest*, so a task still has
        one identity and `archive_digest` stays meaningful (it just names a
        manifest rather than a tarball).

        New blobs are staged and linked into CAS only when absent.
        Materialised workspaces are copies too: they must never share an inode
        with immutable CAS, or an editor save could mutate old revisions.
        """
        source = Path(source).resolve()
        if not source.is_dir():
            raise NotADirectoryError(source)

        entries: list[LayerEntry] = []
        stored_bytes = 0
        layered = layered_source(source, resolve_links=resolve_links)
        for rel, path in layered.paths:
            if path is None:
                entries.append(LayerEntry(path=rel, directory=True))
                continue
            digest = _sha256_file(path)
            target = self._path_for(digest)
            if not target.exists():
                target.parent.mkdir(parents=True, exist_ok=True)
                fd, tmp_name = tempfile.mkstemp(dir=target.parent, suffix=".tmp")
                try:
                    with os.fdopen(fd, "wb") as stage, path.open("rb") as source_file:
                        shutil.copyfileobj(source_file, stage)
                    if _sha256_file(Path(tmp_name)) != digest:
                        raise ValueError(f"source changed while layering: {path}")
                    with suppress(FileExistsError):
                        os.link(tmp_name, target)
                        stored_bytes += target.stat().st_size
                finally:
                    Path(tmp_name).unlink(missing_ok=True)
            mode = (
                EXECUTABLE_MODE
                if stat.S_IMODE(path.stat().st_mode) & 0o111
                else REGULAR_MODE
            )
            entries.append(
                LayerEntry(
                    path=rel,
                    digest=digest,
                    size=target.stat().st_size,
                    mode=mode,
                    link=layered.links.get(rel),
                )
            )
            file_done()

        manifest = encode_layer_manifest(entries)
        stored_manifest = self._put_bytes_sync(manifest, CONTENT_TYPE)
        return StoredObject(
            digest=stored_manifest.digest,
            size_bytes=stored_bytes,
            content_type=CONTENT_TYPE,
        )

    async def put_dir_layered(
        self, source: Path, *, resolve_links: bool = False
    ) -> StoredObject:
        """Async wrapper; links follow `layered_source`. `size_bytes` is bytes *newly*
        stored, not bundle size.

        That distinction is the whole point of the ticket: the second task
        sharing a world reports near zero, and summing the field across an
        import gives the store's real growth rather than the corpus's logical
        size.
        """
        return await asyncio.to_thread(self._put_layered_sync, source, resolve_links)

    def _materialise_sync(
        self,
        digest: str,
        target: Path,
        select: Callable[[LayerEntry], bool] | None = None,
    ) -> None:
        """Rebuild a directory from its layer manifest."""
        raw = self._get_bytes_sync(digest)
        if digest_bytes(raw) != digest:
            raise ValueError("layer manifest does not match its content address")
        entries = selected_entries(decode_layer_manifest(raw), select)
        enforce_materialisation_logical_size(entry.size or 0 for entry in entries)
        target = Path(target)
        if target.is_symlink() or (target.exists() and not target.is_dir()):
            raise ValueError("materialisation target must be a directory")
        if target.exists() and any(target.iterdir()):
            raise ValueError("materialisation target must be empty")
        remove_root = not target.exists()
        target.mkdir(parents=True, exist_ok=True)
        try:
            for entry in entries:
                out = target.joinpath(*entry.path.split("/"))
                if entry.directory:
                    out.mkdir(parents=True, exist_ok=True)
                    continue
                out.parent.mkdir(parents=True, exist_ok=True)
                if entry.link is not None:
                    os.symlink(entry.link, out)
                    continue
                assert entry.digest is not None and entry.size is not None
                blob = self._path_for(entry.digest)
                if not blob.is_file():
                    raise FileNotFoundError(f"no object for {entry.digest}")
                shutil.copyfile(blob, out)
                copied = out.stat().st_size
                self._count_read(copied)
                if copied != entry.size or _sha256_file(out) != entry.digest:
                    out.unlink(missing_ok=True)
                    raise ValueError(f"layer blob does not match {entry.path!r}")
                out.chmod(entry.mode or REGULAR_MODE)
        except BaseException:
            for child in target.iterdir():
                if child.is_dir() and not child.is_symlink():
                    shutil.rmtree(child)
                else:
                    child.unlink(missing_ok=True)
            if remove_root:
                target.rmdir()
            raise

    async def materialise_dir(
        self,
        digest: str,
        target: Path,
        *,
        select: Callable[[LayerEntry], bool] | None = None,
    ) -> None:
        """Rebuild *digest*'s directory at *target* in a thread a cancel waits for,
        as on GCS, so no caller cleans *target* up while the copy still writes."""
        await shielded_thread(self._materialise_sync, digest, target, select)

    def _get_bytes_sync(self, digest: str) -> bytes:
        path = self._path_for(digest)
        if not path.exists():
            raise FileNotFoundError(f"no object for {digest}")
        data = path.read_bytes()
        self._count_read(len(data))
        return data

    async def get_bytes(self, digest: str) -> bytes:
        return await asyncio.to_thread(self._get_bytes_sync, digest)

    def _get_prefix_sync(self, digest: str, max_bytes: int) -> bytes:
        if max_bytes < 1:
            raise ValueError("max_bytes must be positive")
        path = self._path_for(digest)
        with path.open("rb") as source:
            data = source.read(max_bytes)
        self._count_read(len(data))
        return data

    async def get_prefix(self, digest: str, max_bytes: int) -> bytes:
        return await asyncio.to_thread(self._get_prefix_sync, digest, max_bytes)

    def read_range(self, digest: str, start: int, end: int) -> bytes:
        """Bytes *start* through *end* of one stored object, unverified."""
        path = self._path_for(digest)
        if not path.exists():
            raise FileNotFoundError(f"no object for {digest}")
        with path.open("rb") as source:
            source.seek(start)
            data = source.read(end - start + 1)
        self._count_read(len(data))
        return data

    def open_reader(
        self,
        digest: str,
        *,
        expected_size: int,
        chunk_bytes: int = STREAM_CHUNK_BYTES,
    ) -> BinaryIO:
        """A blocking verified stream of one stored object."""
        path = self._path_for(digest)
        if not path.exists():
            raise FileNotFoundError(f"no object for {digest}")

        def fetch(start: int, end: int) -> bytes:
            """Bytes *start* through *end* of the object file."""
            with path.open("rb") as source:
                source.seek(start)
                data = source.read(end - start + 1)
            self._count_read(len(data))
            return data

        reader = VerifyingReader(
            fetch, digest=digest, size=expected_size, chunk_bytes=chunk_bytes
        )
        return cast("BinaryIO", reader)

    def _extract_dir_sync(self, digest: str, target: Path) -> None:
        data = self._get_bytes_sync(digest)
        target = Path(target)
        target.mkdir(parents=True, exist_ok=True)
        with (
            gzip.GzipFile(fileobj=io.BytesIO(data), mode="rb") as gz,
            tarfile.open(fileobj=gz, mode="r") as tar,
        ):
            # filter="data" rejects absolute paths, parent traversal, and
            # special files. Bundles are contributor-supplied, so extraction is
            # an untrusted-input path even when the digest is ours.
            tar.extractall(path=target, filter="data")

    async def extract_dir(self, digest: str, target: Path) -> None:
        """Unpack *digest*'s tarball into *target* in a thread a cancel waits for,
        as `materialise_dir` does."""
        await shielded_thread(self._extract_dir_sync, digest, target)

    async def exists(self, digest: str) -> bool:
        return await asyncio.to_thread(self._path_for(digest).exists)

    def _all_exist_sync(
        self, digests: Sequence[str], expected_sizes: Mapping[str, int] | None
    ) -> bool:
        """Count each confirmed object during the filesystem pass."""
        for digest in digests:
            try:
                metadata = self._path_for(digest).stat()
            except OSError as exc:
                if exc.errno in (errno.ENOENT, errno.ENOTDIR):
                    return False
                raise
            if not stat.S_ISREG(metadata.st_mode):
                return False
            if (
                expected_sizes is not None
                and metadata.st_size != expected_sizes[digest]
            ):
                return False
            file_done()
        return True

    async def all_exist(
        self, digests: Sequence[str], *, expected_sizes: Mapping[str, int] | None = None
    ) -> bool:
        """Check the whole declared set in one filesystem work item."""
        return await asyncio.to_thread(self._all_exist_sync, digests, expected_sizes)

    def _object_identities_sync(
        self, expected_sizes: Mapping[str, int]
    ) -> dict[str, ObjectFileIdentity] | None:
        """Read local inode, size and change times for each carried file."""
        identities: dict[str, ObjectFileIdentity] = {}
        for digest, size in expected_sizes.items():
            try:
                metadata = self._path_for(digest).lstat()
            except (FileNotFoundError, NotADirectoryError):
                return None
            if not stat.S_ISREG(metadata.st_mode) or metadata.st_size != size:
                return None
            identities[digest] = (
                metadata.st_dev,
                metadata.st_ino,
                metadata.st_size,
                metadata.st_mtime_ns,
                metadata.st_ctime_ns,
            )
        return identities

    async def object_identities(
        self, expected_sizes: Mapping[str, int]
    ) -> dict[str, ObjectFileIdentity] | None:
        """Read the carried inventory's identities in one filesystem pass."""
        return await asyncio.to_thread(self._object_identities_sync, expected_sizes)

    def _stat_sync(self, digest: str) -> int:
        path = self._path_for(digest)
        if not path.is_file():
            raise FileNotFoundError(f"no object for {digest}")
        return path.stat().st_size

    async def stat(self, digest: str) -> int:
        return await asyncio.to_thread(self._stat_sync, digest)

    def _delete_sync(self, digest: str) -> bool:
        path = self._path_for(digest)
        existed = path.is_file()
        path.unlink(missing_ok=True)
        return existed

    async def delete(self, digest: str) -> bool:
        return await asyncio.to_thread(self._delete_sync, digest)

    async def iter_digests(self, prefix: str = "") -> AsyncIterator[str]:
        base = self._root / _ALGO
        if not base.exists():
            return
        paths = await asyncio.to_thread(
            lambda: sorted(p for p in base.rglob("*") if p.is_file())
        )
        for path in paths:
            digest = f"{_ALGO}:{path.name}"
            if digest.startswith(prefix) or path.name.startswith(prefix):
                yield digest

    async def url_for(self, digest: str, *, expires_seconds: int = 900) -> str:
        """A `file://` URL. `expires_seconds` is ignored locally -- there is
        nothing to sign, and pretending otherwise would let a caller believe a
        local URL expires."""
        del expires_seconds
        return self._path_for(digest).as_uri()

    def _staged_path(self, name: str) -> Path:
        """Staging object *name*'s file, in the store's own swept `tmp`."""
        if not name or not name.replace("-", "").isalnum():
            raise ValueError(f"staging name must be letters, digits and dashes: {name}")
        return self._root / "tmp" / f"upload-{name}"

    async def upload_url(
        self, name: str, *, size: int, expires_seconds: int = 900
    ) -> str | None:
        """None: a local store signs nothing, so the API takes the bytes itself."""
        del name, size, expires_seconds
        return None

    def _put_staged_sync(self, name: str, reader: IO[bytes], size: int) -> None:
        """Copy exactly *size* bytes to a temp file, then move it to *name*."""
        target = self._staged_path(name)
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(dir=target.parent, suffix=".tmp")
        try:
            with os.fdopen(fd, "wb") as stage:
                copied = 0
                while chunk := reader.read(STREAM_CHUNK_BYTES):
                    copied += len(chunk)
                    if copied > size:
                        break
                    stage.write(chunk)
            if copied != size:
                raise CorruptObject("stream length does not match its declared size")
            os.replace(tmp_name, target)
        except BaseException:
            Path(tmp_name).unlink(missing_ok=True)
            raise

    async def put_staged(self, name: str, reader: IO[bytes], *, size: int) -> None:
        """Write *size* bytes of *reader* as staging object *name*."""
        await asyncio.to_thread(self._put_staged_sync, name, reader, size)

    def open_staged(self, name: str) -> StagedObject:
        """The staged file as it is now; a later write puts another file there."""
        stream = self._staged_path(name).open("rb")
        return StagedObject(stream, _file_version(os.fstat(stream.fileno())))

    async def publish_staged(
        self, name: str, *, version: str, digest: str, size: int, md5: str
    ) -> StoredObject:
        """Link the staged file that was read to *digest*'s path, if none is there."""
        del md5
        staged, target = self._staged_path(name), self._path_for(digest)

        def publish() -> None:
            """Claim whichever file is staged now by a second name, and keep it only if
            it is the one that was read: a staged file is replaced, never rewritten."""
            claim = staged.with_name(f"{staged.name}.{uuid.uuid4().hex}.claim")
            try:
                os.link(staged, claim)
            except FileNotFoundError as exc:
                raise CorruptObject("the staged upload is gone") from exc
            try:
                if _file_version(claim.stat()) != version:
                    raise CorruptObject("the staged upload changed after it was read")
                target.parent.mkdir(parents=True, exist_ok=True)
                if not target.exists():
                    os.replace(claim, target)
            finally:
                claim.unlink(missing_ok=True)

        await asyncio.to_thread(publish)
        return StoredObject(digest=digest, size_bytes=size)

    async def drop_staged(self, name: str, *, version: str) -> None:
        """Delete the staged file when it is still the one that was read."""
        staged = self._staged_path(name)

        def drop() -> None:
            """Unlink *staged* unless a later write put another file there."""
            with suppress(FileNotFoundError):
                if _file_version(staged.stat()) == version:
                    staged.unlink()

        await asyncio.to_thread(drop)

    async def clear_staged(self, prefix: str) -> None:
        """Delete the staged files named from *prefix*."""
        first = self._staged_path(prefix)

        def clear() -> None:
            """Unlink each staged file whose name starts with the prefix."""
            for staged in first.parent.glob(f"{first.name}*"):
                staged.unlink(missing_ok=True)

        await asyncio.to_thread(clear)


# --- layers: per-file content addressing (SPEC 12, D23, ticket 005) --------
#
# Measured on the apex corpus: 156.5 GB logical, 11.1 GB of unique content,
# 145.4 GB recoverable, and task-unique content is 0.0 GB across 4,802 files.
# Effectively the whole volume of a task bundle is content it shares with
# hundreds of other tasks -- the conversion preserves that with hardlinks, and
# `tar` follows hardlinks and writes full bytes, which is how 11 GB on disk
# becomes ~116 GB in the store.
#
# A layer is a set of files shared by many tasks, stored once and referenced by
# digest. It is *data, not an entity*: sharing is a consequence of identical
# bytes producing identical digests, so nothing declares membership and nothing
# owns a lifecycle. Bundles stay self-contained and independently versioned.

#: JSON manifest naming every file in a bundle by content digest. This is the
#: THIRD manifest of a tree in this codebase and they disagree about which files
#: count -- documented here because the disagreement is load-bearing:
#:
#:   1. Harbor's digest set (`collect_hashed_files`): three root files plus
#:      environment/ tests/ solution/ steps/, gitignore-filtered. Task identity.
#:   2. The packer's set (`_pack_dir_into`): `rglob("*")`, everything. What a
#:      buyer receives.
#:   3. This CAS manifest: also `rglob("*")`, because it must be able to
#:      reproduce (2) byte for byte. Built from the packer's set, NOT Harbor's:
#:      a manifest built from (1) would silently drop any file the packer
#:      includes and the hasher skips, and materialisation would hand back a
#:      different archive than the one we promised.
