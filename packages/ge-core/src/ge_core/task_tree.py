"""A stored task as a read-only path tree: `ManifestPath` answers task readers'
`pathlib` calls from manifest entries and the few fetched files, like `zipfile.Path`."""

from __future__ import annotations

import asyncio
import io
from collections import OrderedDict
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from pathlib import Path, PurePath, PurePosixPath
from typing import TYPE_CHECKING, Any, BinaryIO, Protocol, Self, cast

from ge_core.layer_manifest import (
    LayerEntry,
    decode_layer_manifest,
    read_layer_manifest,
)
from ge_core.storage_stream import (
    SMALL_OBJECT_BYTES,
    STREAM_CHUNK_BYTES,
    CorruptObject,
    TooLarge,
    read_entry,
    read_exactly,
)

if TYPE_CHECKING:
    from ge_core.ports.storage import ObjectStorage

# What an expanded view may hold in bytes; it has no file-count limit.
# Findings shown invalid (reviews of PR 1712): each serial read is awaited, so a task
# with many step files slows only its own admission; its reads stay within its bundle's
# MAX_BUNDLE_ENTRIES and these bytes, and #1275's file cap had no recorded measurement.
MAX_EXPANDED_VIEW_BYTES = 64 * 1024 * 1024


class TaskPath(Protocol):
    """The `pathlib.Path` calls task readers make; `Path` and `ManifestPath` both
    satisfy it, as `importlib.resources.abc.Traversable` does for packages."""

    def __truediv__(self, other: Any) -> Self:
        """As `pathlib.Path.__truediv__`."""

    def __lt__(self, other: Any) -> bool:
        """As `pathlib.Path.__lt__`."""

    @property
    def name(self) -> str:
        """As `pathlib.Path.name`."""

    @property
    def suffix(self) -> str:
        """As `pathlib.Path.suffix`."""

    @property
    def parent(self) -> Self:
        """As `pathlib.Path.parent`."""

    @property
    def parts(self) -> tuple[str, ...]:
        """As `pathlib.Path.parts`."""

    def exists(self) -> bool:
        """As `pathlib.Path.exists`."""

    def is_file(self) -> bool:
        """As `pathlib.Path.is_file`."""

    def is_dir(self) -> bool:
        """As `pathlib.Path.is_dir`."""

    def is_symlink(self) -> bool:
        """As `pathlib.Path.is_symlink`."""

    def stat(self) -> Any:
        """As `pathlib.Path.stat`."""

    def iterdir(self) -> Iterator[Self]:
        """As `pathlib.Path.iterdir`."""

    def rglob(self, pattern: Any) -> Iterator[Self]:
        """As `pathlib.Path.rglob`."""

    def glob(self, pattern: Any) -> Iterator[Self]:
        """As `pathlib.Path.glob`."""

    def relative_to(self, other: Any) -> PurePath:
        """As `pathlib.Path.relative_to`."""

    def is_relative_to(self, other: Any) -> bool:
        """As `pathlib.Path.is_relative_to`."""

    def as_posix(self) -> str:
        """As `pathlib.Path.as_posix`."""

    def resolve(self) -> Self:
        """As `pathlib.Path.resolve`."""

    def read_bytes(self) -> bytes:
        """As `pathlib.Path.read_bytes`."""

    def read_text(self, *args: Any, **kwargs: Any) -> str:
        """As `pathlib.Path.read_text`."""

    def open(self, *args: Any, **kwargs: Any) -> Any:
        """As `pathlib.Path.open`."""

    def write_bytes(self, data: Any) -> int:
        """As `pathlib.Path.write_bytes`."""

    def write_text(self, *args: Any, **kwargs: Any) -> int:
        """As `pathlib.Path.write_text`."""


class NotFetched(LookupError):
    """A reader asked for the bytes of a file its view did not fetch."""


class FileTooLarge(OSError):
    """A stored file over its reader's cap, refused before any transfer; an
    `OSError` so readers treat it as they treat an unreadable file on disk."""


class StoredTreeCorrupt(RuntimeError):
    """A stored file did not match its recorded digest; never read as missing."""


