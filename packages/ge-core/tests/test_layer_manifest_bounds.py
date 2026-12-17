"""Codex PR 397 security review: tree digests stream and are bounded on stat."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

import pytest

from ge_core.harbor.batch_evidence import strict_tree_digest
from ge_core.layer_manifest import (
    LayerManifestError,
    encode_layer_manifest,
    tree_entries,
)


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


def test_tree_entries_refuse_a_tree_whose_manifest_would_be_too_large(
    tmp_path: Path,
) -> None:
    # Codex PR 397 r3: path metadata is unbounded by file size or count; the
    # encoded manifest is charged per entry before any path is listed.
    deep = tmp_path / ("n" * 200) / ("m" * 200)
    deep.mkdir(parents=True)
    for index in range(4):
        (deep / f"empty-{index}").write_bytes(b"")

    assert tree_entries(tmp_path, max_bytes=0, max_entries=6)
    with pytest.raises(LayerManifestError, match="manifest exceeds"):
        tree_entries(tmp_path, max_bytes=0, max_entries=6, max_manifest_bytes=2000)
    entries = tree_entries(tmp_path, max_manifest_bytes=8 * 1024)
    assert len(encode_layer_manifest(entries)) <= 8 * 1024
    assert strict_tree_digest(tmp_path, max_manifest_bytes=8 * 1024) == (
        strict_tree_digest(tmp_path)
    )


def test_manifest_bound_charges_json_escaped_paths(tmp_path: Path) -> None:
    # Codex PR 397 r4: `_encode` escapes non-ASCII and control characters, so
    # a path is charged at its JSON length, not its UTF-8 length.
    name = "\u00e9" * 60  # 120 UTF-8 bytes, 360 escaped bytes plus quotes
    (tmp_path / name).write_bytes(b"")
    raw_estimate = len(name.encode()) + 160

    with pytest.raises(LayerManifestError, match="manifest exceeds"):
        tree_entries(tmp_path, max_manifest_bytes=raw_estimate + 80)
    charged = len(json.dumps(name)) + 160
    entries = tree_entries(tmp_path, max_manifest_bytes=charged)
    assert len(encode_layer_manifest(entries)) <= charged


def _npm_workspace(root: Path) -> Path:
    """The shape `npm install` leaves: a `.bin` link to a sibling package's script."""
    modules = root / "node_modules"
    (modules / "mocha" / "bin").mkdir(parents=True)
    (modules / "mocha" / "bin" / "_mocha").write_text("#!/usr/bin/env node\n")
    (modules / ".bin").mkdir()
    link = modules / ".bin" / "_mocha"
    link.symlink_to("../mocha/bin/_mocha")
    return link


def test_internal_symlinks_fingerprint_a_link_inside_the_tree(tmp_path: Path) -> None:
    """The strict rule refuses npm's link; the opt-in digests its link text."""
    _tree(tmp_path)
    link = _npm_workspace(tmp_path)
    with pytest.raises(LayerManifestError, match="not a regular file"):
        strict_tree_digest(tmp_path)

    before = strict_tree_digest(tmp_path, internal_symlinks=True)
    link.unlink()
    link.symlink_to("../mocha/bin/../bin/_mocha")

    assert strict_tree_digest(tmp_path, internal_symlinks=True) != before


@pytest.mark.parametrize("target", ["/etc", "//etc", "../.."])
def test_internal_symlinks_still_refuse_a_link_leaving_the_tree(
    tmp_path: Path, target: str
) -> None:
    """An absolute link and a relative climb above the root each refuse alone."""
    _tree(tmp_path)
    (tmp_path / "agent" / "out").symlink_to(target)

    with pytest.raises(LayerManifestError, match="leaves the tree"):
        strict_tree_digest(tmp_path, internal_symlinks=True)


def test_internal_symlinks_keep_a_link_free_trees_digest(tmp_path: Path) -> None:
    """Stored digests of link-free trees stay valid under the opt-in."""
    _tree(tmp_path)

    assert strict_tree_digest(tmp_path, internal_symlinks=True) == (
        strict_tree_digest(tmp_path)
    )


def test_internal_symlinks_refuse_a_climb_out_and_back_by_the_trees_name(
    tmp_path: Path,
) -> None:
    """Resolving on the host accepted `../<root name>/f`, which escapes wherever the
    tree is mounted under another name."""
    root = tmp_path / "trial"
    root.mkdir()
    (root / "f").write_text("x")
    (root / "x").symlink_to("../trial/f")

    with pytest.raises(LayerManifestError, match="leaves the tree"):
        strict_tree_digest(root, internal_symlinks=True)


def test_internal_symlinks_refuse_a_loop_and_a_directory_link(tmp_path: Path) -> None:
    """A loop never resolves, and a directory link would duplicate a subtree."""
    _tree(tmp_path)
    (tmp_path / "a").symlink_to("b")
    (tmp_path / "b").symlink_to("a")
    with pytest.raises(LayerManifestError, match="loops"):
        strict_tree_digest(tmp_path, internal_symlinks=True)

    (tmp_path / "a").unlink()
    (tmp_path / "b").unlink()
    (tmp_path / "agent-again").symlink_to("agent")
    with pytest.raises(LayerManifestError, match="names a directory"):
        strict_tree_digest(tmp_path, internal_symlinks=True)


def test_internal_symlinks_charge_their_target_to_the_byte_bound(
    tmp_path: Path,
) -> None:
    """A reader following links reads the target once per link; each is charged."""
    _tree(tmp_path)
    total = sum(p.stat().st_size for p in tmp_path.rglob("*") if p.is_file())
    for index in range(3):
        (tmp_path / f"copy{index}").symlink_to("agent/trajectory.json")

    with pytest.raises(LayerManifestError, match="exceeds"):
        strict_tree_digest(tmp_path, max_bytes=total * 2, internal_symlinks=True)


def test_internal_symlinks_digest_a_non_utf8_link_text(tmp_path: Path) -> None:
    """A target's raw bytes are digested; strict UTF-8 raised on a surrogate escape."""
    _tree(tmp_path)
    # Only the link text: APFS refuses a non-UTF-8 file name, not a link's target.
    os.symlink(b"caf\xe9", os.fsencode(tmp_path / "link"))

    assert strict_tree_digest(tmp_path, internal_symlinks=True).startswith("sha256:")


def test_archive_bounds_ignore_paths_excluded_from_tar(tmp_path: Path) -> None:
    """Only the regular file consumes the archive fingerprint's path budget."""
    from ge_core.layer_manifest import manifest_entry_bytes

    (tmp_path / "a").write_bytes(b"data")
    (tmp_path / "link").symlink_to("a")
    os.mkfifo(tmp_path / "pipe")
    for bound in (
        {"max_manifest_bytes": manifest_entry_bytes("a")},
        {"max_entries": 1},
    ):
        entries = tree_entries(tmp_path, archive_only=True, **bound)
        assert [entry.path for entry in entries] == ["a"]
