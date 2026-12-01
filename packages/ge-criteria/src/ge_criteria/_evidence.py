"""Path rules that keep an agent's output from borrowing the verifier's files.

Judge evidence and programmatic criteria share them, so a rule changes once.
"""

from __future__ import annotations

import contextlib
import errno
import io
import os
import shutil
import stat
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import BinaryIO


class NotRegularFileError(OSError):
    """Raised when an evidence or artifact path is not a regular file."""


class OpenedArtifact:
    """Already-open regular file or rubric reference handle, never reopened by path."""

    def __init__(self, path: Path, handle: BinaryIO) -> None:
        """Bind *path* metadata to its verified open binary *handle*."""
        self.path = path
        self._handle: BinaryIO | None = handle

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

    def bytes_io(self) -> io.BytesIO:
        """Return an independent seekable stream over the verified bytes."""
        return io.BytesIO(self.read_bytes())

    def temp_copy(self, temp_dir: Path, *, filename: str | None = None) -> Path:
        """Stream verified bytes inside *temp_dir* for path-only engines."""
        handle = self._require_handle()
        destination = temp_dir / (filename or f"artifact{self.path.suffix}")
        handle.seek(0)
        with destination.open("wb") as out_handle:
            shutil.copyfileobj(handle, out_handle)
        return destination

    def close(self) -> None:
        """Close the underlying file descriptor."""
        if self._handle is not None:
            try:
                self._handle.close()
            finally:
                self._handle = None

    def __enter__(self) -> OpenedArtifact:
        """Enter the artifact context and return this handle wrapper."""
        return self

    def __exit__(self, *_exc: object) -> None:
        """Close the open descriptor on context exit."""
        self.close()


def _relative_to_root(path: Path, resolved_root: Path, raw_root: Path) -> Path:
    """Compute *path* relative to *root* while preserving ``..`` after symlinks."""
    raw_abs = path.absolute()
    raw_root_abs = raw_root.absolute()
    if raw_abs.is_relative_to(raw_root_abs):
        return raw_abs.relative_to(raw_root_abs)
    # Callers may pass an already-resolved root (e.g. /private/var on macOS)
    # alongside an unresolved path (/var); match root inode before any '..'
    # segment so later '..' hops run against dir_fd after symlink resolution.
    parts = raw_abs.parts
    dotdot = parts.index("..") if ".." in parts else len(parts)
    root_stat = os.stat(resolved_root)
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
    raise NotRegularFileError("path escapes its allowed artifact root")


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


def _open_anchored(path: Path, root: Path, flags: int) -> BinaryIO:
    """Walk *path* from *root* via ``dir_fd`` with ``O_NOFOLLOW`` per segment."""
    resolved_root = root.resolve(strict=True)
    if is_reference_path(resolved_root):
        raise NotRegularFileError("benchmark reference paths are not evidence")
    rel_path = _relative_to_root(path, resolved_root, root)
    if not rel_path.parts:
        raise NotRegularFileError("path is not a regular file")

    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    dir_nofollow = dir_flags | getattr(os, "O_NOFOLLOW", 0)
    root_fd = os.open(resolved_root, dir_flags)
    fd_stack: list[tuple[int, str | None]] = [(root_fd, None)]
    pending = list(rel_path.parts)
    seen_symlinks: set[tuple[int, int]] = set()
    try:
        while len(pending) > 1:
            seg = pending.pop(0)
            if seg in ("", "."):
                continue
            if seg == "..":
                if len(fd_stack) <= 1:
                    raise NotRegularFileError("path escapes its allowed artifact root")
                popped_fd, _ = fd_stack.pop()
                os.close(popped_fd)
                continue
            cur_fd = fd_stack[-1][0]
            try:
                next_fd = os.open(seg, dir_nofollow, dir_fd=cur_fd)
            except OSError as exc:
                if exc.errno not in (errno.ELOOP, errno.ENOTDIR, errno.EMLINK):
                    raise
                link_stat = os.lstat(seg, dir_fd=cur_fd)
                if not stat.S_ISLNK(link_stat.st_mode):
                    raise NotRegularFileError("path is not a regular file") from exc
                link_id = (link_stat.st_dev, link_stat.st_ino)
                if link_id in seen_symlinks:
                    raise NotRegularFileError(
                        "symbolic link loop while opening path"
                    ) from exc
                seen_symlinks.add(link_id)
                target = Path(os.readlink(seg, dir_fd=cur_fd))
                if target.is_absolute():
                    target_abs = Path(os.path.abspath(target))
                    if not target_abs.is_relative_to(resolved_root):
                        raise NotRegularFileError(
                            "path escapes its allowed artifact root"
                        ) from exc
                    while len(fd_stack) > 1:
                        popped_fd, _ = fd_stack.pop()
                        os.close(popped_fd)
                    rel_target = target_abs.relative_to(resolved_root).parts
                    pending = list(rel_target) + pending
                else:
                    pending = list(target.parts) + pending
                continue
            fd_stack.append((next_fd, seg))
            rel_names = [name for _, name in fd_stack[1:] if name is not None]
            if is_reference_path(resolved_root.joinpath(*rel_names)):
                raise NotRegularFileError("benchmark reference paths are not evidence")

        leaf = pending[0]
        if leaf in ("", ".", ".."):
            raise NotRegularFileError("path is not a regular file")
        rel_names = [name for _, name in fd_stack[1:] if name is not None]
        if is_reference_path(resolved_root.joinpath(*rel_names, leaf)):
            raise NotRegularFileError("benchmark reference paths are not evidence")
        return _open_leaf_from_fd(leaf, fd_stack[-1][0], flags)
    finally:
        for fd, _ in reversed(fd_stack):
            os.close(fd)


def open_regular(path: Path, *, root: Path | None = None) -> BinaryIO:
    """Open *path* with ``O_NOFOLLOW`` and verify ``fstat`` reports a regular file."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    if root is not None:
        return _open_anchored(path, root, flags)

    # Reject special inodes before open and repeat on the descriptor so a swap
    # cannot turn a reviewed path into a symlink or blocking FIFO unnoticed.
    metadata = path.lstat()
    if not stat.S_ISREG(metadata.st_mode):
        raise NotRegularFileError("path is not a regular file")
    descriptor = os.open(path, flags)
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
def private_temp_dir() -> Iterator[Path]:
    """Yield a private temporary folder outside any workspace and remove it on exit."""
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
