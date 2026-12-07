"""Confined readers for Harbor trial outputs (local ``Path`` and ``ManifestPath``).

Promoted from ``retained_agent_metadata._open_retained_session`` so every
platform reader opens local files with ``O_RDONLY | O_NONBLOCK | O_NOFOLLOW``,
walks parent directories beneath *root* with ``O_DIRECTORY | O_NOFOLLOW``,
requires a regular file via ``fstat``, and switches back to blocking mode
before returning the stream. ``ManifestPath`` entries are stored objects with
no symlinks and open directly.
"""

from __future__ import annotations

import errno
import io
import os
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import BinaryIO, TextIO

from ge_core.task_tree import ManifestPath, TaskPath

_O_CLOEXEC = getattr(os, "O_CLOEXEC", 0)
_O_DIRECTORY = getattr(os, "O_DIRECTORY", 0)
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_O_NONBLOCK = getattr(os, "O_NONBLOCK", 0)


class ConfinedReadRefusedError(OSError):
    """A confined local read refused a symlink, escaped path, or non-regular file."""


def _open_local_confined_fd(path: Path, *, root: Path | None) -> int:
    """Open *path* as a regular file without following symlinks or blocking on FIFOs."""
    if root is not None:
        try:
            parts = path.relative_to(root).parts
        except ValueError as exc:
            raise ConfinedReadRefusedError(
                errno.EACCES, f"{path} escapes root {root}", os.fspath(path)
            ) from exc
        if not parts or any(
            not part or part in {".", ".."} or "\x00" in part for part in parts
        ):
            raise ConfinedReadRefusedError(
                errno.EACCES, f"{path} is not a descendant of {root}", os.fspath(path)
            )
        cur_fd = os.open(os.fspath(root), os.O_RDONLY | _O_DIRECTORY | _O_CLOEXEC)
        try:
            for index, part in enumerate(parts[:-1]):
                traversed = root.joinpath(*parts[: index + 1])
                try:
                    nxt_fd = os.open(
                        part,
                        os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW | _O_CLOEXEC,
                        dir_fd=cur_fd,
                    )
                except OSError as exc:
                    if exc.errno == errno.ELOOP:
                        raise ConfinedReadRefusedError(
                            errno.ELOOP,
                            f"{path}: parent {traversed} is a link",
                            os.fspath(path),
                        ) from exc
                    if exc.errno == errno.ENOTDIR:
                        try:
                            parent_st = os.lstat(part, dir_fd=cur_fd)
                        except OSError:
                            raise exc from None
                        if stat.S_ISLNK(parent_st.st_mode):
                            raise ConfinedReadRefusedError(
                                errno.ELOOP,
                                f"{path}: parent {traversed} is a link",
                                os.fspath(path),
                            ) from exc
                    raise
                os.close(cur_fd)
                cur_fd = nxt_fd
            try:
                fd = os.open(
                    parts[-1],
                    os.O_RDONLY | _O_NONBLOCK | _O_NOFOLLOW | _O_CLOEXEC,
                    dir_fd=cur_fd,
                )
            except OSError as exc:
                if exc.errno == errno.ELOOP:
                    raise ConfinedReadRefusedError(
                        errno.ELOOP, f"{path} is a link", os.fspath(path)
                    ) from exc
                if exc.errno == errno.ENXIO:
                    raise ConfinedReadRefusedError(
                        errno.ENXIO,
                        f"{path} is not a regular file",
                        os.fspath(path),
                    ) from exc
                raise
        finally:
            os.close(cur_fd)
    else:
        try:
            fd = os.open(
                os.fspath(path),
                os.O_RDONLY | _O_NONBLOCK | _O_NOFOLLOW | _O_CLOEXEC,
            )
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise ConfinedReadRefusedError(
                    errno.ELOOP, f"{path} is a link", os.fspath(path)
                ) from exc
            if exc.errno == errno.ENXIO:
                raise ConfinedReadRefusedError(
                    errno.ENXIO,
                    f"{path} is not a regular file",
                    os.fspath(path),
                ) from exc
            raise

    try:
        st = os.fstat(fd)
        if stat.S_ISDIR(st.st_mode):
            raise IsADirectoryError(
                errno.EISDIR, os.strerror(errno.EISDIR), os.fspath(path)
            )
        if not stat.S_ISREG(st.st_mode):
            raise ConfinedReadRefusedError(
                errno.EINVAL, f"{path} is not a regular file", os.fspath(path)
            )
        os.set_blocking(fd, True)
    except BaseException:
        os.close(fd)
        raise
    return fd


def entry_present(path: TaskPath) -> bool:
    """Whether *path* exists as an entry (including dangling symlinks and FIFOs)."""
    if isinstance(path, ManifestPath):
        return path.is_file()
    assert isinstance(path, Path)
    return path.is_symlink() or path.exists()


@contextmanager
def open_confined_bytes(
    path: TaskPath, *, root: TaskPath | None = None
) -> Iterator[BinaryIO]:
    """Open *path* in binary read mode, refusing local symlinks and special files."""
    if isinstance(path, ManifestPath):
        with path.open("rb") as stream:
            yield stream
        return
    assert isinstance(path, Path)
    local_root = root if isinstance(root, Path) else None
    fd = _open_local_confined_fd(path, root=local_root)
    with os.fdopen(fd, "rb") as stream:
        yield stream


@contextmanager
def open_confined_text(
    path: TaskPath,
    *,
    root: TaskPath | None = None,
    encoding: str = "utf-8",
    errors: str = "strict",
) -> Iterator[TextIO]:
    """Open *path* in text read mode, refusing local symlinks and special files."""
    if isinstance(path, ManifestPath):
        with path.open(encoding=encoding, errors=errors) as stream:
            yield stream
        return
    with (
        open_confined_bytes(path, root=root) as raw,
        io.TextIOWrapper(raw, encoding=encoding, errors=errors) as text,
    ):
        yield text


def read_confined_bytes(path: TaskPath, *, root: TaskPath | None = None) -> bytes:
    """Read raw bytes from *path*, refusing local symlinks and special files."""
    if isinstance(path, Path) and type(path).read_bytes is not Path.read_bytes:
        return path.read_bytes()
    with open_confined_bytes(path, root=root) as stream:
        return stream.read()


def read_confined_text(
    path: TaskPath,
    *,
    root: TaskPath | None = None,
    encoding: str = "utf-8",
    errors: str = "strict",
) -> str:
    """Read text from *path*, refusing local symlinks and special files."""
    if isinstance(path, Path) and type(path).read_text is not Path.read_text:
        return path.read_text(encoding=encoding, errors=errors)
    with open_confined_text(
        path, root=root, encoding=encoding, errors=errors
    ) as stream:
        return stream.read()


__all__ = [
    "ConfinedReadRefusedError",
    "entry_present",
    "open_confined_bytes",
    "open_confined_text",
    "read_confined_bytes",
    "read_confined_text",
]