class LazyFiles(Mapping[str, bytes]):
    """File bytes of a stored tree, read on first use through the blocking
    `open_reader` (so callers run in a thread) and kept in an LRU of *budget* bytes."""

    def __init__(
        self,
        sources: Mapping[str, tuple[ObjectStorage | Path, LayerEntry]],
        *,
        max_read: int | None,
        budget: int,
        verify_on_close: bool = False,
    ) -> None:
        """Files by path from *sources*; optionally limit reads, retaining at most
        *budget* bytes."""
        self._sources = sources
        self._max_read = max_read
        self._budget = budget
        self.verify_on_close = verify_on_close
        self._kept: OrderedDict[str, bytes] = OrderedDict()
        self._kept_bytes = 0

    def __getitem__(self, path: str) -> bytes:
        """The file's verified bytes; `FileTooLarge` over the cap, `KeyError` for
        anything that is not a file of this tree."""
        if path in self._kept:
            self._kept.move_to_end(path)
            return self._kept[path]
        source, entry = self._capped(path)
        with self._reader(source, entry) as reader:
            data = _verified(lambda: read_exactly(reader, entry.size or 0), path)
        if len(data) <= self._budget:
            self._kept[path] = data
            self._kept_bytes += len(data)
            while self._kept_bytes > self._budget:
                _, evicted = self._kept.popitem(last=False)
                self._kept_bytes -= len(evicted)
        return data

    def __iter__(self) -> Iterator[str]:
        """Every file path of the tree."""
        return iter(self._sources)

    def __len__(self) -> int:
        """How many files the tree holds."""
        return len(self._sources)

    def stream(self, path: str) -> BinaryIO:
        """A forward-only reader of one file, for `open("rb")`; nothing is kept,
        and `FileTooLarge` over the cap as for a whole read."""
        source, entry = self._capped(path)
        reader = self._reader(source, entry)
        if isinstance(source, Path):
            return reader
        stream = _VerifiedStream(
            reader,
            path,
            entry.size or 0,
            verify_on_close=self.verify_on_close,
        )
        return io.BufferedReader(stream)

    def _capped(self, path: str) -> tuple[ObjectStorage | Path, LayerEntry]:
        """The file's source, refused with `FileTooLarge` before any transfer when
        the manifest says it is over the cap."""
        storage, entry = self._source(path)
        if self._max_read is not None and (entry.size or 0) > self._max_read:
            raise FileTooLarge(f"{path} is {entry.size} bytes, over {self._max_read}")
        return storage, entry

    def _source(self, path: str) -> tuple[ObjectStorage | Path, LayerEntry]:
        """The (store, entry) of a file path; `KeyError` for a directory."""
        storage, entry = self._sources[path]
        if entry.directory or entry.digest is None:
            raise KeyError(path)
        return storage, entry

    def _reader(self, source: ObjectStorage | Path, entry: LayerEntry) -> BinaryIO:
        """Read a private snapshot or verify the stored content at its exact size."""
        if isinstance(source, Path):
            return source.open("rb")
        assert entry.digest is not None
        size = entry.size or 0
        if self.verify_on_close and source.read_range(entry.digest, size, size):
            raise StoredTreeCorrupt(
                f"{entry.path}: stored file exceeds its declared size"
            )
        return source.open_reader(entry.digest, expected_size=size)


def _verified(read: Callable[[], bytes], path: str) -> bytes:
    """*read*'s bytes, a digest mismatch raised as `StoredTreeCorrupt` for *path*."""
    try:
        return read()
    except CorruptObject as exc:
        raise StoredTreeCorrupt(f"{path}: {exc}") from exc


