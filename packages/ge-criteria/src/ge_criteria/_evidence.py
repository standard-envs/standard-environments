"""Path rules that keep an agent's output from borrowing the verifier's files.

Judge evidence and programmatic criteria share them, so a rule changes once.
"""

from __future__ import annotations

import contextlib
import errno
import os
import shutil
import stat
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any, BinaryIO, cast

# Kernel MAXSYMLINKS (40) ELOOP bound (2026-12-01, STA-147): prevents O(2^n)
# non-cyclic symlink DAG expansions (e.g. l0 -> ., l_n -> l_{n-1}/l_{n-1}).
# Note: CLAUDE.md Code rule 12 requires naming the incident and date beside a cap,
# so a request to strip that metadata stands answered here rather than removed.
_MAX_SYMLINKS = 40


class NotRegularFileError(OSError):
    """Raised when an evidence or artifact path is not a regular file."""


class _BorrowedBinaryStream:
    """Non-closing seekable binary view over an already-open artifact handle."""

    # Note: io.TextIOWrapper duck-types readable/seekable/writable/read1/seek/tell
    # without inheriting BufferedIOBase (verified on CSV/TXT/JSON/DB readers).

    def __init__(self, handle: BinaryIO) -> None:
        """Wrap *handle* and rewind to byte zero for a streaming parser."""
        self._handle = handle
        self._handle.seek(0)

    @property
    def closed(self) -> bool:
        """Report open so parsers do not treat the borrowed fd as closed."""
        return False

    def readable(self) -> bool:
        """Whether the underlying descriptor is readable."""
        return self._handle.readable()

    def seekable(self) -> bool:
        """Whether the underlying descriptor supports seeking."""
        return self._handle.seekable()

    def writable(self) -> bool:
        """Artifact descriptors are opened read-only."""
        return False

    def read(self, size: int = -1) -> bytes:
        """Read up to *size* bytes from the verified descriptor."""
        return self._handle.read(size)

    def read1(self, size: int = -1) -> bytes:
        """Read up to *size* bytes in a single underlying read."""
        read1 = getattr(self._handle, "read1", None)
        return read1(size) if read1 is not None else self._handle.read(size)

    def readinto(self, buffer: Any) -> int:
        """Read bytes directly into *buffer* without extra allocation."""
        readinto = getattr(self._handle, "readinto", None)
        if readinto is not None:
            return readinto(buffer)
        data = self._handle.read(len(buffer))
        n = len(data)
        buffer[:n] = data
        return n

    def readline(self, size: int = -1) -> bytes:
        """Read one line from the verified descriptor."""
        return self._handle.readline(size)

    def seek(self, offset: int, whence: int = 0) -> int:
        """Seek the underlying descriptor."""
        return self._handle.seek(offset, whence)

    def tell(self) -> int:
        """Return current byte offset in the underlying descriptor."""
        return self._handle.tell()

    def flush(self) -> None:
        """No-op flush for read-only streams."""

    def close(self) -> None:
        """Keep the underlying descriptor open until ``OpenedArtifact.close``."""

    def __iter__(self) -> Iterator[bytes]:
        """Yield lines from the underlying descriptor."""
        return iter(self._handle)

    def __getattr__(self, name: str) -> Any:
        """Delegate remaining stream attributes to the open handle."""
        return getattr(self._handle, name)


