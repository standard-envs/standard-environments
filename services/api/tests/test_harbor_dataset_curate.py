"""The envelope writer is production code that tests call, not test code.

`_tree_entries` in the test support carried the docstring "the layer entries
`LocalManifestReader.snapshot_tree` would produce" -- a second implementation
of a production algorithm, living where no production caller could reach it.
The curator needs exactly that algorithm, so it moves rather than doubles.
"""

import json
import os
import re
from pathlib import Path, PurePosixPath

import pytest
from harbor_dataset_curate_support import (
    TEST_SCRIPT,
    curation_file_for,
    write_strict_harbor_tree,
)

from ge_api.services.harbor_dataset_curate import (
    CurationRefused,
    curate_dataset,
    digest_bytes,
    write_manifest,
    write_object,
)
from ge_api.services.harbor_dataset_import import (
    HarborDatasetImporter,
    ImportLimits,
    LocalManifestReader,
    ManifestLocation,
    RejectingDatasetPublisher,
)
from ge_core.layer_manifest import LayerManifestError, tree_entries, tree_resources
from ge_core.ports.identity import Principal, Role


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


def test_shared_bytes_are_stored_once_and_hardlinked_into_every_task(
    tmp_path: Path,
) -> None:
    """The 169.50 GB / 11.8 GB fact, at fixture scale.

    Three tasks carry the same world payload. One object exists. Each task
    tree still presents an ordinary regular file, because the envelope links
    rather than copies -- which is the only reason a 169 GB corpus fits in
    12 GB of local disk before upload.
    """
    source = tmp_path / "source"
    out = tmp_path / "envelope"
    write_strict_harbor_tree(
        source, tasks=("alpha", "beta", "gamma"), shared_payload=b"world bytes\n"
    )

    envelope = curate_dataset(source, curation_file_for(()), out)

    payload_digest = digest_bytes(b"world bytes\n")
    hexdigest = payload_digest.removeprefix("sha256:")
    stored = out / "objects/sha256" / hexdigest[:2] / hexdigest[2:4] / hexdigest
    assert stored.is_file()

    for name in ("alpha", "beta", "gamma"):
        linked = out / f"tasks/{name}/environment/world.bin"
        assert linked.is_file()
        assert not linked.is_symlink()
        assert linked.read_bytes() == b"world bytes\n"
        assert linked.stat().st_ino == stored.stat().st_ino

    assert envelope.metrics.object_count < envelope.metrics.file_count
    assert envelope.metrics.logical_bytes > envelope.metrics.unique_bytes


def test_deduplication_never_consults_the_link_count(tmp_path: Path) -> None:
    """`find -type f -links +1` returns 0 on the real SMB export.

    The corpus README says world bytes are hardlinked and the byte totals
    prove the sharing is real, but this mount does not present st_nlink > 1.
    An implementation that deduplicated on link count would upload 169.50 GB
    and report success. Content digest is the only key.
    """
    source = tmp_path / "source"
    out = tmp_path / "envelope"
    write_strict_harbor_tree(
        source, tasks=("alpha", "beta"), shared_payload=b"identical\n"
    )
    for name in ("alpha", "beta"):
        assert (source / f"tasks/{name}/environment/world.bin").stat().st_nlink == 1

    envelope = curate_dataset(source, curation_file_for(()), out)

    assert envelope.metrics.unique_bytes < envelope.metrics.logical_bytes


def test_ordinals_follow_dataset_toml_order_not_lexical_order(tmp_path: Path) -> None:
    source = tmp_path / "source"
    out = tmp_path / "envelope"
    write_strict_harbor_tree(
        source, tasks=("zulu", "alpha", "mike"), shared_payload=b"w\n"
    )

    envelope = curate_dataset(source, curation_file_for(()), out)
    names = [task.harbor_name for task in envelope.manifest.tasks]
    ordinals = [task.ordinal for task in envelope.manifest.tasks]

    assert [name.rsplit("/", 1)[-1] for name in names] == ["zulu", "alpha", "mike"]
    assert ordinals == [0, 1, 2]


def test_a_symlink_in_the_source_tree_is_refused(tmp_path: Path) -> None:
    source = tmp_path / "source"
    out = tmp_path / "envelope"
    write_strict_harbor_tree(source, tasks=("alpha",), shared_payload=b"w\n")
    (source / "tasks/alpha/environment/link").symlink_to("world.bin")

    with pytest.raises(CurationRefused) as caught:
        curate_dataset(source, curation_file_for(()), out)

    assert "tasks/alpha/environment/link" in str(caught.value)


