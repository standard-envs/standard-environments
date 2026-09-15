"""Codex PR 397 security review: tree digests stream and are bounded on stat."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from ge_core.harbor.batch_evidence import strict_tree_digest
from ge_core.layer_manifest import LayerManifestError, tree_entries


def _tree(root: Path) -> None:
    (root / "agent").mkdir()
    (root / "agent" / "trajectory.json").write_bytes(b"[" + b"0," * 4000 + b"0]")
    (root / "result.json").write_bytes(b"{}")


def test_tree_entries_stream_the_same_digest_as_a_whole_read(tmp_path: Path) -> None:
    _tree(tmp_path)
    entries = {entry.path: entry for entry in tree_entries(tmp_path)}
    payload = (tmp_path / "agent" / "trajectory.json").read_bytes()

    assert entries["agent/trajectory.json"].digest == (
        "sha256:" + hashlib.sha256(payload).hexdigest()
    )
    assert entries["agent/trajectory.json"].size == len(payload)


def test_tree_entries_refuse_an_oversized_tree_before_reading(tmp_path: Path) -> None:
    _tree(tmp_path)
    total = sum(p.stat().st_size for p in tmp_path.rglob("*") if p.is_file())

    with pytest.raises(LayerManifestError, match="exceeds"):
        tree_entries(tmp_path, max_bytes=total - 1)
    assert tree_entries(tmp_path, max_bytes=total)
    assert strict_tree_digest(tmp_path, max_bytes=total) == strict_tree_digest(tmp_path)


def test_tree_entries_refuse_too_many_entries_even_when_empty(tmp_path: Path) -> None:
    # Codex PR 397 r2: zero-length files pass any byte bound; the entry bound
    # must refuse before the path list is materialised.
    for index in range(8):
        (tmp_path / f"empty-{index}").write_bytes(b"")

    assert tree_entries(tmp_path, max_bytes=0)
    with pytest.raises(LayerManifestError, match="exceeds 7 entries"):
        tree_entries(tmp_path, max_bytes=0, max_entries=7)
    assert len(tree_entries(tmp_path, max_entries=8)) == 8
    assert strict_tree_digest(tmp_path, max_entries=8) == strict_tree_digest(tmp_path)
