"""Memoize pure import extraction within one selection and across local processes."""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import tempfile
from collections.abc import Callable
from contextlib import suppress
from contextvars import ContextVar, Token
from pathlib import Path
from types import TracebackType
from typing import Any

_ACTIVE: ContextVar[ImportCache | None] = ContextVar("import_cache", default=None)


class ImportCache:
    """A lazy, content-addressed cache whose writes cannot fail a selection."""

    def __init__(
        self,
        path: Path | Callable[[], Path],
        fingerprint: bytes | Callable[[], bytes],
    ) -> None:
        """Accept lazy providers so unused selections do no cache I/O."""
        self._path_input = path
        self._fingerprint_input = fingerprint
        self._path: Path | None = None
        self._fingerprint: str | None = None
        self._loaded: dict[str, Any] | None = None
        self._used: dict[str, list[str]] = {}
        self._token: Token[ImportCache | None] | None = None

    def __enter__(self) -> ImportCache:
        """Activate this cache only for the current selection context."""
        self._token = _ACTIVE.set(self)
        return self

    def __exit__(
        self,
        _kind: type[BaseException] | None,
        _error: BaseException | None,
        _traceback: TracebackType | None,
    ) -> None:
        """Publish used entries and restore the enclosing selection context."""
        try:
            self._write()
        finally:
            if self._token is not None:
                _ACTIVE.reset(self._token)

    def _load(self) -> None:
        """Read valid cache data once; absent or malformed data requires parsing."""
        self._loaded = {}
        try:
            self._path = (
                self._path_input() if callable(self._path_input) else self._path_input
            )
            fingerprint = (
                self._fingerprint_input()
                if callable(self._fingerprint_input)
                else self._fingerprint_input
            )
            self._fingerprint = hashlib.sha256(
                fingerprint + b"\0" + sys.version.encode()
            ).hexdigest()
            payload = json.loads(self._path.read_text(encoding="utf-8"))
            if (
                type(payload) is dict
                and type(payload.get("version")) is int
                and payload["version"] == 1
                and type(payload.get("entries")) is dict
            ):
                self._loaded = payload["entries"]
        except (OSError, ValueError, RecursionError, subprocess.SubprocessError):
            pass

    def get(
        self,
        source: str,
        package: str,
        parser: Callable[[str, str], frozenset[str]],
    ) -> frozenset[str]:
        """Reuse names only for identical source, package, Python, and extractor."""
        if self._loaded is None:
            self._load()
        if self._fingerprint is None or self._loaded is None:
            return parser(source, package)
        key = hashlib.sha256(
            json.dumps(
                [self._fingerprint, source, package], separators=(",", ":")
            ).encode()
        ).hexdigest()
        names = self._loaded.get(key)
        if type(names) is list and all(type(name) is str for name in names):
            result = frozenset(names)
        else:
            result = parser(source, package)
        self._used[key] = sorted(result)
        return result

    def _write(self) -> None:
        """Publish complete private files; lost concurrent entries only reparse."""
        if not self._used or self._path is None:
            return
        if self._loaded is not None and all(
            self._loaded.get(key) == names for key, names in self._used.items()
        ):
            return
        temporary: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=self._path.parent,
                prefix=f".{self._path.name}.",
                delete=False,
            ) as output:
                temporary = Path(output.name)
                json.dump(
                    {"version": 1, "entries": self._used}, output, separators=(",", ":")
                )
            temporary.replace(self._path)
        except OSError:
            pass
        finally:
            if temporary is not None:
                with suppress(OSError):
                    temporary.unlink(missing_ok=True)


def cached_imports(
    source: str,
    package: str,
    parser: Callable[[str, str], frozenset[str]],
) -> frozenset[str]:
    """Use the active selection cache, keeping standalone parser calls independent."""
    current = _ACTIVE.get()
    return (
        current.get(source, package, parser)
        if current is not None
        else parser(source, package)
    )
