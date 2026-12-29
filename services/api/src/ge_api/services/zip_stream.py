"""A `.zip` made while it is sent: one file at a time, and none read whole."""

from __future__ import annotations

import contextlib
import io
import zipfile
from collections.abc import Callable, Iterable, Iterator
from pathlib import PurePosixPath
from typing import IO

from ge_core.gcp_batch.objects import NamedObjectMissing

#: A file's path and what opens it.
Member = tuple[str, Callable[[], IO[bytes]]]


class Incomplete(Exception):
    """A download that must hold every file can't hold one of them."""


def inside_folder(path: str) -> bool:
    """Whether *path* names a file inside its folder on every OS: relative, with no
    `..` part and no backslash, which Windows unzip tools read as a separator."""
    parts = PurePosixPath(path).parts
    return (
        bool(parts)
        and not path.startswith("/")
        and ".." not in parts
        and "\\" not in path
    )


class _Drain(io.RawIOBase):
    """A write-only sink the archive writes into and the response takes from."""

    def __init__(self) -> None:
        """Start empty."""
        super().__init__()
        self._parts: list[bytes] = []

    def writable(self) -> bool:
        """Always: it only takes writes."""
        return True

    def write(self, data: bytes | bytearray | memoryview) -> int:  # type: ignore[override]
        """Hold *data* until the response takes it."""
        self._parts.append(bytes(data))
        return len(data)

    def take(self) -> bytes:
        """Everything written since the last take."""
        out = b"".join(self._parts)
        self._parts.clear()
        return out


def zipped(
    members: Iterable[Member],
    root: str,
    *,
    whole: bool = False,
    compresslevel: int | None = None,
) -> Iterator[bytes]:
    """A `.zip` of *members*, each under *root*/. A name that could leave the folder and
    a file that is gone are left out, or break off one that must be *whole*."""
    sink = _Drain()
    with zipfile.ZipFile(
        sink, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=compresslevel
    ) as archive:
        for path, opened in members:
            if not inside_folder(path):
                if whole:
                    raise Incomplete(f"a name outside its folder: {path!r}")
                continue
            try:
                handle = opened()
            except NamedObjectMissing:
                if whole:
                    raise
                continue  # removed since the listing: the rest still downloads
            with (
                contextlib.closing(handle),
                archive.open(f"{root}/{path}", "w", force_zip64=True) as member,
            ):
                while chunk := handle.read(1024 * 1024):
                    member.write(chunk)
                    if out := sink.take():
                        yield out
            if out := sink.take():
                yield out
    if out := sink.take():
        yield out
