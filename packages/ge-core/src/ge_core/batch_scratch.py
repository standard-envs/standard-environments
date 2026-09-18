"""445: a batch job's phase trees on a worker are scratch: extracted whole for ingest
(its attestation re-hashes the tree), then discarded. The bucket is the record."""

from __future__ import annotations

import shutil
from collections.abc import Awaitable, Callable
from pathlib import Path

from ge_core.gcp_batch.manifest import BatchPhase

_STAGING_SUFFIX = ".extracting"
#: What older worker builds left beside the trees (the relay stash, 414).
_LEGACY_SCRATCH = tuple(f".live-{phase.value}" for phase in BatchPhase)


def _staging(target: Path) -> Path:
    return target.with_name(f".{target.name}{_STAGING_SUFFIX}")


async def extract_phase_tree(
    target: Path, digest: str, materialise: Callable[[str, Path], Awaitable[None]]
) -> None:
    """Replace *target* with a fresh extraction, staged beside it and renamed in:
    a killed extraction never leaves something that looks like a tree."""
    staging = _staging(target)
    shutil.rmtree(staging, ignore_errors=True)
    await materialise(digest, staging)
    shutil.rmtree(target, ignore_errors=True)
    staging.rename(target)


def discard_phase_trees(job_dir: Path) -> list[str]:
    """Remove the phase trees and any staging left in *job_dir*; the handle and the
    runner's own small files stay. Returns the names removed."""
    removed = []
    names = [phase.value for phase in BatchPhase]
    names += [_staging(job_dir / name).name for name in names]
    for name in (*names, *_LEGACY_SCRATCH):
        path = job_dir / name
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path, ignore_errors=True)
            removed.append(name)
    return removed