def test_the_emitted_tree_is_what_the_reader_expects(tmp_path: Path) -> None:
    """The envelope is only useful if the merged M1 reader can read it."""
    source = tmp_path / "source"
    out = tmp_path / "envelope"
    write_strict_harbor_tree(source, tasks=("alpha",), shared_payload=b"w\n")

    envelope = curate_dataset(source, curation_file_for(()), out)

    reader = LocalManifestReader()
    root_fd = reader.open_root(out)
    try:
        raw = reader.read_manifest(
            root_fd, PurePosixPath("harbor-dataset-manifest.v1.json"), ImportLimits()
        )
    finally:
        os.close(root_fd)

    assert digest_bytes(raw) == envelope.manifest_digest


def test_the_walk_emits_exactly_the_reader_s_layer_entries(tmp_path: Path) -> None:
    """The walk hashes each file once and never re-reads the envelope.

    `tree_entries` re-reads every byte it describes, which is free on a
    fixture and 169.50 GB of redundant local reads on the corpus. The walk
    therefore builds its entries from the digests it already computed -- so
    the claim that the two agree is a test rather than an assumption.
    """
    source = tmp_path / "source"
    out = tmp_path / "envelope"
    write_strict_harbor_tree(source, tasks=("alpha", "beta"), shared_payload=b"w\n")

    envelope = curate_dataset(source, curation_file_for(()), out)

    for task in envelope.manifest.tasks:
        entries = envelope.entries[task.bundle_path]
        assert list(entries) == tree_entries(out / task.bundle_path)
        assert tree_resources(entries) == task.resources.model_dump()


def test_identical_bytes_at_two_modes_keep_both_modes(tmp_path: Path) -> None:
    """A hardlink shares one inode, and an inode carries exactly one mode.

    Deduplication is by content, and content does not carry the execute bit.
    Linking a 0755 tree file to the same object as a 0644 one would silently
    rewrite one of the two, and `LocalManifestReader` would then compute a
    layer digest the manifest does not declare.
    """
    source = tmp_path / "source"
    out = tmp_path / "envelope"
    write_strict_harbor_tree(
        source,
        tasks=("alpha",),
        shared_payload=b"w\n",
        extra_files={"environment/copy.sh": (TEST_SCRIPT, 0o644)},
    )

    envelope = curate_dataset(source, curation_file_for(()), out)

    script = out / "tasks/alpha/tests/test.sh"
    copied = out / "tasks/alpha/environment/copy.sh"
    assert script.stat().st_mode & 0o777 == 0o755
    assert copied.stat().st_mode & 0o777 == 0o644
    assert script.read_bytes() == copied.read_bytes()
    assert script.stat().st_ino != copied.stat().st_ino
    digest = digest_bytes(script.read_bytes())
    assert (
        len([item for item in envelope.manifest.objects if item.digest == digest]) == 1
    )


def test_a_file_over_the_per_file_limit_is_refused(tmp_path: Path) -> None:
    """The M1 resource contract is enforced by the producer, not discovered.

    A 4 GiB file that reaches the importer costs a full SMB read and an
    upload before anything refuses it.
    """
    source = tmp_path / "source"
    out = tmp_path / "envelope"
    write_strict_harbor_tree(source, tasks=("alpha",), shared_payload=b"w" * 64)

    with pytest.raises(CurationRefused) as caught:
        curate_dataset(
            source, curation_file_for(()), out, limits=ImportLimits(max_file_bytes=8)
        )

    assert "resource_limit" in str(caught.value)


def test_a_path_deeper_than_the_limit_is_refused(tmp_path: Path) -> None:
    source = tmp_path / "source"
    out = tmp_path / "envelope"
    write_strict_harbor_tree(source, tasks=("alpha",), shared_payload=b"w\n")

    with pytest.raises(CurationRefused) as caught:
        curate_dataset(
            source, curation_file_for(()), out, limits=ImportLimits(max_path_depth=1)
        )

    assert "resource_limit" in str(caught.value)


