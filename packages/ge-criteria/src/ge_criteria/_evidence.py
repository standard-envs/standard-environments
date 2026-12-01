"""Path rules that keep an agent's output from borrowing the verifier's files.

Judge evidence and programmatic criteria share them, so a rule changes once.
"""

from __future__ import annotations

import contextlib
import io
import os
import stat
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import BinaryIO

_PRIVATE_TMP_ROOT = Path.home() / ".cache" / "ge-criteria" / "tmp"


class NotRegularFileError(OSError):
    """Raised when an evidence or artifact path is not a regular file."""


class OpenedArtifact:
    """Already-open regular file or rubric reference handle, never reopened by path."""

    def __init__(self, path: Path, handle: BinaryIO) -> None:
        self.path = path
        self._handle: BinaryIO | None = handle
        self._cached_bytes: bytes | None = None

    @property
    def name(self) -> str:
        """Base filename of the resolved path."""
        return self.path.name

    @property
    def suffix(self) -> str:
        """Suffix of the resolved path."""
        return self.path.suffix

    def read_bytes(self) -> bytes:
        """Return bytes read once from the open descriptor."""
        if self._cached_bytes is None:
            if self._handle is None:
                raise ValueError(f"artifact handle already closed: {self.path}")
            self._handle.seek(0)
            self._cached_bytes = self._handle.read()
        return self._cached_bytes

    def bytes_io(self) -> io.BytesIO:
        """Return an independent seekable stream over the verified bytes."""
        return io.BytesIO(self.read_bytes())

    def temp_copy(self, temp_dir: Path, *, filename: str | None = None) -> Path:
        """Write verified bytes inside *temp_dir* for path-only engines."""
        destination = temp_dir / (filename or f"artifact{self.path.suffix}")
        destination.write_bytes(self.read_bytes())
        return destination

    def close(self) -> None:
        """Close the underlying file descriptor."""
        if self._handle is not None:
            try:
                self._handle.close()
            finally:
                self._handle = None

    def __enter__(self) -> OpenedArtifact:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()


def open_regular(path: Path, *, root: Path | None = None) -> BinaryIO:
    """Open *path* with ``O_NOFOLLOW`` and verify ``fstat`` reports a regular file."""
    # Reject special inodes before open and repeat on the descriptor so a swap
    # cannot turn a reviewed path into a symlink or blocking FIFO unnoticed.
    metadata = path.lstat()
    if not stat.S_ISREG(metadata.st_mode):
        raise NotRegularFileError("path is not a regular file")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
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
        if root is not None:
            resolved = path.resolve(strict=True)
            resolved_root = root.resolve(strict=False)
            if not resolved.is_relative_to(resolved_root):
                raise NotRegularFileError("path escapes its allowed artifact root")
            if is_reference_path(resolved):
                raise NotRegularFileError("benchmark reference paths are not evidence")
            resolved_stat = os.stat(resolved, follow_symlinks=False)
            if (fd_stat.st_dev, fd_stat.st_ino) != (
                resolved_stat.st_dev,
                resolved_stat.st_ino,
            ):
                raise NotRegularFileError("path changed while opening")
    except BaseException:
        handle.close()
        raise
    return handle


@contextlib.contextmanager
def private_temp_dir() -> Iterator[Path]:
    """Yield a private temporary folder outside any workspace and remove it on exit."""
    _PRIVATE_TMP_ROOT.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.TemporaryDirectory(dir=_PRIVATE_TMP_ROOT, prefix="ge-") as temp_dir:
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
