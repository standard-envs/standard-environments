"""The envelope writer is production code that tests call, not test code.

`_tree_entries` in the test support carried the docstring "the layer entries
`LocalManifestReader.snapshot_tree` would produce" -- a second implementation
of a production algorithm, living where no production caller could reach it.
The curator needs exactly that algorithm, so it moves rather than doubles.
"""

from pathlib import Path

from ge_api.services.harbor_dataset_curate import (
    digest_bytes,
    write_manifest,
    write_object,
)
from ge_core.layer_manifest import tree_entries, tree_resources


def test_tree_entries_is_importable_from_ge_core() -> None:
    assert callable(tree_entries)
    assert callable(tree_resources)


def test_test_support_no_longer_defines_its_own_tree_walk() -> None:
    import services.api.tests.harbor_dataset_test_support as support  # noqa: PLC0415

    assert not hasattr(support, "_tree_entries")
    assert not hasattr(support, "_tree_resources")
    assert not hasattr(support, "_write_object")
    assert not hasattr(support, "_write_manifest")


def test_tree_entries_normalises_mode_by_the_execute_bit_alone(tmp_path: Path) -> None:
    (tmp_path / "plain.txt").write_bytes(b"plain\n")
    script = tmp_path / "run.sh"
    script.write_bytes(b"#!/bin/sh\n")
    script.chmod(0o700)

    modes = {entry.path: entry.mode for entry in tree_entries(tmp_path)}

    assert modes["plain.txt"] == 0o644
    assert modes["run.sh"] == 0o755


def test_tree_entries_is_sorted_by_relative_path(tmp_path: Path) -> None:
    for name in ("z.txt", "a.txt", "m/inner.txt"):
        target = tmp_path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(name.encode())

    paths = [entry.path for entry in tree_entries(tmp_path)]

    assert paths == sorted(paths)


def test_write_object_uses_the_reader_s_two_level_fanout(tmp_path: Path) -> None:
    digest = write_object(tmp_path, b"payload\n")
    hexdigest = digest.removeprefix("sha256:")

    stored = tmp_path / "objects/sha256" / hexdigest[:2] / hexdigest[2:4] / hexdigest

    assert digest == digest_bytes(b"payload\n")
    assert stored.read_bytes() == b"payload\n"


def test_write_object_is_idempotent_for_repeated_bytes(tmp_path: Path) -> None:
    first = write_object(tmp_path, b"same\n")
    second = write_object(tmp_path, b"same\n")

    assert first == second
    stored = list((tmp_path / "objects").rglob("*"))
    assert len([item for item in stored if item.is_file()]) == 1


def test_write_manifest_emits_canonical_json_with_a_trailing_newline(
    tmp_path: Path,
) -> None:
    digest = write_manifest(tmp_path, {"b": 1, "a": 2})

    raw = (tmp_path / "harbor-dataset-manifest.v1.json").read_bytes()

    assert raw == b'{"a":2,"b":1}\n'
    assert digest == digest_bytes(raw)
