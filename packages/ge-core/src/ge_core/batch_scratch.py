"""445: a batch job's phase trees on a worker are scratch: the slice ingest reads,
attested against the shipped manifest, then discarded. The bucket is the record."""

from __future__ import annotations

import os
import shutil
from pathlib import Path

from ge_core.gcp_batch.manifest import BatchPhase
from ge_core.harbor.batch_evidence import ingest_slice, manifest_receipt
from ge_core.layer_manifest import digest_bytes
from ge_core.ports.storage import ObjectStorage

_STAGING_SUFFIX = ".extracting"
#: What older worker builds left beside the trees (the relay stash, 414).
_LEGACY_SCRATCH = tuple(f".live-{phase.value}" for phase in BatchPhase)


def _staging(target: Path) -> Path:
    return target.with_name(f".{target.name}{_STAGING_SUFFIX}")


async def extract_phase_tree(storage: ObjectStorage, digest: str, target: Path) -> None:
    """Replace *target* with the ingest slice of *digest*, staged beside it and
    renamed in; the manifest it was cut from is kept as the attestation's receipt."""
    raw = await storage.get_bytes(digest)
    if digest_bytes(raw) != digest:
        raise ValueError(f"manifest does not match digest {digest}")
    staging = _staging(target)
    shutil.rmtree(staging, ignore_errors=True)
    await storage.materialise_dir(digest, staging, select=ingest_slice)
    # Receipt first: a crash after it leaves a tree with no marker, re-extracted.
    receipt = manifest_receipt(target)
    partial = receipt.with_name(f"{receipt.name}.partial")
    partial.write_bytes(raw)
    os.replace(partial, receipt)
    shutil.rmtree(target, ignore_errors=True)
    staging.rename(target)


def discard_phase_trees(job_dir: Path) -> list[str]:
    """Remove the phase trees, their receipts and any staging left in *job_dir*; the
    handle and the runner's own small files stay. Returns the names removed."""
    removed = []
    phases = [job_dir / phase.value for phase in BatchPhase]
    paths = [*phases, *map(_staging, phases), *map(manifest_receipt, phases)]
    paths += [job_dir / name for name in _LEGACY_SCRATCH]
    for path in paths:
        if path.is_symlink() or not path.exists():
            continue
        if path.is_dir():
            shutil.rmtree(path, ignore_errors=True)
        else:
            path.unlink(missing_ok=True)
        # Only what is really gone is reported; a survivor is for the next pass.
        if not path.exists():
            removed.append(path.name)
    return removed