def test_write_object_verifies_an_existing_object_rather_than_rewriting_it(
    tmp_path: Path,
) -> None:
    """Curation is replayable, and a replay must not rewrite 11.8 GB.

    An object already in the store is the same bytes by construction, so the
    second write is skipped -- but only after the stored size and digest are
    read back, because "skip whatever is there" is how a truncated object
    survives a rerun.
    """
    digest = write_object(tmp_path, b"same\n")
    hexdigest = digest.removeprefix("sha256:")
    stored = tmp_path / "objects/sha256" / hexdigest[:2] / hexdigest[2:4] / hexdigest
    before = stored.stat().st_mtime_ns

    assert write_object(tmp_path, b"same\n") == digest
    assert stored.stat().st_mtime_ns == before

    stored.write_bytes(b"corrupt\n")
    with pytest.raises(CurationRefused) as caught:
        write_object(tmp_path, b"same\n")

    assert hexdigest in str(caught.value)


def test_tree_entries_refuses_a_symlink_rather_than_reading_through_it(
    tmp_path: Path,
) -> None:
    """The producer side of `LocalManifestReader`'s no-follow rule.

    The reader refuses a non-regular entry outright. A writer that resolved
    the same symlink would emit a manifest describing a tree the reader will
    not accept, which is a failure one milestone later than it needs to be.
    """
    (tmp_path / "plain.txt").write_bytes(b"plain\n")
    (tmp_path / "link.txt").symlink_to("plain.txt")

    with pytest.raises(LayerManifestError) as caught:
        tree_entries(tmp_path)

    assert "link.txt" in str(caught.value)


async def test_the_curated_envelope_passes_the_importer_s_own_preflight(
    tmp_path: Path,
) -> None:
    """The whole point of the curator, asserted end to end.

    M1 re-derives every digest, resource summary, and topology record the
    curator declared, from a snapshot it copies out of the envelope itself. A
    dry run that reaches `dry_run_valid` means the two agree on all of it --
    including that the hardlinked task trees read back as ordinary Harbor
    bundles.
    """
    source = tmp_path / "source"
    out = tmp_path / "envelope"
    write_strict_harbor_tree(
        source, tasks=("zulu", "alpha"), shared_payload=b"shared world\n"
    )

    envelope = curate_dataset(source, curation_file_for(()), out)

    importer = HarborDatasetImporter(
        principal=Principal(
            user_id="curator-test", role=Role.ADMIN, display_name="Curator Test"
        ),
        reader=LocalManifestReader(),
        publisher=RejectingDatasetPublisher(),
        limits=ImportLimits(),
        snapshot_parent=tmp_path / "snapshots",
    )
    (tmp_path / "snapshots").mkdir()
    report = await importer.import_harbor_dataset(
        ManifestLocation(root=out), envelope.manifest_digest, dry_run=True
    )

    assert report.status == "dry_run_valid"
    assert report.diagnostics == ()
    assert report.task_total == 2


def test_a_stale_declared_digest_is_recorded_as_evidence_not_refused(
    tmp_path: Path,
) -> None:
    """Measured on the real mount, 2026-08-25: every sampled member mismatches.

    `tasks/dataset.toml` for `apex-agents` declares a digest per member that
    `harbor_content_digest` of the tree beside it does not reproduce -- four
    of four sampled, including the first and last members. The worlds are
    unpacked into `environment/` after `harbor add` recorded those digests, so
    the declaration describes a tree that no longer exists.

    Both obvious responses are wrong. Refusing rejects all 480 members over
    stale metadata. Publishing the declared value hands M1 a digest it
    re-derives from the tree and rejects one milestone later. The tree is what
    gets published, so the tree is what `bundle_digest` says, and the
    disagreement travels with the envelope where somebody can audit it.
    """
    source = tmp_path / "source"
    out = tmp_path / "envelope"
    write_strict_harbor_tree(source, tasks=("alpha",), shared_payload=b"w\n")
    descriptor = source / "tasks/dataset.toml"
    stale = f"sha256:{'0' * 64}"
    descriptor.write_text(
        re.sub(
            r'digest = "sha256:[0-9a-f]{64}"',
            f'digest = "{stale}"',
            descriptor.read_text(),
        )
    )

    envelope = curate_dataset(source, curation_file_for(()), out)

    task = envelope.manifest.tasks[0]
    assert task.bundle_digest != stale
    hexdigest = task.validation.evidence_digest.removeprefix("sha256:")
    evidence = json.loads(
        (
            out / "objects/sha256" / hexdigest[:2] / hexdigest[2:4] / hexdigest
        ).read_bytes()
    )
    assert evidence["declared_digest"] == stale
    assert "declared_digest_stale" in evidence["checks"]
    assert evidence["bundle_digest"] == task.bundle_digest
