"""Task bundles on disk: where a digest is materialised, and how.

Shared by the API (gate, authoring, forks) and by execution sites that hold a
store but no API -- the GCP Batch runner materialises the same digest inside
its VM through exactly this function (ticket 121).
"""

from __future__ import annotations

import json
import logging
import re
import shutil
import tempfile
from pathlib import Path

from ge_core.ports.storage import ObjectStorage

logger = logging.getLogger(__name__)


def bundle_path(bundle_root: Path, archive_digest: str) -> Path:
    """Where a bundle is materialised for a runner to read.

    Keyed by `archive_digest`, which addresses the stored bytes, so the path is
    a pure function of content: an existing directory is already the right one
    and re-materialising is a no-op rather than a correctness question.
    """
    return Path(bundle_root) / archive_digest.replace(":", "-")


#: `sha256-<64 hex>`, the on-disk spelling `bundle_path` produces. Anchored, so
#: a directory that merely starts with a digest is not mistaken for one.
_BUNDLE_DIR = re.compile(r"^(?P<algorithm>[a-z0-9]+)-(?P<hex>[0-9a-f]{32,128})$")


def digest_from_bundle_path(path: Path | str) -> str | None:
    """The archive digest a materialised bundle directory names, or None.

    The exact inverse of `bundle_path`, and it lives beside it so the encoding
    and the decoding cannot drift. It exists because a job config carries a
    *path*, not a digest: a gate job has `validity_gate_runs` to look the task
    up in, and a plain `harbor_run` job has no such row -- but `bundle_path`
    already promises the path is a pure function of content, so the digest is
    recoverable from the path itself rather than from a column that would have
    to be added and backfilled.

    Returns None for anything that is not one of our directories -- a config
    pointing at an on-disk corpus tree, say -- which is the signal to leave it
    alone rather than to try to materialise it.
    """
    match = _BUNDLE_DIR.match(Path(path).name)
    if match is None:
        return None
    return f"{match['algorithm']}:{match['hex']}"


async def materialise_bundle(
    storage: ObjectStorage, archive_digest: str, bundle_root: Path
) -> Path:
    """Rebuild a task bundle on disk from the store, and return its root.

    `harbor run` needs a directory tree; the store holds either a tarball
    (`put_dir`) or a layer manifest (`put_dir_layered`), and `archive_digest` is
    documented as an address rather than a format -- so a store holding a mix
    can only be read by something that knows which is which. This is that
    something, and it works it out by trying the manifest form first and falling
    back, rather than by a column that would have to be backfilled across every
    row 005 and 006 already wrote.

    Materialisation lands in a sibling temp directory and is renamed into place,
    so a crash halfway through cannot leave a partial tree sitting at a path the
    digest promises is complete.
    """
    target = bundle_path(bundle_root, archive_digest)
    if target.is_dir() and any(target.iterdir()):
        return target

    target.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(dir=target.parent, prefix=".materialising-"))
    try:
        await _materialise_into(storage, archive_digest, staging)
        try:
            staging.replace(target)
        except OSError:
            # Another worker won the race and materialised the same digest.
            # Content-addressed, so their copy is ours: keep theirs.
            if not target.is_dir():
                raise
    finally:
        if staging.exists():
            _rmtree(staging)
    return target


async def _materialise_into(
    storage: ObjectStorage, archive_digest: str, target: Path
) -> None:
    """Layer manifest first, tarball second."""
    if hasattr(storage, "materialise_dir"):
        try:
            await storage.materialise_dir(archive_digest, target)
            return
        except (json.JSONDecodeError, UnicodeDecodeError, ValueError, KeyError):
            # Not a manifest. `put_dir` stored a gzip tarball under this digest
            # and the JSON parse is how that announces itself.
            logger.debug("%s is not a layer manifest; extracting", archive_digest)
    await storage.extract_dir(archive_digest, target)


def _rmtree(path: Path) -> None:

    shutil.rmtree(path, ignore_errors=True)
