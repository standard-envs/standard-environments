"""Explicit boundaries for knowledge stored outside a portable checkout."""

from __future__ import annotations

import os
from collections.abc import Sequence
from pathlib import Path


def normalise_external_roots(
    external_roots: Sequence[str | Path] | None,
) -> tuple[Path, ...]:
    """Validate and normalize repository-relative external companion roots."""
    roots = tuple(Path(root) for root in (external_roots or []))
    if any(
        root == Path(".") or root.is_absolute() or ".." in root.parts for root in roots
    ):
        raise ValueError(
            "external roots must be non-empty repository-relative paths without '..'"
        )
    return roots


def is_external_reference(
    workspace_root: Path,
    source_path: Path,
    target_ref: str,
    external_roots: Sequence[Path],
    bundle_root: Path | None = None,
) -> bool:
    """Return whether a reference is beneath an explicit companion root."""
    if not external_roots:
        return False
    clean_ref = target_ref.split("#")[0].strip()
    if not clean_ref:
        return False

    if clean_ref.startswith("/"):
        absolute_root = bundle_root or workspace_root
        candidates = [
            Path(os.path.normpath(absolute_root / clean_ref.lstrip("/"))),
        ]
    else:
        absolute_source = (
            source_path if source_path.is_absolute() else workspace_root / source_path
        )
        candidates = [Path(os.path.normpath(absolute_source.parent / clean_ref))]
        if bundle_root is None:
            candidates.insert(0, Path(os.path.normpath(workspace_root / clean_ref)))

    for configured_root in external_roots:
        external_root = Path(os.path.normpath(workspace_root / configured_root))
        if any(
            candidate == external_root or candidate.is_relative_to(external_root)
            for candidate in candidates
        ):
            return True
    return False