class _VerifiedStream(io.RawIOBase):
    """A stored file read forward; a seek only sets where the next read starts,
    and bytes are skipped then, so a tail read never holds the whole file."""

    def __init__(
        self, reader: BinaryIO, path: str, size: int, *, verify_on_close: bool
    ) -> None:
        """Read forward, optionally verifying unread bytes before closing."""
        self._reader = reader
        self._path = path
        self._size = size
        self._verify_on_close = verify_on_close
        self._consumed = 0
        self._position = 0

    def readable(self) -> bool:
        """Always readable."""
        return True

    def seekable(self) -> bool:
        """Seekable to any offset not yet read past, so tail readers work."""
        return True

    def tell(self) -> int:
        """Where the next read starts."""
        return self._position

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        """Set where the next read starts; refused behind bytes already read."""
        base = {io.SEEK_SET: 0, io.SEEK_CUR: self._position, io.SEEK_END: self._size}
        target = base[whence] + offset
        if target < self._consumed:
            raise io.UnsupportedOperation("a stored file is read forward only")
        self._position = target
        return target

    def readinto(self, buffer: Any) -> int:
        """Fill *buffer* from the stored object, skipping to the seek target first."""
        while self._consumed < self._position:
            skipped = self._read(
                min(self._position - self._consumed, STREAM_CHUNK_BYTES)
            )
            if not skipped:
                return 0
        data = self._read(len(buffer))
        buffer[: len(data)] = data
        self._position = self._consumed
        return len(data)

    def _read(self, size: int) -> bytes:
        """Up to *size* verified bytes, counted as consumed."""
        data = _verified(lambda: self._reader.read(size), self._path)
        self._consumed += len(data)
        return data

    def close(self) -> None:
        """Release the stored object's reader."""
        if self.closed:
            return
        try:
            if self._verify_on_close:
                while self._read(STREAM_CHUNK_BYTES):
                    pass
        finally:
            try:
                self._reader.close()
            finally:
                super().close()


@dataclass(frozen=True)
class _Stat:
    """The `stat` fields task readers use, for a manifest entry."""

    st_size: int
    st_mode: int
    #: A manifest has no links, so a path is its own identity.
    st_ino: int = 0
    st_dev: int = 0


@dataclass
class ManifestTree:
    """A manifest's entries plus the bytes of the files that were fetched."""

    entries: tuple[LayerEntry, ...]
    files: Mapping[str, bytes]
    edits: dict[str, bytes] = field(default_factory=dict)

    def __post_init__(self) -> None:
        """Index the entries by path and by parent directory."""
        self._by_path = {entry.path: entry for entry in self.entries}
        children: dict[str, list[str]] = {}
        for entry in self.entries:
            children.setdefault(entry.path.rpartition("/")[0], []).append(entry.path)
        self._children = children

    @property
    def root(self) -> ManifestPath:
        """The tree's root directory."""
        return ManifestPath(self, "")

    def entry(self, relative: str) -> LayerEntry | None:
        """The manifest entry at *relative*, or None."""
        return self._by_path.get(relative)

    def changes(self) -> dict[str, bytes]:
        """Edited files whose bytes now differ from the stored ones."""
        return {
            path: data
            for path, data in self.edits.items()
            if self.files.get(path) != data
        }


def _clean(relative: str) -> str:
    """Normalise like `Path.resolve` in a chroot whose `/` is the tree root;
    a path that climbs above the root keeps its leading `..` and exists nowhere."""
    parts: list[str] = []
    for part in relative.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            if parts and parts[-1] != "..":
                parts.pop()
            else:
                parts.append("..")
            continue
        parts.append(part)
    return "/".join(parts)


