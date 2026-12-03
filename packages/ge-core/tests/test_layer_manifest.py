"""Layer manifest versions: link-free trees stay version 3, file links are 4."""

from __future__ import annotations

import json
import os
import sys
import tracemalloc
from pathlib import Path, PurePosixPath

import pytest

from ge_core.layer_manifest import (
    LayerEntry,
    LayerManifestError,
    decode_layer_manifest,
    encode_layer_manifest,
    layered_source,
    manifest_logical_bytes,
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


def _decode_calls(folders: int) -> int:
    """The calls one decode makes, on a tree shaped like a shipped task app."""
    entries = [LayerEntry(path="artifacts", directory=True)]
    entries.append(LayerEntry(path="artifacts/app", directory=True))
    for index in range(folders):
        folder = f"artifacts/app/pkg-{index:05}"
        entries.append(LayerEntry(path=folder, directory=True))
        entries.extend(_file(f"{folder}/file-{number}.js") for number in range(6))
    raw = encode_layer_manifest(entries)
    calls = 0

    def count(_frame: object, event: str, _arg: object) -> None:
        """Count each Python and C call the decode makes."""
        nonlocal calls
        calls += event in {"call", "c_call"}

    previous = sys.getprofile()
    sys.setprofile(count)
    try:
        decode_layer_manifest(raw)
    finally:
        sys.setprofile(previous)
    return calls


def test_decoding_twice_the_tree_takes_twice_the_work() -> None:
    """A scan per directory made one 82,000-entry tree take 30 s, so three pegged the
    worker; counted calls, so this holds on any machine."""
    assert _decode_calls(400) < 2.5 * _decode_calls(200)


def test_a_decode_costs_a_few_calls_per_entry() -> None:
    """Each manifest decode ran through `pathlib` twice per entry, the largest cost of
    recording a run's trials; counted calls, so this holds on any machine."""
    entries = 2 + 200 * 7
    assert _decode_calls(200) < 60 * entries


@pytest.mark.parametrize(
    "path",
    [
        "a",
        "a/b",
        "a.b/c..d",
        "...",
        ".",
        "..",
        "",
        "/",
        "/a",
        "//a",
        "a/",
        "a//b",
        "./a",
        "a/.",
        "a/./b",
        "a/../b",
        "../a",
        "a\\b",
        " ",
    ],
)
def test_a_path_is_judged_as_pathlib_judged_it(path: str) -> None:
    """Stored manifests keep decoding and unsafe ones stay refused: the string check
    gives the verdict `PurePosixPath` gave, the bare `.` included."""
    parsed = PurePosixPath(path)
    safe = (
        bool(path)
        and "\\" not in path
        and not parsed.is_absolute()
        and path == parsed.as_posix()
        and not any(part in {"", ".", ".."} for part in parsed.parts)
    )
    entry = LayerEntry(path=path, directory=True)
    if safe:
        assert decode_layer_manifest(encode_layer_manifest([entry])) == (entry,)
    else:
        with pytest.raises(LayerManifestError):
            encode_layer_manifest([entry])


@pytest.mark.parametrize(
    ("file", "nested", "refused"),
    [
        ("a", "a/b", True),
        ("a/b", "a/b/c/d", True),
        (".", "a", True),
        ("a", "ab/c", False),
        ("a/b", "a/c", False),
    ],
)
def test_a_path_below_a_file_is_found_at_any_depth(
    file: str, nested: str, refused: bool
) -> None:
    """Every folder above a path is checked, up to the root `.` `pathlib` also named."""
    entries = [_file(file), _file(nested)]
    if refused:
        with pytest.raises(LayerManifestError, match="nested below a file"):
            encode_layer_manifest(entries)
    else:
        assert decode_layer_manifest(encode_layer_manifest(entries))


def _directories(count: int) -> bytes:
    """A manifest of *count* empty directories, the shape Codex sized a worker with."""
    entries = [LayerEntry(path=f"{i:06d}", directory=True) for i in range(count)]
    return encode_layer_manifest(entries)


def test_a_manifests_logical_bytes_count_its_files_and_no_directory() -> None:
    """Every file's size counts, linked or not, and a directory counts nothing."""
    entries = [
        LayerEntry(path="m", directory=True),
        LayerEntry(path="m/a", digest=DIGEST, size=5, mode=0o644),
        _file("m/bin/k"),
        _file("m/.bin/k", link="../bin/k"),
        LayerEntry(path="m/empty", digest=DIGEST, size=0, mode=0o644),
    ]

    assert manifest_logical_bytes(encode_layer_manifest(entries)) == 11


def test_summing_a_manifest_never_builds_its_entry_list() -> None:
    """Decoding 1,000,000 directories whole cost the shared worker 616 MiB, so the sum
    holds no more than about the manifest's own bytes, however many entries it has."""
    data = _directories(50_000)
    tracemalloc.start()
    try:
        assert manifest_logical_bytes(data) == 0
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert peak < 2 * len(data)


_SIZED = '{"entries":[{"digest":"%s","mode":"0644","path":"a","size":%s}],"version":3}'


@pytest.mark.parametrize(
    "data",
    [
        b"not a layer manifest",
        b"\xff",
        b'{"entries":[{"dir":true,"path":"a"}',
        b'{"entries":[{"dir":true,"path":"a"}{"dir":true,"path":"b"}],"version":3}',
        b'{"entries":[{"dir":true,"path":"a"},],"version":3}',
        b'{"entries":[1],"version":3}',
        b'{"entries":[],"version":9}',
        (_SIZED % (DIGEST, "-1")).encode(),
        (_SIZED % (DIGEST, '"5"')).encode(),
        (_SIZED % (DIGEST, "true")).encode(),
    ],
    ids=[
        "text",
        "not-utf8",
        "cut-off",
        "no-comma",
        "trailing-comma",
        "bare-value",
        "unknown-version",
        "negative-size",
        "text-size",
        "boolean-size",
    ],
)
def test_the_sum_refuses_every_manifest_the_decoder_refuses(data: bytes) -> None:
    """Both read through one parser, so a manifest the decoder refuses yields no size
    either, and its grader keeps the job's disk as an unreadable tree's does."""
    with pytest.raises(LayerManifestError):
        decode_layer_manifest(data)
    with pytest.raises(LayerManifestError):
        manifest_logical_bytes(data)