class OpenedArtifact:
    """Already-open regular file or rubric reference handle, never reopened by path."""

    def __init__(
        self,
        path: Path,
        handle: BinaryIO,
        *,
        root_fd: int | None = None,
        resolved_root: Path | None = None,
    ) -> None:
        """Bind *path* metadata to its verified *handle* and optional pinned root."""
        self.path = path
        self._handle: BinaryIO | None = handle
        self._root_fd = root_fd
        self._resolved_root = resolved_root

    @property
    def root_fd(self) -> int | None:
        """Pinned workspace directory descriptor, if retained from validation."""
        return self._root_fd

    @property
    def resolved_root(self) -> Path | None:
        """Resolved root paired with :attr:`root_fd`, if retained."""
        return self._resolved_root

    def _require_handle(self) -> BinaryIO:
        """Return the open handle or raise if already closed."""
        if self._handle is None:
            raise ValueError(f"artifact handle already closed: {self.path}")
        return self._handle

    @property
    def name(self) -> str:
        """Base filename of the resolved path."""
        return self.path.name

    @property
    def suffix(self) -> str:
        """Suffix of the resolved path."""
        return self.path.suffix

    def stat_key(self) -> tuple[int, int, int, int, int]:
        """Identity key ``(dev, ino, mtime_ns, ctime_ns, size)`` from ``fstat``."""
        st = os.fstat(self._require_handle().fileno())
        return (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_ctime_ns, st.st_size)

    def read_bytes(self) -> bytes:
        """Return bytes read directly from the open descriptor without caching."""
        handle = self._require_handle()
        handle.seek(0)
        return handle.read()

    def stream(self) -> BinaryIO:
        """Return a rewound non-closing stream backed directly by the open fd."""
        return cast(BinaryIO, _BorrowedBinaryStream(self._require_handle()))

    def temp_copy(self, temp_dir: Path, *, filename: str | None = None) -> Path:
        """Stream verified bytes inside *temp_dir* for path-only engines."""
        handle = self._require_handle()
        destination = temp_dir / (filename or f"artifact{self.path.suffix}")
        handle.seek(0)
        with destination.open("wb") as out_handle:
            shutil.copyfileobj(handle, out_handle)
        return destination

    def close(self) -> None:
        """Close the underlying artifact and pinned-root file descriptors."""
        try:
            if self._handle is not None:
                try:
                    self._handle.close()
                finally:
                    self._handle = None
        finally:
            if self._root_fd is not None:
                fd = self._root_fd
                self._root_fd = None
                self._resolved_root = None
                os.close(fd)

    def __enter__(self) -> OpenedArtifact:
        """Enter the artifact context and return this handle wrapper."""
        return self

    def __exit__(self, *_exc: object) -> None:
        """Close the open descriptor on context exit."""
        self.close()


def _relative_to_root(
    path: Path,
    resolved_root: Path,
    raw_root: Path,
    *,
    root_fd: int | None = None,
) -> Path:
    """Compute *path* relative to *root* while preserving ``..`` after symlinks."""
    raw_abs = path.absolute()
    raw_root_abs = raw_root.absolute()
    if raw_abs.is_relative_to(raw_root_abs):
        return raw_abs.relative_to(raw_root_abs)
    # Callers may pass a resolved root alongside an unresolved path; match root
    # inode before any '..' so '..' runs against dir_fd after symlinks.
    parts = raw_abs.parts
    dotdot = parts.index("..") if ".." in parts else len(parts)
    root_stat = os.fstat(root_fd) if root_fd is not None else os.stat(resolved_root)
    for idx in range(dotdot, 0, -1):
        prefix = Path(*parts[:idx])
        try:
            anc_stat = os.stat(prefix)
        except OSError:
            continue
        if (anc_stat.st_dev, anc_stat.st_ino) == (
            root_stat.st_dev,
            root_stat.st_ino,
        ):
            return Path(*parts[idx:])
    # Review (correctness), shown invalid: external aliases outside root (e.g.
    # /tmp/alias -> workspace/sub) rely on an unpinned prefix, so anchored opens
    # intentionally refuse them.
    raise NotRegularFileError("path escapes its allowed artifact root")


def _dir_open_flags() -> tuple[int, int, int]:
    """Return ``(dir_nofollow, search_only_flags, search_nofollow)`` flags."""
    dir_flag = getattr(os, "O_DIRECTORY", 0)
    nofollow_flag = getattr(os, "O_NOFOLLOW", 0)
    search_only = getattr(os, "O_PATH", getattr(os, "O_SEARCH", os.O_RDONLY))
    return (
        os.O_RDONLY | dir_flag | nofollow_flag,
        search_only | dir_flag,
        search_only | dir_flag | nofollow_flag,
    )