class ManifestPath:
    """One path in a `ManifestTree`; the subset of `pathlib.Path` task readers use."""

    __slots__ = ("_tree", "_relative")

    def __init__(self, tree: ManifestTree, relative: str) -> None:
        """The path *relative* in *tree*, normalised."""
        self._tree = tree
        self._relative = _clean(relative)

    # -- naming --------------------------------------------------------------

    def __truediv__(self, other: str | PurePosixPath) -> ManifestPath:
        """Join like `pathlib`: an absolute operand names a host path, which is
        outside the tree, so it is kept above the root and exists nowhere."""
        text = str(other)
        if text.startswith("/"):
            return ManifestPath(self._tree, f"..{text}")
        joined = f"{self._relative}/{text}" if self._relative else text
        return ManifestPath(self._tree, joined)

    def joinpath(self, *others: str) -> ManifestPath:
        """`self / a / b ...`."""
        path = self
        for other in others:
            path = path / other
        return path

    def __eq__(self, other: object) -> bool:
        """Equal when the same tree and the same normalised path."""
        return (
            isinstance(other, ManifestPath)
            and other._tree is self._tree
            and other._relative == self._relative
        )

    def __hash__(self) -> int:
        """Hash by tree identity and path."""
        return hash((id(self._tree), self._relative))

    def __lt__(self, other: ManifestPath) -> bool:
        """Order by path, as `pathlib` sorts."""
        return self._relative < other._relative

    def __repr__(self) -> str:
        """The path's debug form."""
        return f"ManifestPath({self._relative!r})"

    def __str__(self) -> str:
        """The path as if the tree root were `/`."""
        return f"/{self._relative}"

    @property
    def tree(self) -> ManifestTree:
        """The tree this path belongs to."""
        return self._tree

    @property
    def name(self) -> str:
        """The final path component."""
        return PurePosixPath(self._relative).name

    @property
    def suffix(self) -> str:
        """The final component's suffix."""
        return PurePosixPath(self._relative).suffix

    @property
    def stem(self) -> str:
        """The final component without its suffix."""
        return PurePosixPath(self._relative).stem

    @property
    def parent(self) -> ManifestPath:
        """The containing directory."""
        parent = PurePosixPath(self._relative).parent.as_posix()
        return ManifestPath(self._tree, "" if parent == "." else parent)

    @property
    def parts(self) -> tuple[str, ...]:
        """The path's components relative to the tree root."""
        return PurePosixPath(self._relative).parts

    def as_posix(self) -> str:
        """The path relative to the tree root."""
        return self._relative

    def resolve(self) -> ManifestPath:
        """Itself: a manifest path is already canonical and holds no links."""
        return self

    def relative_to(self, other: ManifestPath) -> PurePosixPath:
        """This path relative to *other*, an ancestor in the same tree."""
        if not isinstance(other, ManifestPath) or other._tree is not self._tree:
            raise ValueError("relative_to needs a path in the same tree")
        if self._relative.startswith("..") and not other._relative.startswith(".."):
            raise ValueError(f"{self} is outside {other}")
        return PurePosixPath(self._relative).relative_to(other._relative or ".")

    def is_relative_to(self, other: ManifestPath) -> bool:
        """Whether *other* is this path or one of its ancestors."""
        try:
            self.relative_to(other)
        except ValueError:
            return False
        return True

    def full_match(self, pattern: str) -> bool:
        """Glob-match the path relative to the tree root."""
        return PurePosixPath(self._relative).full_match(pattern)

    # -- existence -----------------------------------------------------------

    def _entry(self) -> LayerEntry | None:
        """The manifest entry at this path; None above the root or when absent."""
        if self._relative.startswith(".."):
            return None
        return self._tree.entry(self._relative)

    def exists(self) -> bool:
        """Whether the manifest (or an edit) holds this path."""
        return self.is_dir() or self.is_file()

    def is_dir(self) -> bool:
        """Whether this is a directory, the root included."""
        if not self._relative:
            return True
        entry = self._entry()
        if entry is not None:
            return entry.directory
        return self._relative in self._tree._children

    def is_file(self) -> bool:
        """Whether this is a regular file."""
        entry = self._entry()
        if entry is not None:
            return not entry.directory
        return self._relative in self._tree.edits

    def is_symlink(self) -> bool:
        """Always False: a layer manifest cannot hold a link."""
        return False

    def stat(self) -> _Stat:
        """Size and mode from the manifest entry."""
        entry = self._entry()
        identity = hash(self._relative)
        if self._relative in self._tree.edits:
            size = len(self._tree.edits[self._relative])
            return _Stat(size, 0o100644, identity)
        if entry is None:
            raise FileNotFoundError(self._relative)
        if entry.directory:
            return _Stat(0, 0o040755, identity)
        return _Stat(entry.size or 0, 0o100000 | (entry.mode or 0o644), identity)

    # -- listing -------------------------------------------------------------

    def iterdir(self) -> Iterator[ManifestPath]:
        """The direct children of this directory; raises as `pathlib` does."""
        if not self.is_dir():
            missing = not self.is_file()
            raise (FileNotFoundError if missing else NotADirectoryError)(self._relative)
        for child in sorted(self._tree._children.get(self._relative, ())):
            yield ManifestPath(self._tree, child)

    def iterdir_unordered(self) -> Iterator[ManifestPath]:
        """Stream indexed direct children without allocating a sorted inventory."""
        if not self.is_dir():
            missing = not self.is_file()
            raise (FileNotFoundError if missing else NotADirectoryError)(self._relative)
        for child in self._tree._children.get(self._relative, ()):
            yield ManifestPath(self._tree, child)

    def _descendants(self) -> Iterator[str]:
        """Every entry path below this directory."""
        prefix = f"{self._relative}/" if self._relative else ""
        for entry in self._tree.entries:
            if entry.path.startswith(prefix) and entry.path != self._relative:
                yield entry.path
        for path in self._tree.edits:
            if path.startswith(prefix) and path not in self._tree._by_path:
                yield path

    def rglob(self, pattern: str) -> Iterator[ManifestPath]:
        """Every descendant whose name matches *pattern* (a `*`-style glob)."""
        for path in sorted(set(self._descendants())):
            if fnmatchcase(PurePosixPath(path).name, pattern):
                yield ManifestPath(self._tree, path)

    def glob(self, pattern: str) -> Iterator[ManifestPath]:
        """Descendants matching *pattern* relative to this directory."""
        recursive = pattern.startswith("**/")
        tail = pattern[3:] if recursive else pattern
        for path in sorted(set(self._descendants())):
            relative = path[len(self._relative) + 1 :] if self._relative else path
            if recursive:
                if fnmatchcase(PurePosixPath(relative).name, tail):
                    yield ManifestPath(self._tree, path)
            elif PurePosixPath(relative).full_match(tail):
                yield ManifestPath(self._tree, path)

    def walk(self) -> Iterator[tuple[ManifestPath, list[str], list[str]]]:
        """`Path.walk`, top down."""
        if not self.is_dir():
            return
        children = list(self.iterdir())
        dirs = [child.name for child in children if child.is_dir()]
        files = [child.name for child in children if child.is_file()]
        yield self, dirs, files
        for name in dirs:
            yield from (self / name).walk()

    # -- content -------------------------------------------------------------

    def read_bytes(self) -> bytes:
        """The fetched (or edited) bytes; `NotFetched` for any other file."""
        edits = self._tree.edits
        if self._relative in edits:
            return edits[self._relative]
        if not self.is_file():
            raise FileNotFoundError(self._relative)
        try:
            return self._tree.files[self._relative]
        except KeyError:
            raise NotFetched(
                f"{self._relative} was not fetched by this view; add it to the "
                "view's file set"
            ) from None

    def read_verified_prefix(self, count: int) -> bytes:
        """Read a prefix without buffering the full object when possible."""
        files = self._tree.files
        if isinstance(files, LazyFiles) and files.verify_on_close:
            with self.open("rb") as source:
                return source.read(count)
        return self.read_bytes()[:count]

    def read_text(
        self, encoding: str | None = "utf-8", errors: str | None = None
    ) -> str:
        """`read_bytes`, decoded."""
        return self.read_bytes().decode(encoding or "utf-8", errors or "strict")

    def open(self, mode: str = "r", encoding: str | None = None, **_: Any) -> Any:
        """A read-only in-memory file over `read_bytes`."""
        if any(flag in mode for flag in "wax+"):
            raise PermissionError("a manifest tree is written through write_text")
        files = self._tree.files
        lazy = isinstance(files, LazyFiles) and self._relative not in self._tree.edits
        if "b" in mode and lazy:
            if not self.is_file():
                raise FileNotFoundError(self._relative)
            return cast(LazyFiles, files).stream(self._relative)
        data = self.read_bytes()
        if "b" in mode:
            return io.BytesIO(data)
        return io.StringIO(data.decode(encoding or "utf-8"))

    def write_bytes(self, data: bytes) -> int:
        """Record an edit; it reaches storage only through `derive_bundle`."""
        if self.is_dir():
            raise IsADirectoryError(self._relative)
        if len(data) > SMALL_OBJECT_BYTES:
            raise ValueError(f"an edit to {self._relative} exceeds the 2 MiB cap")
        self._tree.edits[self._relative] = bytes(data)
        return len(data)

    def write_text(self, text: str, encoding: str | None = "utf-8") -> int:
        """`write_bytes` of *text* encoded."""
        return self.write_bytes(text.encode(encoding or "utf-8"))


