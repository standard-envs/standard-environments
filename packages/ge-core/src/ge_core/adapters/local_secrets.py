"""Filesystem secret store -- mode-0600 files under the data directory.

The local half of the `SecretStore` port. One file per secret, named by a
random reference that carries no information about its contents, in a directory
the process owner alone can traverse.

Three things are deliberate and each closes a specific hole:

* **`0o700` on the directory, `0o600` on the file, set at creation** -- via
  `os.open(..., mode=)` and a `mkdir` that is chmod'd afterwards, because
  `mkdir(mode=)` is masked by the process umask and would silently produce
  `0o755` on a default umask. A world-readable secret directory is the whole
  failure mode this adapter exists to avoid.
* **Write-then-rename** -- a crash mid-write leaves a temp file, never a
  truncated secret that resolves to half a token and fails inside a container
  with an authentication error nobody can explain.
* **One persistent non-secret lock beside the store** -- writes and deletion
  serialize across worker processes without polluting material enumeration.
* **The reference is validated on every read.** `get("../../etc/passwd")`
  reaching a `Path` join is an arbitrary-file-read; the reference format is
  checked against a regex rather than sanitised, because sanitising means
  guessing what the caller meant and refusing means they were wrong.

The cloud adapter stores a KMS/Secret Manager resource name instead and shares
nothing but the protocol -- which is the point of having a protocol.
"""

from __future__ import annotations

import asyncio
import fcntl
import hashlib
import os
import re
import secrets as _secrets
from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from pathlib import Path

from ge_core.ports.secrets import SecretNotFound

__all__ = ["LocalFileSecretStore"]

#: `file:<32 hex>`. Prefixed so a reference names its backend: a row written by
#: the local store and read after a cloud migration fails loudly rather than
#: being looked up in the wrong place.
_REF_PATTERN = re.compile(r"^file:[0-9a-f]{32}$")


class LocalFileSecretStore:
    """`SecretStore` backed by one material file per secret."""

    def __init__(self, root: Path) -> None:
        self._root = Path(root)

    def _ensure_root(self) -> Path:
        self._root.mkdir(parents=True, exist_ok=True)
        # Explicit chmod rather than `mkdir(mode=0o700)`: mkdir's mode is
        # masked by the umask, so the flag is a request and this is the
        # guarantee. Cheap enough to repeat.
        os.chmod(self._root, 0o700)
        return self._root

    def _path(self, ref: str) -> Path:
        if not _REF_PATTERN.match(ref):
            # Refused, not sanitised. A reference this store did not issue is a
            # caller bug, and quietly coercing it into something safe would
            # turn a bug into a mystery.
            raise SecretNotFound(ref)
        return self._root / ref.removeprefix("file:")

    @contextmanager
    def _locked_store(self) -> Iterator[None]:
        lock = self._root.with_name(f".{self._root.name}.lock")
        fd = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            os.chmod(lock, 0o600)
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    # -- put -------------------------------------------------------------

    def reference_for(self, scope: str) -> str:
        if not scope:
            raise ValueError("secret scope must be nonempty")
        digest = hashlib.blake2b(scope.encode(), digest_size=16).hexdigest()
        return f"file:{digest}"

    def _put_at_sync(self, ref: str, secret: str) -> None:
        root = self._ensure_root()
        target = self._path(ref)
        tmp = root / f".{target.name}.tmp"
        with self._locked_store():
            # A killed prior writer may have left plaintext here. The stable
            # name makes retry and explicit deletion able to discover it.
            tmp.unlink(missing_ok=True)
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    handle.write(secret)
                    handle.flush()
                    os.fsync(handle.fileno())
            except BaseException:
                tmp.unlink(missing_ok=True)
                raise
            os.replace(tmp, target)

    def _put_sync(self, secret: str) -> str:
        ref = f"file:{_secrets.token_hex(16)}"
        self._put_at_sync(ref, secret)
        return ref

    async def put(self, secret: str) -> str:
        return await asyncio.to_thread(self._put_sync, secret)

    async def put_at(self, ref: str, secret: str) -> None:
        await asyncio.to_thread(self._put_at_sync, ref, secret)

    # -- get -------------------------------------------------------------

    def _get_sync(self, ref: str) -> str:
        path = self._path(ref)
        try:
            return path.read_text(encoding="utf-8")
        except FileNotFoundError as exc:
            raise SecretNotFound(ref) from exc

    async def get(self, ref: str) -> str:
        return await asyncio.to_thread(self._get_sync, ref)

    # -- delete ----------------------------------------------------------

    def _delete_sync(self, ref: str) -> None:
        try:
            target = self._path(ref)
            self._ensure_root()
            with self._locked_store():
                target.unlink(missing_ok=True)
                target.with_name(f".{target.name}.tmp").unlink(missing_ok=True)
        except SecretNotFound:
            # Deleting a reference we never issued is already the desired
            # end state. Raising would make revocation fail on a row whose
            # material is gone, which is the one case revocation most needs
            # to succeed.
            return

    async def delete(self, ref: str) -> None:
        await asyncio.to_thread(self._delete_sync, ref)

    async def iter_refs(self) -> AsyncIterator[str]:
        """Every reference with material behind it; temp files are not material."""
        if not self._root.is_dir():
            return
        for path in sorted(self._root.iterdir()):
            ref = f"file:{path.name}"
            if path.is_file() and _REF_PATTERN.match(ref):
                yield ref