def _open_leaf_from_fd(leaf: str, dir_fd: int, flags: int) -> BinaryIO:
    """Open regular *leaf* directly from anchored *dir_fd* and verify ``fstat``."""
    metadata = os.lstat(leaf, dir_fd=dir_fd)
    if not stat.S_ISREG(metadata.st_mode):
        raise NotRegularFileError("path is not a regular file")
    descriptor = os.open(leaf, flags, dir_fd=dir_fd)
    try:
        handle = os.fdopen(descriptor, "rb")
    except BaseException:
        os.close(descriptor)
        raise
    try:
        fd_stat = os.fstat(handle.fileno())
        if not stat.S_ISREG(fd_stat.st_mode):
            raise NotRegularFileError("path is not a regular file")
    except BaseException:
        handle.close()
        raise
    return handle


@contextlib.contextmanager
def open_root_dir(root: Path) -> Iterator[tuple[Path, int]]:
    """Pin *root* directory descriptor via ``O_NOFOLLOW`` across every ancestor."""
    resolved_root = root.resolve(strict=True)
    if is_reference_path(resolved_root):
        raise NotRegularFileError("benchmark reference paths are not evidence")
    dir_nofollow, search_flags, search_nofollow = _dir_open_flags()
    segments = resolved_root.parts[1:]
    root_fd = os.open(resolved_root.anchor, search_flags if segments else dir_nofollow)
    try:
        for idx, seg in enumerate(segments):
            step_flags = dir_nofollow if idx == len(segments) - 1 else search_nofollow
            try:
                next_fd = os.open(seg, step_flags, dir_fd=root_fd)
            except OSError as exc:
                if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                    raise NotRegularFileError(
                        "path escapes its allowed artifact root"
                    ) from exc
                raise
            os.close(root_fd)
            root_fd = next_fd
        root_lstat = os.stat(resolved_root, follow_symlinks=False)
        root_fstat = os.fstat(root_fd)
        if (root_fstat.st_dev, root_fstat.st_ino) != (
            root_lstat.st_dev,
            root_lstat.st_ino,
        ):
            raise NotRegularFileError("path escapes its allowed artifact root")
        yield resolved_root, root_fd
    finally:
        os.close(root_fd)


