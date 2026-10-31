"""Layer manifest versions: link-free trees stay version 3, file links are 4."""

from __future__ import annotations

import cProfile
import json
import os
import pstats
from pathlib import Path

import pytest

from ge_core.layer_manifest import (
    LayerEntry,
    LayerManifestError,
    decode_layer_manifest,
    encode_layer_manifest,
    layered_source,
)

DIGEST = "sha256:" + "a" * 64


def _file(path: str, link: str | None = None) -> LayerEntry:
    """A file entry as `put_run_tree` writes it, linked when *link* is given."""
    return LayerEntry(path=path, digest=DIGEST, size=3, mode=0o755, link=link)


def test_a_tree_without_links_is_still_version_three() -> None:
    """Existing digests must not move: only a link raises the version."""
    data = encode_layer_manifest([_file("a/b")])

    assert json.loads(data)["version"] == 3


def test_a_version_three_manifest_still_reads() -> None:
    """A stored v3 manifest, as `encode_layer_manifest` wrote it before links, reads."""
    raw = json.dumps(
        {
            "entries": [{"digest": DIGEST, "mode": "0755", "path": "a", "size": 3}],
            "version": 3,
        },
        separators=(",", ":"),
        sort_keys=True,
    ).encode()

    assert decode_layer_manifest(raw) == (_file("a"),)


def test_a_file_link_round_trips_as_version_four() -> None:
    """The link text survives encode and decode beside the target's bytes."""
    entries = [_file("m/bin/k"), _file("m/.bin/k", link="../bin/k")]

    data = encode_layer_manifest(entries)

    assert json.loads(data)["version"] == 4
    assert {e.path: e.link for e in decode_layer_manifest(data)} == {
        "m/bin/k": None,
        "m/.bin/k": "../bin/k",
    }


@pytest.mark.parametrize("text", ["/etc/passwd", "../../../x", "", "../../.."])
def test_a_link_that_leaves_the_tree_is_refused(text: str) -> None:
    """A link whose text lands outside the tree never encodes."""
    with pytest.raises(LayerManifestError):
        encode_layer_manifest([_file("m/.bin/k", link=text)])


def test_a_link_whose_text_disagrees_with_its_walk_ships_as_bytes(
    tmp_path: Path,
) -> None:
    """Review of rb-d: `..` after a directory link climbs from the link's target, so
    the manifest's lexical check would refuse it and lose the whole run tree."""
    (tmp_path / "sub/deeper").mkdir(parents=True)
    (tmp_path / "f").write_text("data")
    os.symlink("sub/deeper", tmp_path / "d")
    os.symlink("d/../../f", tmp_path / "l")

    layered = layered_source(tmp_path, resolve_links=True)

    assert layered.links == {}
    assert ("l", tmp_path / "f") in layered.paths


def test_a_link_through_a_directory_link_ships_as_bytes(tmp_path: Path) -> None:
    """A pnpm-style tree: `.bin/karma` crosses `karma`, a directory link the tree
    leaves out, so as a link it would dangle once materialised."""
    store = tmp_path / "node_modules/.pnpm/karma/bin"
    store.mkdir(parents=True)
    (store / "karma").write_text("#!/bin/sh")
    (tmp_path / "node_modules/.bin").mkdir()
    os.symlink(".pnpm/karma", tmp_path / "node_modules/karma")
    os.symlink("../karma/bin/karma", tmp_path / "node_modules/.bin/karma")

    layered = layered_source(tmp_path, resolve_links=True)

    assert "node_modules/.bin/karma" not in layered.links
    assert ("node_modules/.bin/karma", store / "karma") in layered.paths


def test_an_in_tree_link_stays_a_link(tmp_path: Path) -> None:
    """npm's own shape, the one preact-3567 lost: the text lands on the real file."""
    bin_dir = tmp_path / "node_modules/karma/bin"
    bin_dir.mkdir(parents=True)
    (bin_dir / "karma").write_text("#!/bin/sh")
    (tmp_path / "node_modules/.bin").mkdir()
    os.symlink("../karma/bin/karma", tmp_path / "node_modules/.bin/karma")

    layered = layered_source(tmp_path, resolve_links=True)

    assert layered.links == {"node_modules/.bin/karma": "../karma/bin/karma"}


def test_a_directory_entry_may_not_carry_a_link() -> None:
    """Review, PR 1299: the encoder dropped a directory's link text in silence."""
    with pytest.raises(LayerManifestError, match="file metadata"):
        encode_layer_manifest([LayerEntry(path="d", directory=True, link="target")])


def _encoding_calls(size: int) -> int:
    """Calls made encoding *size* files and *size* folders sorted after them, the worst
    order for a scan of the files; a count, so a busy machine cannot change it."""
    files = [
        LayerEntry(path=f"a/{at}", digest=DIGEST, size=3, mode=0o644)
        for at in range(size)
    ]
    folders = [LayerEntry(path=f"z/{at}", directory=True) for at in range(size)]
    profile = cProfile.Profile()
    profile.runcall(encode_layer_manifest, [*files, *folders])
    return pstats.Stats(profile).total_calls


def test_manifest_work_grows_with_the_tree_not_its_square() -> None:
    """A run tree of 70,457 files in 11,727 folders outlasted the worker's 10-minute
    step, so its results never landed."""
    assert _encoding_calls(1_000) < 2.5 * _encoding_calls(500)
