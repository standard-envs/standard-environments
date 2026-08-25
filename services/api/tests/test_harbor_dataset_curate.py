"""The envelope writer is production code that tests call, not test code.

`_tree_entries` in the test support carried the docstring "the layer entries
`LocalManifestReader.snapshot_tree` would produce" -- a second implementation
of a production algorithm, living where no production caller could reach it.
The curator needs exactly that algorithm, so it moves rather than doubles.
"""

import errno
import json
import os
import re
import shutil
import time
from pathlib import Path, PurePosixPath

import pytest
from harbor_dataset_curate_support import (
    TEST_SCRIPT,
    curation_file_for,
    hook_absorb,
    inflate_staged_reads,
    reverse_scandir,
    write_strict_harbor_tree,
)

from ge_api.services.harbor_dataset_curate import (
    _DIR_MODE,
    CurationRefused,
    curate_dataset,
    curation_gap,
    digest_bytes,
    read_curation_file,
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
from ge_api.services.image_spec import directory_digest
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


def test_a_file_replaced_between_the_stat_and_the_open_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The stat-identity guard, pinned.

    The walk stats a name, then the staging loop opens it. Everything the
    curator declares about that file -- its digest, its size, its mode, and
    the layer entry the importer re-derives -- assumes the two touched the
    same inode. Delete `_same_stat(before, path_stat)` and this test is the
    only thing that goes red.
    """
    source = tmp_path / "source"
    out = tmp_path / "envelope"
    write_strict_harbor_tree(source, tasks=("alpha",), shared_payload=b"original\n")
    victim = source / "tasks/alpha/environment/world.bin"

    def substitute() -> None:
        # Rewritten in place rather than unlinked and recreated. Replacing the
        # file would also bump the parent directory's mtime, and the
        # post-recursion directory guard would catch it -- which would leave
        # this test green with the file guard deleted. A truncating rewrite
        # touches nothing but the inode, so this guard is the only one that
        # can see it.
        with victim.open("wb") as handle:
            handle.write(b"a different file entirely\n")

    hook_absorb(monkeypatch, relative="environment/world.bin", action=substitute)

    with pytest.raises(CurationRefused) as caught:
        curate_dataset(source, curation_file_for(()), out)

    assert caught.value.code == "member_replaced"
    assert caught.value.detail == "tasks/alpha/environment/world.bin"


def test_a_directory_swapped_under_the_walk_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The post-recursion half of the same guard.

    The open descriptor pins the inode that was actually read, so the emitted
    tree is sound either way. What the check catches is that the source moved
    during curation -- the tree being described is no longer the tree anyone
    else will find at that path.
    """
    source = tmp_path / "source"
    out = tmp_path / "envelope"
    write_strict_harbor_tree(source, tasks=("alpha",), shared_payload=b"w\n")
    tests_dir = source / "tasks/alpha/tests"

    def substitute() -> None:
        tests_dir.rename(tests_dir.with_name("tests-was"))
        tests_dir.mkdir()

    hook_absorb(monkeypatch, relative="tests/test.sh", action=substitute, after=True)

    with pytest.raises(CurationRefused) as caught:
        curate_dataset(source, curation_file_for(()), out)

    assert caught.value.code == "member_replaced"
    # The directory itself, not a file inside it: the file guard would name
    # `tasks/alpha/tests/test.sh`, so this equality is what tells the two
    # guards apart.
    assert caught.value.detail == "tasks/alpha/tests"


def test_a_cross_device_link_is_refused_rather_than_silently_copied(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """EXDEV is the failure mode that would cost 169.50 GB without a word.

    The envelope root and its object store are one tree by construction, so
    `os.link` cannot fail today. If someone later splits them, the alternative
    to this refusal is not an error -- it is a curator that quietly copies
    every byte it was supposed to share.
    """
    source = tmp_path / "source"
    out = tmp_path / "envelope"
    write_strict_harbor_tree(source, tasks=("alpha",), shared_payload=b"w\n")

    def cross_device(src: object, dst: object) -> None:
        raise OSError(errno.EXDEV, os.strerror(errno.EXDEV))

    monkeypatch.setattr(os, "link", cross_device)

    with pytest.raises(CurationRefused) as caught:
        curate_dataset(source, curation_file_for(()), out)

    assert caught.value.code == "link_failed"
    assert "objects/sha256" in str(caught.value)
    assert os.strerror(errno.EXDEV) in str(caught.value)


def test_the_in_loop_byte_cap_stops_a_file_whose_declared_size_was_a_lie(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`st_size` is the cheap check, not the only one.

    The pre-read check refuses a file that admits how big it is. A file that
    reads longer than it stats -- an SMB export racing an unpack -- gets past
    it, and the cap inside the read loop is what stops the curator from
    streaming an unbounded object into the store.
    """
    source = tmp_path / "source"
    write_strict_harbor_tree(source, tasks=("alpha",), shared_payload=b"w\n")
    limits = ImportLimits(max_file_bytes=4096)

    # Control: every file in the fixture is well under the cap, so the
    # pre-read check passes and curation succeeds.
    curate_dataset(source, curation_file_for(()), tmp_path / "control", limits=limits)

    inflate_staged_reads(monkeypatch, extra=8192)

    with pytest.raises(CurationRefused) as caught:
        curate_dataset(
            source, curation_file_for(()), tmp_path / "faulted", limits=limits
        )

    assert caught.value.code == "resource_limit"


def test_the_entry_budget_for_one_task_is_enforced(tmp_path: Path) -> None:
    """Entries are counted as they are scanned, before anything is opened."""
    source = tmp_path / "source"
    write_strict_harbor_tree(source, tasks=("alpha",), shared_payload=b"w\n")

    with pytest.raises(CurationRefused) as caught:
        curate_dataset(
            source,
            curation_file_for(()),
            tmp_path / "envelope",
            limits=ImportLimits(max_entries_per_task=3),
        )

    assert caught.value.code == "resource_limit"
    assert "tasks/alpha" in str(caught.value)


def test_the_entry_budget_for_the_whole_job_carries_across_tasks(
    tmp_path: Path,
) -> None:
    """A per-task budget cannot bound a 480-member corpus; the job one can.

    Each fixture task scans six entries, so a job budget of nine is spent
    partway through the second member while the per-task budget is untouched.
    """
    source = tmp_path / "source"
    write_strict_harbor_tree(source, tasks=("alpha", "beta"), shared_payload=b"w\n")

    with pytest.raises(CurationRefused) as caught:
        curate_dataset(
            source,
            curation_file_for(()),
            tmp_path / "envelope",
            limits=ImportLimits(max_entries_per_job=9),
        )

    assert caught.value.code == "resource_limit"
    assert "tasks/beta" in str(caught.value)


def test_the_file_budget_for_one_task_is_enforced(tmp_path: Path) -> None:
    source = tmp_path / "source"
    write_strict_harbor_tree(source, tasks=("alpha",), shared_payload=b"w\n")

    with pytest.raises(CurationRefused) as caught:
        curate_dataset(
            source,
            curation_file_for(()),
            tmp_path / "envelope",
            limits=ImportLimits(max_files_per_task=3),
        )

    assert caught.value.code == "resource_limit"
    assert "tasks/alpha" in str(caught.value)


def test_the_file_budget_for_the_whole_job_carries_across_tasks(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    write_strict_harbor_tree(source, tasks=("alpha", "beta"), shared_payload=b"w\n")

    with pytest.raises(CurationRefused) as caught:
        curate_dataset(
            source,
            curation_file_for(()),
            tmp_path / "envelope",
            limits=ImportLimits(max_files_per_job=6),
        )

    assert caught.value.code == "resource_limit"
    assert "tasks/beta" in str(caught.value)


def test_the_logical_byte_budget_for_one_task_is_enforced(tmp_path: Path) -> None:
    """8 GiB per task in production; the largest APEX member is 2.12 GB."""
    source = tmp_path / "source"
    write_strict_harbor_tree(source, tasks=("alpha",), shared_payload=b"w" * 64)

    with pytest.raises(CurationRefused) as caught:
        curate_dataset(
            source,
            curation_file_for(()),
            tmp_path / "envelope",
            limits=ImportLimits(max_task_bytes=10),
        )

    assert caught.value.code == "resource_limit"
    assert "tasks/alpha" in str(caught.value)


def test_the_logical_byte_budget_for_the_whole_job_carries_across_tasks(
    tmp_path: Path,
) -> None:
    """169.50 GB logical is the number this budget exists to bound.

    The limit is derived from a clean run rather than guessed, so the test
    still means what it says if the fixture's byte count ever changes.
    """
    source = tmp_path / "source"
    write_strict_harbor_tree(source, tasks=("alpha", "beta"), shared_payload=b"w" * 64)
    clean = curate_dataset(source, curation_file_for(()), tmp_path / "clean")

    with pytest.raises(CurationRefused) as caught:
        curate_dataset(
            source,
            curation_file_for(()),
            tmp_path / "envelope",
            limits=ImportLimits(max_job_bytes=clean.metrics.logical_bytes - 1),
        )

    assert caught.value.code == "resource_limit"
    assert "tasks/beta" in str(caught.value)


def test_a_path_longer_than_the_byte_budget_is_refused(tmp_path: Path) -> None:
    """Path length is a limit the reader applies, so the writer applies it too.

    Twenty bytes clears `tasks/dataset.toml` (18) and `tasks/abc/task.toml`
    (19), which the app pre-pass reads before the walk starts, and clears every
    task-relative path in the fixture except `environment/world.bin`, which is
    twenty-one -- so the refusal is the walk's, not either descriptor read's.
    The three-character task name is what keeps those two apart: at `alpha` the
    pre-pass path is also twenty-one and refuses first, with the same code
    against a different file.
    """
    source = tmp_path / "source"
    write_strict_harbor_tree(source, tasks=("abc",), shared_payload=b"w\n")

    with pytest.raises(CurationRefused) as caught:
        curate_dataset(
            source,
            curation_file_for(()),
            tmp_path / "envelope",
            limits=ImportLimits(max_path_bytes=20),
        )

    assert caught.value.code == "resource_limit"
    assert "tasks/abc/environment/world.bin" in str(caught.value)


def test_a_read_that_outlasts_the_file_timeout_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stalled SMB read must not hold a 480-member curation open forever.

    The clock is driven rather than waited on, so the test costs no wall time
    and cannot pass by accident on a fast machine.
    """
    source = tmp_path / "source"
    write_strict_harbor_tree(source, tasks=("alpha",), shared_payload=b"w\n")
    ticks = iter(float(value) for value in range(0, 1_000_000, 100))
    monkeypatch.setattr(time, "monotonic", lambda: next(ticks))

    with pytest.raises(CurationRefused) as caught:
        curate_dataset(
            source,
            curation_file_for(()),
            tmp_path / "envelope",
            limits=ImportLimits(
                file_timeout_seconds=1.0, manifest_timeout_seconds=100_000.0
            ),
        )

    assert caught.value.code == "resource_limit"


def test_more_members_than_the_task_budget_refuses_before_reading_any_bytes(
    tmp_path: Path,
) -> None:
    """The one limit the importer can only reach after the whole walk.

    `dataset.toml` states the member count, so a corpus that was never going
    to import is refused before a single task byte is read off SMB.
    """
    source = tmp_path / "source"
    out = tmp_path / "envelope"
    write_strict_harbor_tree(source, tasks=("alpha", "beta"), shared_payload=b"w\n")

    with pytest.raises(CurationRefused) as caught:
        curate_dataset(
            source, curation_file_for(()), out, limits=ImportLimits(max_tasks=1)
        )

    assert caught.value.code == "resource_limit"
    assert not (out / "tasks").exists()


def test_the_staging_directory_does_not_survive_a_refusal(tmp_path: Path) -> None:
    """A dot-directory left inside the envelope is a tree M3 later walks."""
    source = tmp_path / "source"
    out = tmp_path / "envelope"
    write_strict_harbor_tree(source, tasks=("alpha",), shared_payload=b"w\n")
    (source / "tasks/alpha/environment/link").symlink_to("world.bin")

    with pytest.raises(CurationRefused):
        curate_dataset(source, curation_file_for(()), out)

    assert ".curate-staging" not in {item.name for item in out.iterdir()}


def test_a_staged_file_left_behind_by_a_clean_run_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A leak on the success path must not ship inside a valid envelope.

    Suppressing the removal error unconditionally means a stray staged file
    survives, the manifest is written anyway, and its digest certifies an
    envelope that carries a file nothing declares. The refusal path still gets
    a best-effort removal -- there the original refusal is the more useful
    error -- but a clean run that leaked has to say so.
    """
    source = tmp_path / "source"
    out = tmp_path / "envelope"
    write_strict_harbor_tree(source, tasks=("alpha",), shared_payload=b"w\n")

    def leak() -> None:
        (out / ".curate-staging" / "orphan").write_bytes(b"stray incoming bytes\n")

    hook_absorb(monkeypatch, relative="task.toml", action=leak, after=True)

    with pytest.raises(CurationRefused) as caught:
        curate_dataset(source, curation_file_for(()), out)

    assert caught.value.code == "staging_leaked"
    assert "orphan" in str(caught.value)


def test_a_staging_leak_does_not_mask_the_refusal_that_caused_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The other half of the same rule.

    While an exception is unwinding, the refusal already in flight is the
    useful one. A second error raised on the way out replaces a named path
    with a note about a temporary directory.
    """
    source = tmp_path / "source"
    out = tmp_path / "envelope"
    write_strict_harbor_tree(source, tasks=("alpha", "beta"), shared_payload=b"w\n")
    (source / "tasks/beta/environment/link").symlink_to("world.bin")

    def leak() -> None:
        (out / ".curate-staging" / "orphan").write_bytes(b"stray incoming bytes\n")

    hook_absorb(monkeypatch, relative="task.toml", action=leak, after=True)

    with pytest.raises(CurationRefused) as caught:
        curate_dataset(source, curation_file_for(()), out)

    assert caught.value.code == "path_forbidden"
    assert caught.value.detail == "tasks/beta/environment/link"


def test_every_directory_in_the_envelope_carries_the_same_mode(
    tmp_path: Path,
) -> None:
    """`umask 077` is an ordinary hardened default, not an exotic setup.

    The envelope's shape must not depend on the shell that produced it, and
    the object store is most of that shape: `objects/`, `objects/sha256/`, and
    two fanout levels per digest are directories the walk never touches.
    """
    source = tmp_path / "source"
    out = tmp_path / "envelope"
    write_strict_harbor_tree(source, tasks=("alpha", "beta"), shared_payload=b"w\n")

    previous = os.umask(0o077)
    try:
        curate_dataset(source, curation_file_for(()), out)
    finally:
        os.umask(previous)

    modes = {
        path.relative_to(out).as_posix() or ".": path.stat().st_mode & 0o777
        for path in [out, *(item for item in out.rglob("*") if item.is_dir())]
    }

    assert set(modes.values()) == {_DIR_MODE}, modes
    assert modes["."] == _DIR_MODE
    assert any(name.startswith("objects/sha256/") for name in modes)


def test_a_declared_server_with_no_curation_entry_refuses_the_dataset(
    tmp_path: Path,
) -> None:
    """Refuse rather than synthesize.

    The corpus declares four MCP fields and nothing else. An app the curator
    was not told about cannot be completed from what is on disk, and emitting
    a task bound to a half-app would hand the importer a proposal M3's gate
    would refuse anyway -- one milestone later, with a worse diagnostic.
    """
    source = tmp_path / "source"
    write_strict_harbor_tree(
        source, tasks=("alpha",), shared_payload=b"w\n", servers=("calendar_server",)
    )

    with pytest.raises(CurationRefused) as caught:
        curate_dataset(source, curation_file_for(()), tmp_path / "envelope")

    assert "calendar_server" in str(caught.value)
    assert "alpha" in str(caught.value)


@pytest.mark.parametrize(
    "missing_field",
    [
        "source_repo_url",
        "source_commit",
        "license_expression",
        "install_lines",
    ],
)
def test_an_incomplete_curation_entry_names_the_exact_missing_field(
    tmp_path: Path, missing_field: str
) -> None:
    curation = curation_file_for(("calendar_server",), omit=missing_field)

    gap = curation_gap(curation.apps["calendar_server"])

    assert gap is not None
    assert gap.field == missing_field


def test_an_empty_tools_list_is_complete() -> None:
    """Principal ruling, carried from M3.

    A resources-only MCP server has a reviewable surface of zero, not an
    unreviewable one. V1's closed AppDefinition already requires the key to
    be present, so "no tools" is a stated fact.
    """
    curation = curation_file_for(("calendar_server",), tools=())

    assert curation_gap(curation.apps["calendar_server"]) is None


def test_declared_tools_without_a_recorded_manual_review_are_refused() -> None:
    """M3 ruling 3: destructive-tool review stays manual even while private.

    Nothing in this corpus marks any tool destructive, and no heuristic here
    may. The gate is on a human having reviewed, not on the verdict.
    """
    curation = curation_file_for(
        ("filesystem_server",), tools=("delete_file",), reviewed_by=None
    )

    gap = curation_gap(curation.apps["filesystem_server"])

    assert gap is not None
    assert gap.field == "tools_reviewed_by"


def test_a_credential_value_key_is_refused_without_echoing_the_value(
    tmp_path: Path,
) -> None:
    # Everything but the credential is complete, so `value` is the only error
    # the refusal can be carrying: a fixture missing [harbor] and [provenance]
    # passes the "value" assertion off unrelated errors.
    raw = """
    [harbor]
    version = "0.21.0"
    source_commit = ""
    [provenance]
    upstream = "urn:ge:test:ticket116:credentials"
    license_expression = "UNKNOWN"
    license_source = ""
    source_digest = ""
    notices = []
    [apps.fmp_server]
    identity = "fixture-fmp-server"
    slug = "fixture-fmp-server"
    version = "1.0.0"
    origin = "vendored"
    component_path = "environment/mcps/fmp"
    is_stateful = false
    [[apps.fmp_server.credentials]]
    env_var = "FMP_API_KEY"
    description = "Financial Modeling Prep key"
    required = false
    third_party_api = true
    value = "sk-live-do-not-store-this"
    """
    path = tmp_path / "bad.curation.toml"
    path.write_text(raw)

    with pytest.raises(CurationRefused) as caught:
        read_curation_file(path)

    message = str(caught.value)
    assert "apps.fmp_server.credentials.0.value" in message
    assert "sk-live-do-not-store-this" not in message


def test_a_component_path_without_a_matching_server_directory_is_refused(
    tmp_path: Path,
) -> None:
    """The one mapping the corpus can check, it checks.

    Every mcps/<tree> holds exactly one mcp_servers/<server_name> directory
    matching a declared name -- except fmp, which also holds an undeclared
    auth_server. So a human states the mapping and the machine verifies it,
    which is what makes the ambiguous case safe.
    """
    source = tmp_path / "source"
    write_strict_harbor_tree(
        source, tasks=("alpha",), shared_payload=b"w\n", servers=("calendar_server",)
    )
    curation = curation_file_for(
        ("calendar_server",), component_path="environment/mcps/nowhere"
    )

    with pytest.raises(CurationRefused) as caught:
        curate_dataset(source, curation, tmp_path / "envelope")

    assert "environment/mcps/nowhere" in str(caught.value)


def test_a_tree_holding_a_second_undeclared_server_is_accepted_as_stated(
    tmp_path: Path,
) -> None:
    """The `fmp` shape, which is the reason the mapping is stated at all.

    `environment/mcps/fmp` holds `mcp_servers/fmp_server` and an undeclared
    `mcp_servers/auth_server`, and the tree is named for neither. A curator
    deriving the mapping would have to pick one of the two for the app that
    carries the API key; one that verifies a stated mapping does not have to
    pick anything.
    """
    source = tmp_path / "source"
    write_strict_harbor_tree(
        source,
        tasks=("alpha",),
        shared_payload=b"w\n",
        servers=("fmp_server",),
        server_trees={"fmp_server": "fmp"},
    )
    (source / "environment/mcps/fmp/mcp_servers/auth_server").mkdir()
    curation = curation_file_for(("fmp_server",), component_path="environment/mcps/fmp")

    envelope = curate_dataset(source, curation, tmp_path / "envelope")

    assert [task.source_task_id for task in envelope.manifest.tasks] == ["alpha"]


def test_a_mapping_naming_the_sibling_server_s_tree_is_refused(
    tmp_path: Path,
) -> None:
    """`auth_server` is a real directory; it is not this app's directory."""
    source = tmp_path / "source"
    write_strict_harbor_tree(
        source,
        tasks=("alpha",),
        shared_payload=b"w\n",
        servers=("fmp_server",),
        server_trees={"fmp_server": "fmp"},
    )
    (source / "environment/mcps/fmp/mcp_servers/auth_server").mkdir()
    curation = curation_file_for(
        ("fmp_server",), component_path="environment/mcps/fmp/mcp_servers/auth_server"
    )

    with pytest.raises(CurationRefused) as caught:
        curate_dataset(source, curation, tmp_path / "envelope")

    assert caught.value.code == "app_component_missing"


def test_a_stateful_declaration_contradicting_the_runtime_shim_is_refused(
    tmp_path: Path,
) -> None:
    """`environment/runtime/apex-mcp` exports HAS_STATE/STATE_LOCATION.

    is_stateful is not declared in task.toml, but it is not free-form either.
    Where the corpus says something, a curation file that says the opposite
    is a mistake worth catching at curation time.
    """
    source = tmp_path / "source"
    write_strict_harbor_tree(
        source,
        tasks=("alpha",),
        shared_payload=b"w\n",
        servers=("chat_server",),
        runtime_state_locations={"chat_server": "/.apps_data/chat"},
    )
    curation = curation_file_for(("chat_server",), is_stateful=False)

    with pytest.raises(CurationRefused) as caught:
        curate_dataset(source, curation, tmp_path / "envelope")

    assert "chat_server" in str(caught.value)
    assert "is_stateful" in str(caught.value)


#: `curation/apex-agents.curation.toml` as the mount records it, restated here
#: so a test can check the file without reading 169.50 GB of SMB export. Every
#: row is an observed fact: the tree is the one directory under
#: `environment/mcps/` holding `mcp_servers/<server>`, the tool count is the
#: default meta-tool registration `environment/runtime/apex-mcp` produces by
#: setting neither USE_INDIVIDUAL_TOOLS nor GUI_ENABLED, and the state location
#: is the `STATE_LOCATION` that shim exports.
APEX_SERVERS = {
    "calendar_server": ("environment/mcps/calendar", 2, 0, "/.apps_data/calendar"),
    "chat_server": ("environment/mcps/chat", 2, 0, "/.apps_data/chat"),
    "code_execution_server": ("environment/mcps/code", 1, 0, None),
    "docs_server": ("environment/mcps/documents", 2, 0, None),
    "edgar_sec": ("environment/mcps/edgar_sec", 5, 1, "/.apps_data/edgar_sec"),
    "filesystem_server": ("environment/mcps/filesystem", 6, 0, None),
    "fmp_server": ("environment/mcps/fmp", 10, 4, "/.apps_data/fmp"),
    "mail_server": ("environment/mcps/mail", 2, 0, "/.apps_data/mail"),
    "pdf_server": ("environment/mcps/pdfs", 2, 0, None),
    "sheets_server": ("environment/mcps/spreadsheets", 2, 0, None),
    "slides_server": ("environment/mcps/presentations", 2, 0, None),
}

APEX_CURATION = (
    Path(__file__).resolve().parents[3] / "curation/apex-agents.curation.toml"
)


def test_the_apex_curation_file_states_every_declared_server() -> None:
    """The shipped file is data, and data with no test is data that rots.

    Eleven servers, the tree each one maps to, its default tool surface, its
    credential names, and its state location -- all measured off the mount on
    2026-08-25. A file that drifts from the corpus fails here rather than
    during a 169.50 GB curation run.

    Five state locations, not three: `apex-mcp` gives `chat`, `edgar_sec` and
    `fmp` a `STATE_LOCATION` and gives `mail` and `calendar` an
    `APP_*_DATA_ROOT` under the same `/.apps_data`. All five keep state across
    a trial and all five owe a dump contract.
    """
    curation = read_curation_file(APEX_CURATION)

    observed = {
        name: (
            app.component_path,
            len(app.tools or ()),
            len(app.credentials or ()),
            app.state_dump_path or None,
        )
        for name, app in curation.apps.items()
    }

    assert observed == APEX_SERVERS


def test_every_apex_app_is_complete_from_recorded_facts() -> None:
    """Eleven vendored apps, and not one invented value.

    `environment/agent/Dockerfile` states in one comment that the trees under
    `mcps/` are vendored from archipelago under Apache-2.0, and its `RUN`
    steps are the install lines. An earlier pass over this corpus read the
    READMEs, the pyprojects, `portfolio.toml` and `task-index.json`, missed
    that file, and concluded all eleven had to be refused -- which is why this
    test names the source of each value rather than only its shape.

    `source_commit` stays empty on purpose. Nothing records which archipelago
    revision was vendored, so the curator publishes git's null object id
    rather than borrowing a release revision that would resolve to a real and
    wrong tree.
    """
    curation = read_curation_file(APEX_CURATION)

    assert {name: curation_gap(app) for name, app in curation.apps.items()} == {
        name: None for name in APEX_SERVERS
    }
    assert {app.origin for app in curation.apps.values()} == {"vendored"}
    assert {app.source_repo_url for app in curation.apps.values()} == {
        "https://github.com/Mercor-Intelligence/archipelago"
    }
    assert {app.license_expression for app in curation.apps.values()} == {"Apache-2.0"}
    assert not any(app.source_commit for app in curation.apps.values())
    assert {
        app.state_dump_command for app in curation.apps.values() if app.is_stateful
    } == {"/usr/local/bin/apex-collect"}
    assert all(app.install_lines for app in curation.apps.values())


def test_every_apex_destructive_flag_is_an_unconfirmed_proposal() -> None:
    """M3 ruling 3, in the file rather than in a promise.

    The flags below were proposed by reading each server's tool registration
    and action enum; the principal confirms them. Every one carries
    `review = "pending"` and no app is signed -- which for a vendored app is
    allowed rather than blocking, so this test is what keeps the proposals
    honest once the gate has stopped enforcing them.
    """
    curation = read_curation_file(APEX_CURATION)
    tools = [
        (name, tool) for name, app in curation.apps.items() for tool in app.tools or ()
    ]

    assert len(tools) == 36
    assert all(tool.review == "pending" for _, tool in tools)
    assert all(tool.rationale for _, tool in tools)
    assert not any(app.reviewed_by or app.reviewed_at for app in curation.apps.values())
    assert {name for name, tool in tools if tool.is_destructive} == {
        "calendar_server",
        "chat_server",
        "code_execution_server",
        "docs_server",
        "mail_server",
        "pdf_server",
        "sheets_server",
        "slides_server",
    }


def test_no_apex_credential_entry_carries_anything_but_a_name() -> None:
    """A curation file lives in git; the schema is what keeps secrets out."""
    curation = read_curation_file(APEX_CURATION)

    credentials = [
        credential
        for app in curation.apps.values()
        for credential in app.credentials or ()
    ]

    assert {credential.env_var for credential in credentials} == {
        "EDGAR_USER_AGENT",
        "FMP_API_KEY",
        "FMP_DATABASE_URL",
        "FMP_OFFLINE_MODE",
        "FMP_LOG_LEVEL",
    }
    assert {
        credential.env_var for credential in credentials if credential.third_party_api
    } == {"EDGAR_USER_AGENT", "FMP_API_KEY"}
    assert not any(credential.required for credential in credentials)


def test_two_runs_over_the_same_tree_emit_byte_identical_manifests(
    tmp_path: Path,
) -> None:
    """116-E2's precondition.

    Two independently created databases can only be compared byte-for-byte
    if the manifest they were built from is itself byte-stable. Sorted lists,
    ordinal task order, and a provenance record with no wall clock in it are
    the three reasons this holds; this test is what notices when one of them
    stops holding.
    """
    source = tmp_path / "source"
    write_strict_harbor_tree(
        source, tasks=("zulu", "alpha", "mike"), shared_payload=b"w\n"
    )

    first = curate_dataset(source, curation_file_for(()), tmp_path / "first")
    second = curate_dataset(source, curation_file_for(()), tmp_path / "second")

    first_raw = (tmp_path / "first/harbor-dataset-manifest.v1.json").read_bytes()
    second_raw = (tmp_path / "second/harbor-dataset-manifest.v1.json").read_bytes()

    assert first_raw == second_raw
    assert first.manifest_digest == second.manifest_digest


def test_two_runs_emit_the_same_object_inventory(tmp_path: Path) -> None:
    source = tmp_path / "source"
    write_strict_harbor_tree(source, tasks=("a", "b"), shared_payload=b"w\n")

    curate_dataset(source, curation_file_for(()), tmp_path / "first")
    curate_dataset(source, curation_file_for(()), tmp_path / "second")

    def inventory(root: Path) -> set[str]:
        objects = root / "objects"
        return {
            item.relative_to(objects).as_posix()
            for item in objects.rglob("*")
            if item.is_file()
        }

    assert inventory(tmp_path / "first") == inventory(tmp_path / "second")


def test_an_unconvertible_member_becomes_a_conversion_failure_not_a_member(
    tmp_path: Path,
) -> None:
    """Two honest outcomes, kept apart.

    A member whose *app metadata* is incomplete stays a member and the
    importer refuses it with a code. A member whose *conversion* never
    finished is not a member at all. Collapsing these lets a conversion bug
    hide behind an app refusal.
    """
    source = tmp_path / "source"
    write_strict_harbor_tree(source, tasks=("good", "broken"), shared_payload=b"w\n")
    (source / "tasks/broken/instruction.md").unlink()

    envelope = curate_dataset(source, curation_file_for(()), tmp_path / "envelope")

    names = [task.harbor_name.rsplit("/", 1)[-1] for task in envelope.manifest.tasks]
    failures = {
        failure.source_task_id: failure.category
        for failure in envelope.manifest.conversion_failures
    }

    assert names == ["good"]
    assert failures == {"broken": "missing_instruction_or_criteria"}


def test_conversion_failures_are_sorted_by_source_task_id(tmp_path: Path) -> None:
    source = tmp_path / "source"
    write_strict_harbor_tree(source, tasks=("zed", "abe", "mid"), shared_payload=b"w\n")
    for name in ("zed", "abe", "mid"):
        (source / f"tasks/{name}/instruction.md").unlink()

    envelope = curate_dataset(source, curation_file_for(()), tmp_path / "envelope")
    ids = [failure.source_task_id for failure in envelope.manifest.conversion_failures]

    assert ids == sorted(ids)


def test_declared_dataset_toml_digest_mismatch_is_a_conversion_failure(
    tmp_path: Path,
) -> None:
    """Declared and computed are compared; neither is rewritten.

    The mismatch this pins is the one no tree can ever satisfy: inserting two
    characters after `sha256:` leaves a 66-character declaration, which is not
    a digest at all. A *well-formed* declaration that simply disagrees with the
    tree is the other case and stays what Task 2 made it -- recorded as
    `declared_digest_stale` evidence with the computed digest winning, pinned
    by `test_a_stale_declared_digest_is_recorded_as_evidence_not_refused`.
    Collapsing the two would refuse all 480 members of the real corpus, whose
    declarations are well-formed and uniformly stale, and publish an empty
    dataset.
    """
    source = tmp_path / "source"
    write_strict_harbor_tree(source, tasks=("alpha",), shared_payload=b"w\n")
    toml = source / "tasks/dataset.toml"
    toml.write_text(toml.read_text().replace("sha256:", "sha256:00", 1))

    envelope = curate_dataset(source, curation_file_for(()), tmp_path / "envelope")

    assert envelope.manifest.tasks == []
    assert [f.category for f in envelope.manifest.conversion_failures] == [
        "identity_collision_or_unstable_digest"
    ]


async def test_an_envelope_carrying_a_conversion_failure_still_passes_preflight(
    tmp_path: Path,
) -> None:
    """A failure record is part of the format, not an escape from it.

    `_validate_manifest` requires every `conversion_failures` entry to point at
    an object of kind `diagnostic` and to name a member that is not also a
    task. Asserting the categories alone would not notice either rule breaking,
    because the curator writes both halves.
    """
    source = tmp_path / "source"
    out = tmp_path / "envelope"
    write_strict_harbor_tree(source, tasks=("good", "broken"), shared_payload=b"w\n")
    (source / "tasks/broken/instruction.md").unlink()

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
    assert report.task_total == 1
    diagnostic = envelope.manifest.conversion_failures[0].diagnostic_digest
    assert (
        next(
            item for item in envelope.manifest.objects if item.digest == diagnostic
        ).kind
        == "diagnostic"
    )


def test_a_failed_member_leaves_no_object_behind_it(tmp_path: Path) -> None:
    """The importer reads every listed object and publishes the loose ones.

    A blob only a failed member ever referenced is bytes nothing points at:
    listed, it is validated, counted against the job's byte limits, and
    uploaded. Both directions are asserted, because a store that forgot an
    object it still has on disk and one that lists an object it deleted are
    different bugs with the same shape.
    """
    source = tmp_path / "source"
    out = tmp_path / "envelope"
    write_strict_harbor_tree(source, tasks=("good", "broken"), shared_payload=b"w\n")
    (source / "tasks/broken/environment/world.bin").write_bytes(b"only broken has me\n")
    (source / "tasks/broken/instruction.md").unlink()

    envelope = curate_dataset(source, curation_file_for(()), out)

    on_disk = {item.name for item in (out / "objects").rglob("*") if item.is_file()}
    declared = {
        item.digest.removeprefix("sha256:") for item in envelope.manifest.objects
    }
    assert on_disk == declared
    assert not (out / "tasks/broken").exists()
    assert digest_bytes(b"only broken has me\n") not in {
        item.digest for item in envelope.manifest.objects
    }


def test_a_failed_member_does_not_break_the_next_member_s_hardlinks(
    tmp_path: Path,
) -> None:
    """The link source for a non-0644 mode lives inside a task tree.

    An executable shares its content digest with every other copy of those
    bytes, but not its inode -- one inode carries one mode -- so the first file
    at 0755 becomes the link source for the rest. Discarding the failed member
    that happened to be first deletes that source, and the next member linking
    from it gets ENOENT reported as `link_failed`: a curator bug wearing a
    filesystem error's clothing, visible only when a failure precedes a
    success.
    """
    source = tmp_path / "source"
    write_strict_harbor_tree(source, tasks=("abroken", "bgood"), shared_payload=b"w\n")
    (source / "tasks/abroken/instruction.md").unlink()

    envelope = curate_dataset(source, curation_file_for(()), tmp_path / "envelope")

    script = tmp_path / "envelope/tasks/bgood/tests/test.sh"
    assert [task.source_task_id for task in envelope.manifest.tasks] == ["bgood"]
    assert script.read_bytes() == TEST_SCRIPT
    assert script.stat().st_mode & 0o111


def test_a_member_with_no_image_and_nothing_to_run_is_its_own_category(
    tmp_path: Path,
) -> None:
    """Both halves have to be absent before this fires.

    A non-Docker task is an ordinary Harbor task and a Docker task graded some
    other way has no `tests/`; only a member that names neither an image nor
    anything to run against it has nothing an execution engine could do. A
    check on either half alone would omit real members.
    """
    source = tmp_path / "source"
    write_strict_harbor_tree(source, tasks=("bare",), shared_payload=b"w\n")
    task_toml = source / "tasks/bare/task.toml"
    task_toml.write_text(
        "\n".join(
            line
            for line in task_toml.read_text().splitlines()
            if not line.startswith("docker_image")
        )
        + "\n"
    )
    shutil.rmtree(source / "tasks/bare/tests")

    envelope = curate_dataset(source, curation_file_for(()), tmp_path / "envelope")

    assert envelope.manifest.tasks == []
    assert [f.category for f in envelope.manifest.conversion_failures] == [
        "missing_image_or_verifier"
    ]


def test_a_docker_member_with_no_tests_directory_is_still_a_member(
    tmp_path: Path,
) -> None:
    """The other half of the pair above, so the check cannot quietly widen."""
    source = tmp_path / "source"
    write_strict_harbor_tree(source, tasks=("imaged",), shared_payload=b"w\n")
    shutil.rmtree(source / "tasks/imaged/tests")

    envelope = curate_dataset(source, curation_file_for(()), tmp_path / "envelope")

    assert [task.source_task_id for task in envelope.manifest.tasks] == ["imaged"]
    assert envelope.manifest.conversion_failures == []


def test_limit_takes_the_first_n_members_in_descriptor_order(tmp_path: Path) -> None:
    source = tmp_path / "source"
    write_strict_harbor_tree(
        source, tasks=("zulu", "alpha", "mike"), shared_payload=b"w\n"
    )

    envelope = curate_dataset(
        source, curation_file_for(()), tmp_path / "envelope", limit=2
    )

    assert [task.source_task_id for task in envelope.manifest.tasks] == [
        "zulu",
        "alpha",
    ]
    assert [task.ordinal for task in envelope.manifest.tasks] == [0, 1]


# --- Round 2: origin, the gates' end-to-end tests, and app records -----------


def test_an_incomplete_entry_refuses_the_dataset_and_names_the_field(
    tmp_path: Path,
) -> None:
    """The gate the milestone depends on, exercised through the curator.

    `curation_gap` had unit coverage and the two lines wiring it into
    `curate_dataset` had none, so deleting them left the suite green. The
    detail is asserted, not just the code: an operator fixing eleven apps one
    field at a time is reading exactly that string.
    """
    source = tmp_path / "source"
    write_strict_harbor_tree(
        source, tasks=("alpha",), shared_payload=b"w\n", servers=("calendar_server",)
    )
    curation = curation_file_for(("calendar_server",), omit="source_repo_url")

    with pytest.raises(CurationRefused) as caught:
        curate_dataset(source, curation, tmp_path / "envelope")

    assert caught.value.code == "app_incomplete"
    assert "calendar_server.source_repo_url" in caught.value.detail


@pytest.mark.parametrize("missing_field", ["state_dump_command", "state_dump_path"])
def test_a_stateful_app_owes_a_dump_contract(missing_field: str) -> None:
    """V1 refuses `is_stateful` without a dump contract; so does the curator.

    Reaching M1 with the gap is the same refusal a milestone later, and the
    corpus is where the answer is: `apex-collect` archives `/.apps_data`, and
    the shim names each server's directory under it.
    """
    curation = curation_file_for(("chat_server",), is_stateful=True, omit=missing_field)

    gap = curation_gap(curation.apps["chat_server"])

    assert gap is not None
    assert gap.field == missing_field


def test_a_stateful_declaration_agreeing_with_the_shim_is_accepted(
    tmp_path: Path,
) -> None:
    """The positive half of the cross-check, which had no test."""
    source = tmp_path / "source"
    write_strict_harbor_tree(
        source,
        tasks=("alpha",),
        shared_payload=b"w\n",
        servers=("chat_server",),
        runtime_state_locations={"chat_server": "/.apps_data/chat"},
    )
    curation = curation_file_for(("chat_server",), is_stateful=True)

    envelope = curate_dataset(source, curation, tmp_path / "envelope")

    assert [app.definition.is_stateful for app in envelope.manifest.apps] == [True]


def test_a_server_the_shim_says_nothing_about_may_be_declared_stateful(
    tmp_path: Path,
) -> None:
    """Silence is not a claim, and the check runs one way only.

    The shim gives `mail_server` `APP_MAIL_DATA_ROOT=/.apps_data/mail` and no
    `STATE_LOCATION`. Reading that absence as "not stateful" let the corpus
    override a human toward the laxer value -- and toward exemption from the
    dump contract, which is the requirement statefulness exists to trigger.
    """
    source = tmp_path / "source"
    write_strict_harbor_tree(
        source,
        tasks=("alpha",),
        shared_payload=b"w\n",
        servers=("mail_server",),
        runtime_state_locations={},
    )
    curation = curation_file_for(("mail_server",), is_stateful=True)

    envelope = curate_dataset(source, curation, tmp_path / "envelope")

    assert [app.definition.state_dump_path for app in envelope.manifest.apps] == [
        "/state"
    ]


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a 0000 file anyway")
def test_an_unreadable_runtime_shim_refuses_instead_of_skipping_the_check(
    tmp_path: Path,
) -> None:
    """A check that can no-op without complaining stops running (rule 6).

    `_Refusal` was caught wholesale, so a shim that was too big, unreadable,
    or replaced mid-read disabled the statefulness cross-check with no
    diagnostic anywhere. Absent is the only silence that is allowed.
    """
    source = tmp_path / "source"
    write_strict_harbor_tree(
        source,
        tasks=("alpha",),
        shared_payload=b"w\n",
        servers=("chat_server",),
        runtime_state_locations={"chat_server": "/.apps_data/chat"},
    )
    (source / "environment/runtime/apex-mcp").chmod(0o000)

    with pytest.raises(CurationRefused) as caught:
        curate_dataset(
            source, curation_file_for(("chat_server",)), tmp_path / "envelope"
        )

    assert caught.value.code == "app_state_unreadable"


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a 0000 directory anyway")
def test_an_unreadable_component_directory_is_not_reported_as_missing(
    tmp_path: Path,
) -> None:
    """A permission refusal diagnosed as "the directory is not there" sends an
    operator to fix a mapping that was right all along."""
    source = tmp_path / "source"
    write_strict_harbor_tree(
        source, tasks=("alpha",), shared_payload=b"w\n", servers=("calendar_server",)
    )
    (source / "environment/mcps/calendar_server").chmod(0o000)
    try:
        with pytest.raises(CurationRefused) as caught:
            curate_dataset(
                source,
                curation_file_for(("calendar_server",)),
                tmp_path / "envelope",
            )
    finally:
        (source / "environment/mcps/calendar_server").chmod(0o755)

    assert caught.value.code == "app_component_unreadable"


def test_a_non_https_source_repo_url_says_so_rather_than_nothing_stated() -> None:
    curation = curation_file_for(("calendar_server",))
    stated = curation.apps["calendar_server"].model_copy(
        update={"source_repo_url": "git@github.com:example/app.git"}
    )

    gap = curation_gap(stated)

    assert gap is not None
    assert gap.field == "source_repo_url"
    assert "https" in gap.reason
    assert "git@github.com:example/app.git" not in gap.reason


def test_a_review_without_a_date_is_incomplete() -> None:
    """The README and the file both say confirming means signing with both."""
    curation = curation_file_for(("calendar_server",), tools=("delete_file",))
    unsigned = curation.apps["calendar_server"].model_copy(update={"reviewed_at": ""})

    gap = curation_gap(unsigned)

    assert gap is not None
    assert gap.field == "tools_reviewed_by"


# --- origin: vendored apps carry the dataset's provenance -------------------


def test_a_vendored_app_needs_no_upstream_commit(tmp_path: Path) -> None:
    """Principal ruling, 2026-08-25.

    The four source fields exist for MCPs a user publishes from a git repo.
    APEX's eleven ship inside the dataset at `environment/mcps/`, so their
    provenance is the release that vendored them and their identity is the
    component tree digest the curator computes. Requiring a commit nobody
    recorded would refuse eleven apps to protect a field that does not apply.
    """
    curation = curation_file_for(
        ("calendar_server",), origin="vendored", omit="source_commit"
    )

    assert curation_gap(curation.apps["calendar_server"]) is None


def test_a_user_published_app_still_needs_its_commit() -> None:
    """The other half of the ruling: the gate is unchanged where it applies."""
    curation = curation_file_for(("calendar_server",), omit="source_commit")

    gap = curation_gap(curation.apps["calendar_server"])

    assert gap is not None
    assert gap.field == "source_commit"


def test_a_vendored_app_keeps_its_destructive_proposals_pending() -> None:
    """Recorded, not blocking. The principal confirms before publication; a
    vendored app is not held out of the envelope while that happens."""
    curation = curation_file_for(
        ("filesystem_server",),
        origin="vendored",
        tools=("delete_file",),
        reviewed_by=None,
    )

    assert curation_gap(curation.apps["filesystem_server"]) is None


def test_a_vendored_stateful_app_still_owes_a_dump_command() -> None:
    curation = curation_file_for(
        ("chat_server",), origin="vendored", is_stateful=True, omit="state_dump_command"
    )

    gap = curation_gap(curation.apps["chat_server"])

    assert gap is not None
    assert gap.field == "state_dump_command"


def test_a_vendored_app_publishes_the_null_commit_rather_than_a_guess(
    tmp_path: Path,
) -> None:
    """V1 requires a 40-character commit and the corpus records none.

    Git's own null object id is the one 40-character value that cannot be
    mistaken for a revision: `git checkout 000...0` fails loudly instead of
    landing on the wrong tree. The byte-exact identity is `component.digest`,
    which the curator computes from the tree it actually shipped.
    """
    source = tmp_path / "source"
    write_strict_harbor_tree(
        source, tasks=("alpha",), shared_payload=b"w\n", servers=("calendar_server",)
    )
    curation = curation_file_for(
        ("calendar_server",), origin="vendored", omit="source_commit"
    )

    envelope = curate_dataset(source, curation, tmp_path / "envelope")

    assert [app.definition.source_commit for app in envelope.manifest.apps] == [
        "0" * 40
    ]


# --- app records ------------------------------------------------------------


def test_a_declared_server_becomes_an_app_record_over_its_component_tree(
    tmp_path: Path,
) -> None:
    """The component tree travels with the envelope, hashed the way M1 hashes
    it -- `directory_digest`, not `harbor_content_digest`: a component tree is
    not a Harbor bundle and the importer re-derives the former."""
    source = tmp_path / "source"
    write_strict_harbor_tree(
        source, tasks=("alpha",), shared_payload=b"w\n", servers=("calendar_server",)
    )

    envelope = curate_dataset(
        source, curation_file_for(("calendar_server",)), tmp_path / "envelope"
    )

    assert len(envelope.manifest.apps) == 1
    app = envelope.manifest.apps[0]
    assert app.identity == "fixture-calendar-server"
    assert app.component.path == "components/fixture-calendar-server"
    assert app.component.kind == "catalog_app"
    assert app.component.digest == directory_digest(
        tmp_path / "envelope/components/fixture-calendar-server"
    )
    assert app.definition.transport == "stdio"
    assert app.definition.command == "/usr/local/bin/apex-mcp"
    assert app.definition.args == ["calendar_server"]
    assert app.definition.image_ref == "fixture-env:1.0.0"


def test_every_task_names_the_apps_it_declares(tmp_path: Path) -> None:
    source = tmp_path / "source"
    write_strict_harbor_tree(
        source,
        tasks=("alpha", "beta"),
        shared_payload=b"w\n",
        servers=("chat_server", "calendar_server"),
    )

    envelope = curate_dataset(
        source,
        curation_file_for(("chat_server", "calendar_server")),
        tmp_path / "envelope",
    )

    identities = [app.identity for app in envelope.manifest.apps]
    assert identities == sorted(identities)
    for task in envelope.manifest.tasks:
        assert task.app_identities == sorted(identities)


def test_two_runs_with_apps_emit_byte_identical_manifests(tmp_path: Path) -> None:
    source = tmp_path / "source"
    write_strict_harbor_tree(
        source,
        tasks=("zulu", "alpha"),
        shared_payload=b"w\n",
        servers=("chat_server", "calendar_server"),
    )
    curation = curation_file_for(("chat_server", "calendar_server"))

    first = curate_dataset(source, curation, tmp_path / "first")
    second = curate_dataset(source, curation, tmp_path / "second")

    assert (tmp_path / "first/harbor-dataset-manifest.v1.json").read_bytes() == (
        tmp_path / "second/harbor-dataset-manifest.v1.json"
    ).read_bytes()
    assert first.manifest_digest == second.manifest_digest


def test_a_server_declared_twice_with_different_arguments_is_refused(
    tmp_path: Path,
) -> None:
    """One app, one definition. Two tasks disagreeing about how to start the
    same server is a corpus fact the curator cannot average."""
    source = tmp_path / "source"
    write_strict_harbor_tree(
        source, tasks=("alpha", "beta"), shared_payload=b"w\n", servers=("chat_server",)
    )
    toml = source / "tasks/beta/task.toml"
    toml.write_text(toml.read_text().replace('args = ["chat_server"]', 'args = ["-x"]'))

    with pytest.raises(CurationRefused) as caught:
        curate_dataset(
            source, curation_file_for(("chat_server",)), tmp_path / "envelope"
        )

    assert caught.value.code == "app_declaration_conflict"


def test_a_declared_tree_digest_that_disagrees_with_the_tree_is_refused(
    tmp_path: Path,
) -> None:
    """A pinned digest is a receipt; a receipt that does not match is the
    whole reason to write one down."""
    source = tmp_path / "source"
    write_strict_harbor_tree(
        source, tasks=("alpha",), shared_payload=b"w\n", servers=("calendar_server",)
    )
    curation = curation_file_for(("calendar_server",), origin="vendored")
    pinned = curation.model_copy(
        update={
            "apps": {
                "calendar_server": curation.apps["calendar_server"].model_copy(
                    update={"source_tree_digest": f"sha256:{'0' * 64}"}
                )
            }
        }
    )

    with pytest.raises(CurationRefused) as caught:
        curate_dataset(source, pinned, tmp_path / "envelope")

    assert caught.value.code == "app_tree_digest_mismatch"


def test_two_declared_apps_sharing_a_slug_are_refused(tmp_path: Path) -> None:
    """Two components at one envelope path, and `_validate_manifest` refuses
    duplicate identities. Catching it here names the two servers."""
    source = tmp_path / "source"
    write_strict_harbor_tree(
        source,
        tasks=("alpha",),
        shared_payload=b"w\n",
        servers=("chat_server", "calendar_server"),
    )
    curation = curation_file_for(("chat_server", "calendar_server"))
    collided = curation.model_copy(
        update={
            "apps": {
                name: app.model_copy(update={"slug": "same", "identity": "same"})
                for name, app in curation.apps.items()
            }
        }
    )

    with pytest.raises(CurationRefused) as caught:
        curate_dataset(source, collided, tmp_path / "envelope")

    assert caught.value.code == "app_identity_collision"


def test_the_object_inventory_is_ordered_by_digest(tmp_path: Path) -> None:
    """Two runs in one process share the filesystem's order, so a manifest
    built from an insertion-ordered dict compares equal to itself and the
    determinism tests stay green. The order is asserted directly instead."""
    source = tmp_path / "source"
    write_strict_harbor_tree(
        source,
        tasks=("zulu", "alpha", "mike"),
        shared_payload=b"w\n",
        servers=("chat_server", "calendar_server"),
        extra_files={
            "environment/one.bin": (b"one\n", 0o644),
            "environment/two.bin": (b"two\n", 0o644),
            "environment/three.sh": (b"#!/bin/sh\nexit 1\n", 0o755),
        },
    )

    envelope = curate_dataset(
        source,
        curation_file_for(("chat_server", "calendar_server")),
        tmp_path / "envelope",
    )

    digests = [item.digest for item in envelope.manifest.objects]
    assert len(digests) > 5
    assert digests == sorted(digests)


def test_reversing_every_directory_listing_changes_no_manifest_byte(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The property the two-run determinism tests cannot reach.

    `readdir` order is the filesystem's, and the corpus is read over an SMB
    export whose order matches no local disk. If any of it reached the emitted
    document, two machines curating the same bytes would publish two digests.
    """
    source = tmp_path / "source"
    write_strict_harbor_tree(
        source,
        tasks=("zulu", "alpha"),
        shared_payload=b"w\n",
        servers=("chat_server", "calendar_server"),
        extra_files={
            "environment/one.bin": (b"one\n", 0o644),
            "environment/nested/two.bin": (b"two\n", 0o644),
        },
    )
    curation = curation_file_for(("chat_server", "calendar_server"))
    forward = curate_dataset(source, curation, tmp_path / "forward")

    reverse_scandir(monkeypatch)
    reversed_run = curate_dataset(source, curation, tmp_path / "reversed")

    assert (tmp_path / "forward/harbor-dataset-manifest.v1.json").read_bytes() == (
        tmp_path / "reversed/harbor-dataset-manifest.v1.json"
    ).read_bytes()
    assert forward.manifest_digest == reversed_run.manifest_digest


def test_a_resource_limit_names_the_same_file_in_any_directory_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What the walk's own sort holds up.

    `encode_layer_manifest` sorts entries by path, so the manifest survives an
    unsorted walk on its own. The refusal does not: which file trips a limit
    first is decided by the order the walk visits them, and an operator told
    to look at a different file on every run cannot act on the message.
    """
    source = tmp_path / "source"
    write_strict_harbor_tree(
        source,
        tasks=("alpha",),
        shared_payload=b"w\n",
        extra_files={
            "environment/aaa.bin": (b"a\n", 0o644),
            "environment/zzz.bin": (b"z\n", 0o644),
        },
    )
    limits = ImportLimits(max_files_per_task=2)

    with pytest.raises(CurationRefused) as forward:
        curate_dataset(
            source, curation_file_for(()), tmp_path / "forward", limits=limits
        )
    reverse_scandir(monkeypatch)
    with pytest.raises(CurationRefused) as backward:
        curate_dataset(
            source, curation_file_for(()), tmp_path / "reversed", limits=limits
        )

    assert forward.value.code == backward.value.code == "resource_limit"
    assert forward.value.detail == backward.value.detail