@contextlib.contextmanager
def _walk_to_parent(
    path: Path,
    root: Path,
    *,
    root_fd: int | None = None,
    resolved_root: Path | None = None,
) -> Iterator[tuple[int, str, Path, list[str]]]:
    """Walk *path* from pinned *root* via ``dir_fd`` to ``(parent_fd, leaf)``."""
    with contextlib.ExitStack() as stack:
        if root_fd is None:
            resolved, pinned_fd = stack.enter_context(open_root_dir(root))
        else:
            resolved = (
                resolved_root
                if resolved_root is not None
                else root.resolve(strict=False)
            )
            pinned_fd = root_fd
        rel_path = _relative_to_root(path, resolved, root, root_fd=pinned_fd)
        if not rel_path.parts:
            raise NotRegularFileError("path is not a regular file")

        _dir_nofollow, _search_flags, search_nofollow = _dir_open_flags()
        fd_stack: list[tuple[int, str | None]] = [(os.dup(pinned_fd), None)]
        pending: list[str | tuple[str, tuple[int, int]]] = list(rel_path.parts)
        active_symlinks: set[tuple[int, int]] = set()
        followed = 0
        try:
            while len(pending) > 1:
                item = pending.pop(0)
                if isinstance(item, tuple):
                    active_symlinks.discard(item[1])
                    continue
                seg = item
                if seg in ("", "."):
                    continue
                if seg == "..":
                    if len(fd_stack) <= 1:
                        raise NotRegularFileError(
                            "path escapes its allowed artifact root"
                        )
                    popped_fd, _ = fd_stack.pop()
                    os.close(popped_fd)
                    continue
                cur_fd = fd_stack[-1][0]
                try:
                    next_fd = os.open(seg, search_nofollow, dir_fd=cur_fd)
                except OSError as exc:
                    if exc.errno not in (errno.ELOOP, errno.ENOTDIR, errno.EMLINK):
                        raise
                    link_stat = os.lstat(seg, dir_fd=cur_fd)
                    if not stat.S_ISLNK(link_stat.st_mode):
                        raise NotRegularFileError("path is not a regular file") from exc
                    link_id = (link_stat.st_dev, link_stat.st_ino)
                    followed += 1
                    if link_id in active_symlinks or followed > _MAX_SYMLINKS:
                        raise NotRegularFileError(
                            "symbolic link loop while opening path"
                        ) from exc
                    active_symlinks.add(link_id)
                    try:
                        target = Path(os.readlink(seg, dir_fd=cur_fd))
                    except OSError as readlink_exc:
                        if readlink_exc.errno == errno.EINVAL:
                            raise NotRegularFileError(
                                "path is not a regular file"
                            ) from readlink_exc
                        raise
                    end_marker: tuple[str, tuple[int, int]] = ("_END_SYMLINK", link_id)
                    if target.is_absolute():
                        rel_target = _relative_to_root(
                            target, resolved, resolved, root_fd=pinned_fd
                        ).parts
                        while len(fd_stack) > 1:
                            popped_fd, _ = fd_stack.pop()
                            os.close(popped_fd)
                        pending = [*rel_target, end_marker, *pending]
                    else:
                        pending = [*target.parts, end_marker, *pending]
                    continue
                fd_stack.append((next_fd, seg))
                rel_names = [name for _, name in fd_stack[1:] if name is not None]
                if is_reference_path(resolved.joinpath(*rel_names)):
                    raise NotRegularFileError(
                        "benchmark reference paths are not evidence"
                    )

            leaf = pending[0]
            if not isinstance(leaf, str) or leaf in ("", ".", ".."):
                raise NotRegularFileError("path is not a regular file")
            rel_names = [name for _, name in fd_stack[1:] if name is not None]
            if is_reference_path(resolved.joinpath(*rel_names, leaf)):
                raise NotRegularFileError("benchmark reference paths are not evidence")
            yield fd_stack[-1][0], leaf, resolved, rel_names
        finally:
            for fd, _ in reversed(fd_stack):
                os.close(fd)


