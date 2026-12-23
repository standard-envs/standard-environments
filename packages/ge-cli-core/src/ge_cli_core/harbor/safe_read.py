"""Confined readers for Harbor trial outputs (local ``Path`` and ``ManifestPath``).
Refuses local symlinks and non-regular files via ``O_NOFOLLOW`` and ``fstat``."""

from __future__ import annotations

import errno
import io
import os
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import BinaryIO, TextIO

from ge_cli_core.task_path import FileTooLarge, TaskPath

# 2026-10-14 (`live_trajectory.py`): 2.2 GiB peak RSS whole-reading 64 MiB;
# bounds shared finish-worker JSON whole-reads (2026-12-11 Codex P2).
MAX_INGEST_JSON_BYTES = 64 * 1024 * 1024

_O_CLOEXEC = getattr(os, "O_CLOEXEC", 0)
_O_DIRECTORY = getattr(os, "O_DIRECTORY", 0)
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_O_NONBLOCK = getattr(os, "O_NONBLOCK", 0)
# Review finding shown invalid: open(2) documents ENXIO only for FIFOs,
# missing devices and sockets, and EOPNOTSUPP only for O_TMPFILE (plus macOS
# sockets); neither is documented for a regular file opened read-only.
_NON_REGULAR_OPEN_ERRNOS = tuple(
    code for code in (errno.ENXIO, getattr(errno, "EOPNOTSUPP", None)) if code
)


class ConfinedReadRefusedError(OSError):
    """A confined local read refused a symlink, escaped path, or non-regular file."""


def resolve_chosen_root(root: Path) -> Path:
    """Resolve a caller-chosen root dir, turning symlink loops into refusal."""
    try:
        return root.resolve(strict=True)
    except FileNotFoundError:
        return root
    except (OSError, RuntimeError) as exc:
        raise ConfinedReadRefusedError(
            errno.ELOOP, f"cannot resolve root {root}: {exc}", os.fspath(root)
        ) from exc


def _open_dir_nofollow(
    target: str | os.PathLike[str],
    *,
    path: Path,
    label: str,
    dir_fd: int | None = None,
) -> int:
    """Open directory *target* without following links, refusing link errors."""
    flags = os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW | _O_CLOEXEC
    try:
        if dir_fd is None:
            return os.open(target, flags)
        return os.open(target, flags, dir_fd=dir_fd)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ConfinedReadRefusedError(
                errno.ELOOP, f"{path}: {label} is a link", os.fspath(path)
            ) from exc
        if exc.errno == errno.ENOTDIR:
            try:
                st = (
                    os.lstat(target)
                    if dir_fd is None
                    else os.lstat(target, dir_fd=dir_fd)
                )
            except OSError:
                raise exc from None
            if stat.S_ISLNK(st.st_mode):
                raise ConfinedReadRefusedError(
                    errno.ELOOP, f"{path}: {label} is a link", os.fspath(path)
                ) from exc
        raise


def _open_local_confined_fd(path: Path, *, root: Path) -> int:
    """Open *path* beneath *root* as a regular file without following links."""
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
    cur_fd = _open_dir_nofollow(os.fspath(root), path=path, label=f"root {root}")
    try:
        for index, part in enumerate(parts[:-1]):
            traversed = root.joinpath(*parts[: index + 1])
            nxt_fd = _open_dir_nofollow(
                part, path=path, label=f"parent {traversed}", dir_fd=cur_fd
            )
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
            if exc.errno in _NON_REGULAR_OPEN_ERRNOS:
                raise ConfinedReadRefusedError(
                    exc.errno,
                    f"{path} is not a regular file",
                    os.fspath(path),
                ) from exc
            raise
    finally:
        os.close(cur_fd)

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
    if not isinstance(path, Path):
        return path.is_file()
    return path.is_symlink() or path.exists()


def linked_path(root: Path, relative: str) -> bool:
    """Match the repository walk, which never descends into a directory link."""
    current = root
    for part in Path(relative).parts:
        current = current / part
        if current.is_symlink():
            return True
    return False


@contextmanager
def open_confined_bytes(path: TaskPath, *, root: TaskPath | None) -> Iterator[BinaryIO]:
    """Open *path* in binary read mode, refusing local symlinks and special files."""
    if not isinstance(path, Path):
        with path.open("rb") as stream:
            yield stream
        return
    if not isinstance(root, Path):
        raise TypeError(f"local confined read requires a Path root: {path}")
    fd = _open_local_confined_fd(path, root=root)
    with os.fdopen(fd, "rb") as stream:
        yield stream


@contextmanager
def open_confined_text(
    path: TaskPath,
    *,
    root: TaskPath | None,
    encoding: str = "utf-8",
    errors: str = "strict",
) -> Iterator[TextIO]:
    """Open *path* in text read mode, refusing local symlinks and special files."""
    if not isinstance(path, Path):
        with path.open(encoding=encoding, errors=errors) as stream:
            yield stream
        return
    with (
        open_confined_bytes(path, root=root) as raw,
        io.TextIOWrapper(raw, encoding=encoding, errors=errors) as text,
    ):
        yield text


def read_confined_bytes(
    path: TaskPath,
    *,
    root: TaskPath | None,
    max_bytes: int | None = None,
) -> bytes:
    """Read raw bytes from *path*, refusing links, special files, or bytes past
    *max_bytes* when given."""
    if max_bytes is None:
        with open_confined_bytes(path, root=root) as stream:
            return stream.read()
    if not isinstance(path, Path) and path.stat().st_size > max_bytes:
        raise FileTooLarge(f"{path} exceeds {max_bytes} bytes")
    with open_confined_bytes(path, root=root) as stream:
        if isinstance(path, Path) and os.fstat(stream.fileno()).st_size > max_bytes:
            raise FileTooLarge(f"{path} exceeds {max_bytes} bytes")
        data = stream.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise FileTooLarge(f"{path} exceeds {max_bytes} bytes")
    return data


def read_confined_text(
    path: TaskPath,
    *,
    root: TaskPath | None,
    encoding: str = "utf-8",
    errors: str = "strict",
) -> str:
    """Read text from *path*, refusing local symlinks and special files."""
    with open_confined_text(
        path, root=root, encoding=encoding, errors=errors
    ) as stream:
        return stream.read()


__all__ = [
    "ConfinedReadRefusedError",
    "MAX_INGEST_JSON_BYTES",
    "entry_present",
    "linked_path",
    "open_confined_bytes",
    "open_confined_text",
    "read_confined_bytes",
    "read_confined_text",
    "resolve_chosen_root",
]
