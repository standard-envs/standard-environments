"""The `pathlib.Path` calls task readers make, as one Protocol a disk path and a
stored task tree both satisfy, and the error for a file over a reader's cap."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import PurePath
from typing import Any, Protocol, Self


class FileTooLarge(OSError):
    """A stored file over its reader's cap, refused before any transfer; an
    `OSError` so readers treat it as they treat an unreadable file on disk."""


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