def open_regular(
    path: Path,
    *,
    root: Path,
    root_fd: int | None = None,
    resolved_root: Path | None = None,
) -> BinaryIO:
    """Open *path* under *root* with ``O_NOFOLLOW`` and ``fstat`` ``S_ISREG``."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with _walk_to_parent(path, root, root_fd=root_fd, resolved_root=resolved_root) as (
        parent_fd,
        leaf,
        _resolved,
        _rel_names,
    ):
        return _open_leaf_from_fd(leaf, parent_fd, flags)


@contextlib.contextmanager
def open_subdirectory_at(
    dir_fd: int, name: str, resolved_parent: Path
) -> Iterator[tuple[int, Path]]:
    """Open regular directory *name* inside pinned *dir_fd* without following links."""
    target = resolved_parent / name
    if is_reference_path(target):
        raise NotRegularFileError("benchmark reference paths are not evidence")
    dir_nofollow, _search_flags, _search_nofollow = _dir_open_flags()
    meta = os.lstat(name, dir_fd=dir_fd)
    if stat.S_ISLNK(meta.st_mode) or not stat.S_ISDIR(meta.st_mode):
        raise NotRegularFileError("path is not a regular directory")
    try:
        sub_fd = os.open(name, dir_nofollow, dir_fd=dir_fd)
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR):
            raise NotRegularFileError("path is not a regular directory") from exc
        raise
    try:
        sub_stat = os.fstat(sub_fd)
        if not stat.S_ISDIR(sub_stat.st_mode) or (
            sub_stat.st_dev,
            sub_stat.st_ino,
        ) != (meta.st_dev, meta.st_ino):
            raise NotRegularFileError("path is not a regular directory")
        yield sub_fd, target
    finally:
        os.close(sub_fd)


@contextlib.contextmanager
def open_directory(
    path: Path,
    *,
    root: Path,
    root_fd: int | None = None,
    resolved_root: Path | None = None,
) -> Iterator[tuple[int, Path]]:
    """Open regular directory *path* under *root* without following a leaf link."""
    with (
        _walk_to_parent(path, root, root_fd=root_fd, resolved_root=resolved_root) as (
            parent_fd,
            leaf,
            resolved,
            rel_names,
        ),
        open_subdirectory_at(
            parent_fd, leaf, resolved.joinpath(*rel_names)
        ) as opened_dir,
    ):
        yield opened_dir


def open_regular_at(dir_fd: int, name: str, resolved_parent: Path) -> BinaryIO:
    """Open regular *name* directly inside pinned *dir_fd* with ``O_NOFOLLOW``."""
    if is_reference_path(resolved_parent / name):
        raise NotRegularFileError("benchmark reference paths are not evidence")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    return _open_leaf_from_fd(name, dir_fd, flags)


@contextlib.contextmanager
def private_temp_dir() -> Iterator[Path]:
    """Yield a mode-0700 temporary directory under Python's temp root and delete it."""
    with tempfile.TemporaryDirectory(prefix="ge-criteria-") as temp_dir:
        os.chmod(temp_dir, 0o700)
        yield Path(temp_dir)


def is_reference_path(path: Path) -> bool:
    """Whether a resolved path is inside the verifier's benchmark reference."""
    parts = path.parts
    return any(
        parts[index : index + 2] == ("tests", "reference")
        for index in range(len(parts) - 1)
    )


def allowed_root(path: Path, workspace: Path) -> Path:
    """Judge evidence's root: the workspace, else the path's own folder."""
    workspace = workspace.absolute()
    lexical = path.absolute()
    if lexical.is_relative_to(workspace):
        return workspace.resolve(strict=False)
    return lexical.parent.resolve(strict=False)


def refusal(path: Path, root: Path) -> str | None:
    """Why *path* is not agent evidence under *root*, or ``None``."""
    try:
        # Only the leaf is tested: a linked folder that stays in the root is harmless,
        # and one that leaves it or reaches tests/reference fails below.
        if path.is_symlink():
            return "symbolic links are not allowed"
        resolved = path.resolve(strict=False)
    except OSError as exc:
        return type(exc).__name__
    if not resolved.is_relative_to(root):
        return "path escapes its allowed artifact root"
    # The whole resolved path is tested on purpose: output under tests/reference is
    # the answer key even when the workspace itself sits there, as for judge evidence.
    if is_reference_path(resolved):
        return "benchmark reference paths are not evidence"
    return None


def artifact_refusal(path: Path, workspace: Path) -> str | None:
    """Why *path* is not a usable agent artifact in *workspace*, or ``None``."""
    # Unlike judge evidence, an artifact never gets its own folder as the root.
    reason = refusal(path, workspace.resolve(strict=False))
    if reason is not None:
        return reason
    # Hard links are not refused, as for judge evidence: a link count above one does
    # not show the file is borrowed.
    try:
        # Pre-open screen only; callers open the verified file once through
        # open_regular (O_NOFOLLOW + fstat S_ISREG) so a swap closes the window.
        if not stat.S_ISREG(path.lstat().st_mode):
            return "path is not a regular file"
    except OSError as exc:
        return type(exc).__name__
    return None