def _matcher(patterns: Iterable[str]) -> Callable[[str], bool]:
    """A predicate matching paths against any of *patterns*."""
    globs = tuple(patterns)
    return lambda path: any(PurePosixPath(path).full_match(glob) for glob in globs)


async def load_manifest_tree(
    storage: ObjectStorage,
    digest: str,
    patterns: Iterable[str],
    *,
    caps: Mapping[str, int] | None = None,
    expand: Callable[[dict[str, bytes]], set[str]] | None = None,
    held_bytes: int = 0,
    skip_over_cap: bool = False,
) -> ManifestTree:
    """Fetch matched and named files under per-file and view limits; *held_bytes* read
    already count in the view, and *skip_over_cap* drops a file over its cap."""
    raw = await read_layer_manifest(storage, digest)
    entries = decode_layer_manifest(raw)
    read: dict[str | None, bytes] = {}
    files = await _fetch(
        storage,
        entries,
        _matcher(patterns),
        caps,
        prior={} if expand is not None or held_bytes else None,
        read=read,
        held_bytes=held_bytes,
        skip_over_cap=skip_over_cap,
    )
    if expand is not None:
        requested = set(files)
        # A named step Compose file can itself name a Dockerfile to fetch. Expansion
        # parses Compose (seconds for 256 steps), so it runs in a worker thread.
        for _ in range(2):
            named = await asyncio.to_thread(expand, files) - requested
            if not named:
                break
            requested.update(named)
            files.update(
                await _fetch(
                    storage,
                    entries,
                    named.__contains__,
                    caps,
                    prior=files,
                    read=read,
                    held_bytes=held_bytes,
                    skip_over_cap=skip_over_cap,
                )
            )
    return ManifestTree(tuple(entries), files)


def _cap_for(path: str, caps: Mapping[str, int] | None) -> int:
    """The fetch cap for *path*: its first matching pattern's, else 2 MiB."""
    if caps:
        for pattern, cap in caps.items():
            if PurePosixPath(path).full_match(pattern):
                return cap
    return SMALL_OBJECT_BYTES


async def _fetch(
    storage: ObjectStorage,
    entries: Iterable[LayerEntry],
    wanted: Callable[[str], bool],
    caps: Mapping[str, int] | None,
    *,
    prior: Mapping[str, bytes] | None = None,
    read: dict[str | None, bytes] | None = None,
    held_bytes: int = 0,
    skip_over_cap: bool = False,
) -> dict[str, bytes]:
    """The verified bytes of every wanted file entry, each under its cap; *read* holds
    the bytes already transferred by digest, shared across a tree's passes."""
    # Review finding shown invalid: four keyword-only options with defaults on a private
    # helper with two callers are not worth a state class; each is pinned by a test that
    # fails when a pass omits it (`test_task_tree.py`, held-bytes, transfer, cap cases).
    selected = [
        entry
        for entry in entries
        if not entry.directory and entry.digest is not None and wanted(entry.path)
    ]
    if skip_over_cap:
        selected = [
            entry
            for entry in selected
            if entry.size is None or entry.size <= _cap_for(entry.path, caps)
        ]
    if prior is not None:
        selected = [entry for entry in selected if entry.path not in prior]
        size = (
            held_bytes
            + sum(map(len, prior.values()))
            + sum(entry.size or 0 for entry in selected)
        )
        if size > MAX_EXPANDED_VIEW_BYTES:
            raise TooLarge(f"expanded view exceeds {MAX_EXPANDED_VIEW_BYTES} bytes")
        for entry in selected:
            cap = _cap_for(entry.path, caps)
            if entry.size is not None and entry.size > cap:
                raise TooLarge(
                    f"{entry.path} is {entry.size} bytes, over the {cap}-byte cap"
                )
    files: dict[str, bytes] = {}
    read = {} if read is None else read
    for entry in selected:
        cap = _cap_for(entry.path, caps)
        # A digest names its bytes, so a path sharing one and its size costs no second
        # transfer; an entry declaring another size reads on, and fails as corrupt.
        data = read.get(entry.digest)
        if data is None or len(data) != entry.size or len(data) > cap:
            data = read[entry.digest] = await read_entry(storage, entry, cap=cap)
        files[entry.path] = data
    return files
