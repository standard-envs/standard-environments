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
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from unittest.mock import Mock

import pytest
from harbor_dataset_curate_support import (
    TEST_SCRIPT,
    hook_absorb,
    inflate_staged_reads,
    reverse_scandir,
    write_strict_harbor_tree,
)

from ge_api.services.harbor_dataset_curate import (
    _DIGEST_CACHE_FILENAME,
    _DIR_MODE,
    _POOL_DIRNAME,
    _STAGING,
    CurationRefused,
    _Counters,
    _DigestCache,
    _license_candidates,
    _ObjectStore,
    _pool_object_path,
    curate_dataset,
    digest_bytes,
    prune_pool,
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
from ge_core.task_taxonomy import TaxonomyEvidence
from ge_core.taxonomy_evidence import taxonomy_evidence_digest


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

    envelope = curate_dataset(source, out)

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


def test_logical_dataset_can_select_a_nondefault_catalog_tasks_directory(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    write_strict_harbor_tree(source, tasks=("alpha", "beta"), shared_payload=b"world\n")
    (source / "tasks").rename(source / "tasks-plus_5_tools")

    envelope = curate_dataset(
        source,
        tmp_path / "envelope",
        source_tasks_path=PurePosixPath("tasks-plus_5_tools"),
    )

    assert [task.source_task_id for task in envelope.manifest.tasks] == [
        "alpha",
        "beta",
    ]
    assert all(
        task.bundle_path.startswith("tasks/") for task in envelope.manifest.tasks
    )


def test_curator_synthesizes_description_from_task_metadata_when_missing(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    write_strict_harbor_tree(source, tasks=("alpha", "beta"), shared_payload=b"world\n")
    manifest = source / "tasks/dataset.toml"
    manifest.write_text(
        manifest.read_text().replace(
            'description = "Strict Harbor fixture dataset."\n', ""
        )
    )

    partial = curate_dataset(source, tmp_path / "partial", limit=1)
    full = curate_dataset(source, tmp_path / "envelope")

    assert len(partial.manifest.tasks) == 1
    assert len(full.manifest.tasks) == 2
    summaries = [
        partial.manifest.dataset.description,
        full.manifest.dataset.description,
    ]
    assert summaries == ["Strict Harbor is a benchmark."] * 2
    digests = [
        taxonomy_evidence_digest(
            TaxonomyEvidence(
                task_id="alpha", benchmark_id="strict-harbor", summary=summary
            )
        )
        for summary in summaries
    ]
    assert digests[0] == digests[1]


def test_curator_reads_only_explicit_dataset_taxonomy_from_readme(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    write_strict_harbor_tree(source, tasks=("alpha",), shared_payload=b"world\n")
    original_instruction = (source / "tasks/alpha/instruction.md").read_text()
    (source / "README.md").write_text(
        "# Dataset overview\n"
        "This benchmark mentions finance research in prose.\n"
        "## Domain: Financial Services\n"
        "| Category | Research |\n"
    )

    envelope = curate_dataset(source, tmp_path / "envelope")

    assert envelope.manifest.dataset.domain == "Financial Services"
    assert envelope.manifest.dataset.category == "Research"
    assert (
        tmp_path / "envelope/tasks/alpha/instruction.md"
    ).read_text() == original_instruction


def test_curator_omits_extraction_when_evidence_is_not_declared(
    tmp_path: Path,
) -> None:
    """Omitted license_evidence is UNKNOWN even with a real marker (P2)."""
    source = tmp_path / "source"
    write_strict_harbor_tree(source, tasks=("alpha",), shared_payload=b"world\n")
    (source / "README.md").write_text("# Overview\n## License: MIT\n")

    envelope = curate_dataset(source, tmp_path / "envelope")

    assert envelope.manifest.provenance.license_expression == "UNKNOWN"
    assert envelope.manifest.provenance.license_source is None


def test_curator_declared_empty_evidence_is_unknown_even_with_a_readme_marker(
    tmp_path: Path,
) -> None:
    """Declared-empty license_evidence behaves like omitted (P2)."""
    source = tmp_path / "source"
    write_strict_harbor_tree(source, tasks=("alpha",), shared_payload=b"world\n")
    (source / "README.md").write_text("# Overview\n## License: MIT\n")

    envelope = curate_dataset(source, tmp_path / "envelope", license_evidence={})

    assert envelope.manifest.provenance.license_expression == "UNKNOWN"
    assert envelope.manifest.provenance.license_source is None


def test_curator_extracts_license_from_declared_readme_marker(tmp_path: Path) -> None:
    source = tmp_path / "source"
    write_strict_harbor_tree(source, tasks=("alpha",), shared_payload=b"world\n")
    readme_bytes = b"# Overview\n## License: MIT\n"
    (source / "README.md").write_bytes(readme_bytes)

    envelope = curate_dataset(
        source,
        tmp_path / "envelope",
        license_evidence={"README.md": digest_bytes(readme_bytes)},
    )

    assert envelope.manifest.provenance.license_expression == "MIT"
    assert envelope.manifest.provenance.license_source == (
        "urn:ge:harbor-dataset-license:fixture/strict-harbor:"
        "readme.heading.license:README.md"
    )


def test_curator_extracts_license_from_declared_readme_list_item(
    tmp_path: Path,
) -> None:
    """The form bundle READMEs use: a list item with a source note (not a heading)."""
    source = tmp_path / "source"
    write_strict_harbor_tree(source, tasks=("alpha",), shared_payload=b"world\n")
    readme_bytes = (
        b"# bigdocs-bench\n\n## Provenance\n\n"
        b"- Source: `ServiceNow/BigDocs-Bench`\n"
        b"- License: CC-BY-4.0 (dataset card)\n"
    )
    (source / "README.md").write_bytes(readme_bytes)

    envelope = curate_dataset(
        source,
        tmp_path / "envelope",
        license_evidence={"README.md": digest_bytes(readme_bytes)},
    )

    assert envelope.manifest.provenance.license_expression == "CC-BY-4.0"
    assert envelope.manifest.provenance.license_source == (
        "urn:ge:harbor-dataset-license:fixture/strict-harbor:"
        "readme.heading.license:README.md"
    )


def test_curator_defaults_to_unknown_license_without_explicit_evidence(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    write_strict_harbor_tree(source, tasks=("alpha",), shared_payload=b"world\n")
    (source / "README.md").write_text(
        "This benchmark mentions the MIT license in passing.\n"
    )

    envelope = curate_dataset(source, tmp_path / "envelope")

    assert envelope.manifest.provenance.license_expression == "UNKNOWN"
    assert envelope.manifest.provenance.license_source is None


def test_curator_trusts_a_license_file_matching_admitted_evidence(
    tmp_path: Path,
) -> None:
    """Ticket 134 P2-a: unchanged evidence passes."""
    source = tmp_path / "source"
    write_strict_harbor_tree(source, tasks=("alpha",), shared_payload=b"world\n")
    license_bytes = b"Apache License\nVersion 2.0, January 2004\n"
    (source / "LICENSE").write_bytes(license_bytes)

    envelope = curate_dataset(
        source,
        tmp_path / "envelope",
        license_evidence={"LICENSE": digest_bytes(license_bytes)},
    )

    assert envelope.manifest.provenance.license_expression == "Apache-2.0"


def test_curator_refuses_a_license_file_edited_after_admission(
    tmp_path: Path,
) -> None:
    """Ticket 134 P2-a: an edited LICENSE file is refused, not silently trusted."""
    source = tmp_path / "source"
    write_strict_harbor_tree(source, tasks=("alpha",), shared_payload=b"world\n")
    (source / "LICENSE").write_text("Apache License\nVersion 2.0, January 2004\n")

    with pytest.raises(CurationRefused) as caught:
        curate_dataset(
            source,
            tmp_path / "envelope",
            license_evidence={"LICENSE": digest_bytes(b"a different admitted file")},
        )

    assert caught.value.code == "license_evidence_mismatch"
    assert caught.value.detail == "LICENSE"


def test_curator_refuses_a_readme_changed_after_admission_read_it(
    tmp_path: Path,
) -> None:
    """Admission's reported README digest still pins what curation extracts from."""
    source = tmp_path / "source"
    write_strict_harbor_tree(source, tasks=("alpha",), shared_payload=b"world\n")
    (source / "README.md").write_bytes(b"# Overview\n## License: MIT\n")

    with pytest.raises(CurationRefused) as caught:
        curate_dataset(
            source,
            tmp_path / "envelope",
            license_evidence={"README.md": digest_bytes(b"# what admission read\n")},
        )

    assert caught.value.code == "license_evidence_mismatch"
    assert caught.value.detail == "README.md"


def test_curator_bounds_the_total_license_text_it_reads(tmp_path: Path) -> None:
    """READMEs read as they are now still count against the licence evidence cap."""
    source = tmp_path / "source"
    write_strict_harbor_tree(source, tasks=("alpha",), shared_payload=b"world\n")
    (source / "README.md").write_bytes(b"# Overview\n" + b"x" * 400)

    with pytest.raises(CurationRefused) as caught:
        curate_dataset(
            source,
            tmp_path / "envelope",
            limits=ImportLimits(max_license_evidence_bytes=300),
            license_evidence={"README.md": digest_bytes(b"# Overview\n")},
        )

    assert caught.value.code == "license_evidence_too_large"


def test_curator_refuses_a_license_file_that_appeared_after_admission(
    tmp_path: Path,
) -> None:
    """Ticket 134 P2-a: a new README/LICENSE not covered by evidence is refused."""
    source = tmp_path / "source"
    write_strict_harbor_tree(source, tasks=("alpha",), shared_payload=b"world\n")
    (source / "LICENSE").write_text("Apache License\nVersion 2.0, January 2004\n")

    with pytest.raises(CurationRefused) as caught:
        curate_dataset(
            source,
            tmp_path / "envelope",
            # Evidence is active for this admission, but only ever named a
            # different file -- this LICENSE was never reviewed.
            license_evidence={"README.md": digest_bytes(b"unrelated evidence")},
        )

    assert caught.value.code == "license_evidence_mismatch"
    assert caught.value.detail == "LICENSE"


def test_curator_refuses_an_oversize_undeclared_license_file(tmp_path: Path) -> None:
    """An undeclared candidate refused for any reason but missing is not absent (P2)."""
    source = tmp_path / "source"
    write_strict_harbor_tree(source, tasks=("alpha",), shared_payload=b"world\n")
    readme_bytes = b"# Overview\n"
    (source / "README.md").write_bytes(readme_bytes)
    (source / "LICENSE").write_bytes(b"x" * 500)

    with pytest.raises(CurationRefused) as caught:
        curate_dataset(
            source,
            tmp_path / "envelope",
            limits=ImportLimits(max_manifest_bytes=300),
            license_evidence={"README.md": digest_bytes(readme_bytes)},
        )

    assert caught.value.code == "license_evidence_mismatch"
    assert caught.value.detail == "LICENSE"


def test_curator_is_unaffected_by_a_genuinely_missing_undeclared_license(
    tmp_path: Path,
) -> None:
    """A merely-absent undeclared candidate is not the same as a refused one (P2)."""
    source = tmp_path / "source"
    write_strict_harbor_tree(source, tasks=("alpha",), shared_payload=b"world\n")
    readme_bytes = b"# Overview\n## License: MIT\n"
    (source / "README.md").write_bytes(readme_bytes)

    envelope = curate_dataset(
        source,
        tmp_path / "envelope",
        license_evidence={"README.md": digest_bytes(readme_bytes)},
    )

    assert envelope.manifest.provenance.license_expression == "MIT"


def test_curator_refuses_a_declared_readme_deleted_after_admission(
    tmp_path: Path,
) -> None:
    """Ticket 134 P2-a: evidence for a README that no longer exists refuses."""
    source = tmp_path / "source"
    write_strict_harbor_tree(source, tasks=("alpha",), shared_payload=b"world\n")
    (source / "LICENSE").write_text("Apache License\nVersion 2.0, January 2004\n")
    license_bytes = (source / "LICENSE").read_bytes()

    with pytest.raises(CurationRefused) as caught:
        curate_dataset(
            source,
            tmp_path / "envelope",
            license_evidence={
                "README.md": digest_bytes(b"the README admission reviewed"),
                "LICENSE": digest_bytes(license_bytes),
            },
        )

    assert caught.value.code == "license_evidence_mismatch"
    assert caught.value.detail == "README.md"


def test_curator_refuses_a_declared_license_deleted_after_admission(
    tmp_path: Path,
) -> None:
    """Ticket 134 P2-a: evidence for a LICENSE that no longer exists refuses."""
    source = tmp_path / "source"
    write_strict_harbor_tree(source, tasks=("alpha",), shared_payload=b"world\n")
    (source / "README.md").write_text("# Overview\n")
    readme_bytes = (source / "README.md").read_bytes()

    with pytest.raises(CurationRefused) as caught:
        curate_dataset(
            source,
            tmp_path / "envelope",
            license_evidence={
                "README.md": digest_bytes(readme_bytes),
                "LICENSE": digest_bytes(b"the LICENSE admission reviewed"),
            },
        )

    assert caught.value.code == "license_evidence_mismatch"
    assert caught.value.detail == "LICENSE"


def test_curator_projects_approved_product_metadata_and_null_waivers(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    write_strict_harbor_tree(source, tasks=("alpha",), shared_payload=b"world\n")
    (source / "README.md").write_text(
        "## Domain: Unapproved domain\n| Category | Unapproved category |\n"
    )

    envelope = curate_dataset(
        source,
        tmp_path / "envelope",
        product_metadata={
            "title": "Approved title",
            "summary": "Approved summary.",
            "domain": None,
            "category": "Approved category",
        },
    )

    assert envelope.manifest.dataset.title == "Approved title"
    assert envelope.manifest.dataset.description == "Approved summary."
    assert envelope.manifest.dataset.domain is None
    assert envelope.manifest.dataset.category == "Approved category"


def test_curator_records_resolved_source_publication_metadata(tmp_path: Path) -> None:
    source = tmp_path / "source"
    write_strict_harbor_tree(source, tasks=("alpha",), shared_payload=b"world\n")

    envelope = curate_dataset(
        source,
        tmp_path / "envelope",
        source_upstream="https://huggingface.co/datasets/example/strict-harbor",
        source_published_at=datetime(2026, 6, 18, 21, 9, 53, tzinfo=UTC),
    )

    assert envelope.manifest.provenance.upstream == (
        "https://huggingface.co/datasets/example/strict-harbor"
    )
    assert envelope.manifest.provenance.source_published_at == datetime(
        2026, 6, 18, 21, 9, 53, tzinfo=UTC
    )


def test_logical_dataset_wraps_private_path_refusals(tmp_path: Path) -> None:
    source = tmp_path / "source"
    write_strict_harbor_tree(source, tasks=("alpha",), shared_payload=b"world\n")

    with pytest.raises(CurationRefused) as caught:
        curate_dataset(
            source,
            tmp_path / "envelope",
            source_tasks_path=PurePosixPath("tasks\\private"),
        )

    assert caught.value.code == "path_forbidden"
    assert caught.value.detail == "tasks\\private"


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

    envelope = curate_dataset(source, out)

    assert envelope.metrics.unique_bytes < envelope.metrics.logical_bytes


def test_ordinals_follow_dataset_toml_order_not_lexical_order(tmp_path: Path) -> None:
    source = tmp_path / "source"
    out = tmp_path / "envelope"
    write_strict_harbor_tree(
        source, tasks=("zulu", "alpha", "mike"), shared_payload=b"w\n"
    )

    envelope = curate_dataset(source, out)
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
        curate_dataset(source, out)

    assert "tasks/alpha/environment/link" in str(caught.value)


def test_the_emitted_tree_is_what_the_reader_expects(tmp_path: Path) -> None:
    """The envelope is only useful if the merged M1 reader can read it."""
    source = tmp_path / "source"
    out = tmp_path / "envelope"
    write_strict_harbor_tree(source, tasks=("alpha",), shared_payload=b"w\n")

    envelope = curate_dataset(source, out)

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

    envelope = curate_dataset(source, out)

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

    envelope = curate_dataset(source, out)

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
        curate_dataset(source, out, limits=ImportLimits(max_file_bytes=8))

    assert "resource_limit" in str(caught.value)


def test_a_path_deeper_than_the_limit_is_refused(tmp_path: Path) -> None:
    source = tmp_path / "source"
    out = tmp_path / "envelope"
    write_strict_harbor_tree(source, tasks=("alpha",), shared_payload=b"w\n")

    with pytest.raises(CurationRefused) as caught:
        curate_dataset(source, out, limits=ImportLimits(max_path_depth=1))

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

    published_at = datetime(2026, 6, 18, 21, 9, 53, tzinfo=UTC)
    envelope = curate_dataset(source, out, source_published_at=published_at)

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
    assert envelope.manifest.provenance.source_published_at == published_at


def test_dateless_curation_omits_source_publication_date_from_manifest(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    out = tmp_path / "envelope"
    write_strict_harbor_tree(source, tasks=("alpha",), shared_payload=b"world\n")

    curate_dataset(source, out)

    document = json.loads((out / "harbor-dataset-manifest.v1.json").read_bytes())
    assert "source_published_at" not in document["provenance"]
    assert "source_published_at_source" not in document["provenance"]
    assert "source_published_at_kind" not in document["provenance"]


async def test_curation_records_and_validates_date_provenance(
    tmp_path: Path,
) -> None:
    """Date provenance round-trips through strict import and refuses bad fields."""
    source = tmp_path / "source"
    out = tmp_path / "envelope"
    write_strict_harbor_tree(source, tasks=("alpha",), shared_payload=b"world\n")

    published_at = datetime(2026, 11, 3, 20, 39, 5, tzinfo=UTC)
    published_source = (
        "https://github.com/harbor-framework/terminal-bench/releases/tag/v4.1.0"
    )
    envelope = curate_dataset(
        source,
        out,
        source_published_at=published_at,
        source_published_at_source=published_source,
        source_published_at_kind="upstream_release",
    )
    assert envelope.manifest.provenance.source_published_at_source == published_source
    assert envelope.manifest.provenance.source_published_at_kind == "upstream_release"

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

    with pytest.raises(CurationRefused, match="manifest_schema_invalid"):
        curate_dataset(
            source,
            tmp_path / "bad-no-date",
            source_published_at_kind="upstream_release",
        )
    with pytest.raises(CurationRefused, match="manifest_schema_invalid"):
        curate_dataset(
            source,
            tmp_path / "bad-no-kind",
            source_published_at=published_at,
            source_published_at_source=published_source,
        )
    with pytest.raises(CurationRefused, match="manifest_schema_invalid"):
        curate_dataset(
            source,
            tmp_path / "bad-scheme",
            source_published_at=published_at,
            source_published_at_source="http://example.invalid/date",
            source_published_at_kind="upstream_release",
        )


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

    envelope = curate_dataset(source, out)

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


def test_a_listed_name_that_will_not_resolve_says_so_with_its_errno(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A name `readdir` returned and `stat` refuses is not a replacement.

    The walk collects every name in a directory and only then stats them, so a
    name can be listed and still fail to resolve. Until this test that was
    reported as `member_replaced`, which sends the reader hunting for a source
    tree mutating under the walk. It cost twenty minutes of exactly that on the
    real APEX export, where 117 files across 37 members return ENOENT because
    the macOS SMB client passes the server's NFD bytes through `readdir` and
    normalizes them to NFC before putting a name on the wire.

    The errno is the part that earns its keep: ENOENT, EACCES and EIO are three
    different problems with three different answers, and the code alone cannot
    tell them apart.
    """
    source = tmp_path / "source"
    out = tmp_path / "envelope"
    write_strict_harbor_tree(source, tasks=("alpha",), shared_payload=b"w\n")
    doomed = source / "tasks/alpha/instruction.md"

    def vanish() -> None:
        # `environment` sorts before `instruction.md`, so the task root's names
        # are already collected when this runs and the walk will still try to
        # stat a file that is no longer there.
        doomed.unlink()

    hook_absorb(monkeypatch, relative="environment/world.bin", action=vanish)

    with pytest.raises(CurationRefused) as caught:
        curate_dataset(source, out)

    assert caught.value.code == "member_unreadable"
    assert caught.value.detail.startswith("tasks/alpha/instruction.md: ")
    assert f"errno {errno.ENOENT}" in caught.value.detail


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
        curate_dataset(source, out)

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
        curate_dataset(source, out)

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
        curate_dataset(source, out)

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
    curate_dataset(source, tmp_path / "control_root" / "control", limits=limits)

    inflate_staged_reads(monkeypatch, extra=8192)

    # A fresh envelope-root parent, not `tmp_path` itself: the control run
    # above proved every file's digest and populated the shared cross-run
    # pool for it, and this fault has to be seen by a real `_stage` read
    # rather than skipped by the cache the control run just earned.
    with pytest.raises(CurationRefused) as caught:
        curate_dataset(source, tmp_path / "faulted_root" / "faulted", limits=limits)

    assert caught.value.code == "resource_limit"


def test_the_entry_budget_for_one_task_is_enforced(tmp_path: Path) -> None:
    """Entries are counted as they are scanned, before anything is opened."""
    source = tmp_path / "source"
    write_strict_harbor_tree(source, tasks=("alpha",), shared_payload=b"w\n")

    with pytest.raises(CurationRefused) as caught:
        curate_dataset(
            source,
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
    clean = curate_dataset(source, tmp_path / "clean")

    with pytest.raises(CurationRefused) as caught:
        curate_dataset(
            source,
            tmp_path / "envelope",
            limits=ImportLimits(max_job_bytes=clean.metrics.logical_bytes - 1),
        )

    assert caught.value.code == "resource_limit"
    assert "tasks/beta" in str(caught.value)


def test_a_path_longer_than_the_byte_budget_is_refused(tmp_path: Path) -> None:
    """Path length is a limit the reader applies, so the writer applies it too.

    Twenty bytes clears `tasks/dataset.toml` (18) and every task-relative path
    in the fixture except `environment/world.bin`, which is twenty-one -- so
    the refusal is the walk's, not the descriptor read's.
    """
    source = tmp_path / "source"
    write_strict_harbor_tree(source, tasks=("alpha",), shared_payload=b"w\n")

    with pytest.raises(CurationRefused) as caught:
        curate_dataset(
            source,
            tmp_path / "envelope",
            limits=ImportLimits(max_path_bytes=20),
        )

    assert caught.value.code == "resource_limit"
    assert "tasks/alpha/environment/world.bin" in str(caught.value)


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
        curate_dataset(source, out, limits=ImportLimits(max_tasks=1))

    assert caught.value.code == "resource_limit"
    assert not (out / "tasks").exists()


def test_the_staging_directory_does_not_survive_a_refusal(tmp_path: Path) -> None:
    """A dot-directory left inside the envelope is a tree M3 later walks."""
    source = tmp_path / "source"
    out = tmp_path / "envelope"
    write_strict_harbor_tree(source, tasks=("alpha",), shared_payload=b"w\n")
    (source / "tasks/alpha/environment/link").symlink_to("world.bin")

    with pytest.raises(CurationRefused):
        curate_dataset(source, out)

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
        curate_dataset(source, out)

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
        curate_dataset(source, out)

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
        curate_dataset(source, out)
    finally:
        os.umask(previous)

    modes = {
        path.relative_to(out).as_posix() or ".": path.stat().st_mode & 0o777
        for path in [out, *(item for item in out.rglob("*") if item.is_dir())]
    }

    assert set(modes.values()) == {_DIR_MODE}, modes
    assert modes["."] == _DIR_MODE
    assert any(name.startswith("objects/sha256/") for name in modes)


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

    first = curate_dataset(source, tmp_path / "first")
    second = curate_dataset(source, tmp_path / "second")

    first_raw = (tmp_path / "first/harbor-dataset-manifest.v1.json").read_bytes()
    second_raw = (tmp_path / "second/harbor-dataset-manifest.v1.json").read_bytes()

    assert first_raw == second_raw
    assert first.manifest_digest == second.manifest_digest


def test_two_runs_emit_the_same_object_inventory(tmp_path: Path) -> None:
    source = tmp_path / "source"
    write_strict_harbor_tree(source, tasks=("a", "b"), shared_payload=b"w\n")

    curate_dataset(source, tmp_path / "first")
    curate_dataset(source, tmp_path / "second")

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

    envelope = curate_dataset(source, tmp_path / "envelope")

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

    envelope = curate_dataset(source, tmp_path / "envelope")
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

    envelope = curate_dataset(source, tmp_path / "envelope")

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

    envelope = curate_dataset(source, out)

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

    envelope = curate_dataset(source, out)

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

    envelope = curate_dataset(source, tmp_path / "envelope")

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

    envelope = curate_dataset(source, tmp_path / "envelope")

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

    envelope = curate_dataset(source, tmp_path / "envelope")

    assert [task.source_task_id for task in envelope.manifest.tasks] == ["imaged"]
    assert envelope.manifest.conversion_failures == []


def test_limit_takes_the_first_n_members_in_descriptor_order(tmp_path: Path) -> None:
    source = tmp_path / "source"
    write_strict_harbor_tree(
        source, tasks=("zulu", "alpha", "mike"), shared_payload=b"w\n"
    )

    envelope = curate_dataset(source, tmp_path / "envelope", limit=2)

    assert [task.source_task_id for task in envelope.manifest.tasks] == [
        "zulu",
        "alpha",
    ]
    assert [task.ordinal for task in envelope.manifest.tasks] == [0, 1]


# --- Round 2: origin, the gates' end-to-end tests, and app records -----------


# --- origin: vendored apps carry the dataset's provenance -------------------


# --- app records ------------------------------------------------------------


def test_the_object_inventory_is_ordered_by_digest(tmp_path: Path) -> None:
    """Two runs in one process share the filesystem's order, so a manifest
    built from an insertion-ordered dict compares equal to itself and the
    determinism tests stay green. The order is asserted directly instead."""
    source = tmp_path / "source"
    write_strict_harbor_tree(
        source,
        tasks=("zulu", "alpha", "mike"),
        shared_payload=b"w\n",
        extra_files={
            "environment/one.bin": (b"one\n", 0o644),
            "environment/two.bin": (b"two\n", 0o644),
            "environment/three.sh": (b"#!/bin/sh\nexit 1\n", 0o755),
            "environment/four.bin": (b"four\n", 0o644),
            "environment/five.bin": (b"five\n", 0o644),
        },
    )

    envelope = curate_dataset(source, tmp_path / "envelope")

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
        extra_files={
            "environment/one.bin": (b"one\n", 0o644),
            "environment/nested/two.bin": (b"two\n", 0o644),
            "environment/nested/three.bin": (b"three\n", 0o644),
        },
    )
    forward = curate_dataset(source, tmp_path / "forward")

    reverse_scandir(monkeypatch)
    reversed_run = curate_dataset(source, tmp_path / "reversed")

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
        curate_dataset(source, tmp_path / "forward", limits=limits)
    reverse_scandir(monkeypatch)
    with pytest.raises(CurationRefused) as backward:
        curate_dataset(source, tmp_path / "reversed", limits=limits)

    assert forward.value.code == backward.value.code == "resource_limit"
    assert forward.value.detail == backward.value.detail


def _settle_cache_fixture(source: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Give the staging directory a same-device ctime newer than the fixture."""
    stats = [path.stat() for path in source.rglob("*")]
    reference_ctime_ns = (
        max(max(item.st_mtime_ns, item.st_ctime_ns) for item in stats) + 1
    )
    original_lstat = Path.lstat

    def lstat(path: Path) -> os.stat_result:
        """Mock only the ctime of the staging directory reference."""
        observed = original_lstat(path)
        if path.name == _STAGING:
            return Mock(
                wraps=observed, st_dev=observed.st_dev, st_ctime_ns=reference_ctime_ns
            )
        return observed

    monkeypatch.setattr(Path, "lstat", lstat)


def test_a_second_curation_of_the_same_tree_never_reads_a_task_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The read-once-cache's whole reason to exist: `_stage` -- the only
    place a task file is actually read -- must not be called on a second run."""
    source = tmp_path / "source"
    write_strict_harbor_tree(
        source, tasks=("alpha", "beta"), shared_payload=b"world bytes\n"
    )
    _settle_cache_fixture(source, monkeypatch)

    first = curate_dataset(source, tmp_path / "first")
    assert first.metrics.cache_misses == first.metrics.file_count
    assert first.metrics.cache_hits == 0

    def refuse_to_stage(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("_stage was called on a fully cached second run")

    monkeypatch.setattr(_ObjectStore, "_stage", refuse_to_stage)

    second = curate_dataset(source, tmp_path / "second")

    assert second.manifest_digest == first.manifest_digest
    assert second.metrics.cache_hits == second.metrics.file_count
    assert second.metrics.cache_misses == 0


def test_a_file_modified_in_place_since_the_last_curation_is_re_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The cache is keyed on stat identity: a rewrite bumps mtime/ctime on the
    same inode, which is a cache miss by construction."""
    source = tmp_path / "source"
    write_strict_harbor_tree(source, tasks=("alpha",), shared_payload=b"original\n")
    _settle_cache_fixture(source, monkeypatch)

    curate_dataset(source, tmp_path / "first")

    victim = source / "tasks/alpha/environment/world.bin"
    victim.write_bytes(b"replaced content\n")

    second = curate_dataset(source, tmp_path / "second")

    assert second.metrics.cache_misses >= 1
    task = second.manifest.tasks[0]
    entry = next(
        item
        for item in second.entries[task.bundle_path]
        if item.path == "environment/world.bin"
    )
    assert entry.digest == digest_bytes(b"replaced content\n")
    stored = tmp_path / "second" / task.bundle_path / "environment/world.bin"
    assert stored.read_bytes() == b"replaced content\n"


@pytest.mark.parametrize("has_reference", (False, True), ids=("legacy", "equal"))
def test_a_cache_row_without_a_newer_reference_stages_current_bytes(
    tmp_path: Path, has_reference: bool
) -> None:
    """A cache row with matching metadata must prove its recording was settled."""
    source = tmp_path / "source"
    source.mkdir()
    member = source / "payload"
    member.write_bytes(b"current")
    observed = member.stat()

    pool = tmp_path / _POOL_DIRNAME
    old_digest = digest_bytes(b"earlier")
    pooled = _pool_object_path(pool, old_digest)
    pooled.parent.mkdir(parents=True)
    pooled.write_bytes(b"earlier")
    row: dict[str, int | str] = {
        "dev": observed.st_dev,
        "ino": observed.st_ino,
        "size": observed.st_size,
        "mtime_ns": observed.st_mtime_ns,
        "ctime_ns": observed.st_ctime_ns,
        "digest": old_digest,
    }
    if has_reference:
        row["reference_ctime_ns"] = max(observed.st_mtime_ns, observed.st_ctime_ns)
    cache_path = tmp_path / _DIGEST_CACHE_FILENAME
    cache_path.write_text(json.dumps(row) + "\n")
    root = tmp_path / "envelope"
    store = _ObjectStore(root, pool_root=pool, cache=_DigestCache(cache_path))
    target = root / member.name

    source_fd = os.open(source, os.O_RDONLY | os.O_DIRECTORY)
    try:
        entry = store.absorb(
            source_fd,
            member.name,
            target,
            member.name,
            member.name,
            observed,
            _Counters(),
            _Counters(),
            ImportLimits(),
        )
    finally:
        os.close(source_fd)

    assert entry.digest == digest_bytes(b"current")
    assert target.read_bytes() == b"current"


def test_a_reference_on_another_device_cannot_settle_a_cache_record(
    tmp_path: Path,
) -> None:
    """Use only ctime observations from the file's own device at recording time."""
    cache_path = tmp_path / _DIGEST_CACHE_FILENAME
    cache = _DigestCache(cache_path)
    store = _ObjectStore(tmp_path / "envelope", cache=cache)
    source_device = tmp_path.stat().st_dev + 1
    source = Mock(
        spec=os.stat_result,
        st_dev=source_device,
        st_ino=1,
        st_size=7,
        st_mtime_ns=10,
        st_ctime_ns=10,
    )
    newer = Mock(spec=os.stat_result, st_dev=source_device + 1, st_ctime_ns=11)
    digest = digest_bytes(b"content")

    store.observe_reference(newer)
    cache.record(source, digest, store.observe_reference(source))

    assert cache.lookup(source) is None
    assert not cache_path.exists()


def test_a_settled_cache_record_reuses_the_pool_without_opening_the_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An eligible recording survives cache reopen and avoids a source read."""
    source = tmp_path / "source"
    source.mkdir()
    member = source / "payload"
    member.write_bytes(b"content")
    observed = member.stat()

    digest = digest_bytes(b"content")
    pool = tmp_path / _POOL_DIRNAME
    pooled = _pool_object_path(pool, digest)
    pooled.parent.mkdir(parents=True)
    pooled.write_bytes(b"content")
    cache_path = tmp_path / _DIGEST_CACHE_FILENAME
    cache = _DigestCache(cache_path)
    boundary = max(observed.st_mtime_ns, observed.st_ctime_ns)
    cache.record(observed, digest, boundary)
    assert cache.lookup(observed) is None
    assert not cache_path.exists()
    cache.record(observed, digest, boundary + 1)

    root = tmp_path / "envelope"
    store = _ObjectStore(root, pool_root=pool, cache=_DigestCache(cache_path))
    target = root / member.name
    original_open = os.open
    source_fd = os.open(source, os.O_RDONLY | os.O_DIRECTORY)

    def forbid_source_open(
        path: str | Path, flags: int, mode: int = 0o777, *, dir_fd: int | None = None
    ) -> int:
        """Allow pool operations while forbidding a source file open."""
        assert dir_fd != source_fd
        return original_open(path, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr(os, "open", forbid_source_open)
    try:
        entry = store.absorb(
            source_fd,
            member.name,
            target,
            member.name,
            member.name,
            observed,
            _Counters(),
            _Counters(),
            ImportLimits(),
        )
    finally:
        os.close(source_fd)

    assert store.cache_hits == 1
    assert entry.digest == digest
    assert target.samefile(pooled)


def test_a_cache_entry_whose_pool_object_is_missing_falls_back_to_a_real_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stat-identity hit whose pool object has since been pruned falls back
    to `_stage` rather than refusing or fabricating an unproven digest."""
    source = tmp_path / "source"
    write_strict_harbor_tree(source, tasks=("alpha",), shared_payload=b"w\n")
    _settle_cache_fixture(source, monkeypatch)

    first = curate_dataset(source, tmp_path / "first")

    shutil.rmtree(tmp_path / _POOL_DIRNAME)

    second = curate_dataset(source, tmp_path / "second")

    assert second.metrics.cache_hits == 0
    assert second.metrics.cache_misses == second.metrics.file_count
    assert second.manifest_digest == first.manifest_digest


def test_two_curators_sharing_a_staging_root_do_not_collide_at_sequence_zero(
    tmp_path: Path,
) -> None:
    """The abstentionbench bug (run 2b13578c, 2026-09-07): two stores sharing
    `.curate-staging` used to collide on `incoming-0`; each now mixes in a token."""
    root = tmp_path / "envelope"
    source = tmp_path / "source"
    source.mkdir()
    (source / "file.bin").write_bytes(b"payload\n")
    source_fd = os.open(source, os.O_RDONLY | os.O_DIRECTORY)
    try:
        first = _ObjectStore(root)
        second = _ObjectStore(root)
        limits = ImportLimits()
        path_stat = os.stat("file.bin", dir_fd=source_fd, follow_symlinks=False)

        _, _, staging_first = first._stage(
            source_fd, "file.bin", "file.bin", path_stat, limits
        )
        _, _, staging_second = second._stage(
            source_fd, "file.bin", "file.bin", path_stat, limits
        )

        assert staging_first != staging_second
        assert staging_first.exists()
        assert staging_second.exists()
    finally:
        os.close(source_fd)


def test_a_cache_hit_racing_a_source_mutation_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`_stage`'s before/after guard, reproduced for the read-free fast path:
    a source mutated in the trust window must refuse, not ship stale bytes."""
    source = tmp_path / "source"
    write_strict_harbor_tree(source, tasks=("alpha",), shared_payload=b"w\n")
    _settle_cache_fixture(source, monkeypatch)
    curate_dataset(source, tmp_path / "first")

    victim = source / "tasks/alpha/environment/world.bin"
    original_place_from_pool = _ObjectStore._place_from_pool

    def racing_place_from_pool(
        self: _ObjectStore, digest: str, size: int, pool_path: Path
    ) -> None:
        original_place_from_pool(self, digest, size, pool_path)
        if digest == digest_bytes(b"w\n"):
            victim.write_bytes(b"mutated during the fast path\n")

    monkeypatch.setattr(_ObjectStore, "_place_from_pool", racing_place_from_pool)

    with pytest.raises(CurationRefused) as caught:
        curate_dataset(source, tmp_path / "second")

    assert caught.value.code == "member_replaced"


def test_a_pool_object_whose_bytes_do_not_match_its_digest_falls_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The pool is untrusted storage, and a corrupt pool object is a cache
    failure, not a source problem: it must fall back to a real read, not refuse."""
    source = tmp_path / "source"
    write_strict_harbor_tree(source, tasks=("alpha",), shared_payload=b"correct!\n")
    _settle_cache_fixture(source, monkeypatch)

    first = curate_dataset(source, tmp_path / "first")

    digest = digest_bytes(b"correct!\n")
    hexdigest = digest.removeprefix("sha256:")
    pool_object = tmp_path / _POOL_DIRNAME / hexdigest[:2] / hexdigest[2:4] / hexdigest
    assert pool_object.read_bytes() == b"correct!\n"
    pool_object.write_bytes(b"corrupt!\n")  # same length, different bytes

    second = curate_dataset(source, tmp_path / "second")

    assert second.manifest_digest == first.manifest_digest
    assert second.metrics.cache_misses >= 1
    world = tmp_path / "second/tasks/alpha/environment/world.bin"
    assert world.read_bytes() == b"correct!\n"


def test_a_malformed_cached_digest_is_never_looked_up(tmp_path: Path) -> None:
    """A hand-edited or corrupt cache line must never crash curation: an
    unvalidated digest could reach `Path.stat()` as an embedded-NUL `ValueError`."""
    source = tmp_path / "source"
    write_strict_harbor_tree(source, tasks=("alpha",), shared_payload=b"w\n")
    victim_stat = (source / "tasks/alpha/environment/world.bin").stat()
    bad_row = {
        "dev": victim_stat.st_dev,
        "ino": victim_stat.st_ino,
        "size": victim_stat.st_size,
        "mtime_ns": victim_stat.st_mtime_ns,
        "ctime_ns": victim_stat.st_ctime_ns,
        "reference_ctime_ns": max(victim_stat.st_mtime_ns, victim_stat.st_ctime_ns) + 1,
        "digest": "sha256:not-a-real-digest\x00",
    }
    (tmp_path / _DIGEST_CACHE_FILENAME).write_text(json.dumps(bad_row) + "\n")

    envelope = curate_dataset(source, tmp_path / "envelope")

    assert envelope.metrics.cache_hits == 0
    assert envelope.metrics.cache_misses == envelope.metrics.file_count


def test_a_digest_shaped_string_with_a_trailing_newline_is_rejected(
    tmp_path: Path,
) -> None:
    """`$` matches just before a trailing newline, so `match` alone would
    accept this; the shape check must use `fullmatch` (Devin review, #250)."""
    source = tmp_path / "source"
    write_strict_harbor_tree(source, tasks=("alpha",), shared_payload=b"w\n")
    victim_stat = (source / "tasks/alpha/environment/world.bin").stat()
    hexdigest = digest_bytes(b"w\n").removeprefix("sha256:")
    bad_row = {
        "dev": victim_stat.st_dev,
        "ino": victim_stat.st_ino,
        "size": victim_stat.st_size,
        "mtime_ns": victim_stat.st_mtime_ns,
        "ctime_ns": victim_stat.st_ctime_ns,
        "reference_ctime_ns": max(victim_stat.st_mtime_ns, victim_stat.st_ctime_ns) + 1,
        "digest": f"sha256:{hexdigest}\n",
    }
    (tmp_path / _DIGEST_CACHE_FILENAME).write_text(json.dumps(bad_row) + "\n")

    envelope = curate_dataset(source, tmp_path / "envelope")

    assert envelope.metrics.cache_hits == 0
    assert envelope.metrics.cache_misses == envelope.metrics.file_count


def test_a_corrupt_pool_entry_self_heals_after_the_fallback_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A corrupted pool object is removed on the fallback it causes, so a
    later run gets a real cache hit again instead of failing forever."""
    source = tmp_path / "source"
    write_strict_harbor_tree(source, tasks=("alpha",), shared_payload=b"correct!\n")
    _settle_cache_fixture(source, monkeypatch)
    curate_dataset(source, tmp_path / "first")

    digest = digest_bytes(b"correct!\n")
    hexdigest = digest.removeprefix("sha256:")
    pool_object = tmp_path / _POOL_DIRNAME / hexdigest[:2] / hexdigest[2:4] / hexdigest
    pool_object.write_bytes(b"corrupt!\n")

    second = curate_dataset(source, tmp_path / "second")
    assert second.metrics.cache_misses >= 1
    assert pool_object.read_bytes() == b"correct!\n"  # repaired by the fallback

    third = curate_dataset(source, tmp_path / "third")
    assert third.metrics.cache_hits == third.metrics.file_count
    assert third.metrics.cache_misses == 0


def test_a_pool_entry_replaced_by_a_symlink_is_never_trusted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`lstat`, not `stat`: a symlinked pool entry must fall back to a real
    read rather than being hashed and hardlinked into the envelope."""
    source = tmp_path / "source"
    write_strict_harbor_tree(source, tasks=("alpha",), shared_payload=b"correct!\n")
    _settle_cache_fixture(source, monkeypatch)
    curate_dataset(source, tmp_path / "first")

    digest = digest_bytes(b"correct!\n")
    hexdigest = digest.removeprefix("sha256:")
    pool_object = tmp_path / _POOL_DIRNAME / hexdigest[:2] / hexdigest[2:4] / hexdigest
    decoy = tmp_path / "decoy.bin"
    decoy.write_bytes(b"correct!\n")  # same bytes, same size, wrong inode
    pool_object.unlink()
    pool_object.symlink_to(decoy)

    second = curate_dataset(source, tmp_path / "second")

    assert second.metrics.cache_misses >= 1
    world = tmp_path / "second/tasks/alpha/environment/world.bin"
    assert world.read_bytes() == b"correct!\n"
    assert not world.is_symlink()
    # self-healed: the symlink is gone, replaced by the real, correct object
    assert not pool_object.is_symlink()
    assert pool_object.read_bytes() == b"correct!\n"


def test_a_pool_object_that_vanishes_between_verify_and_link_falls_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Routine pool maintenance racing a curation must not abort it: a pool
    entry pruned after verification is a miss, not an uncaught FileNotFoundError."""
    source = tmp_path / "source"
    write_strict_harbor_tree(source, tasks=("alpha",), shared_payload=b"w\n")
    _settle_cache_fixture(source, monkeypatch)
    curate_dataset(source, tmp_path / "first")

    original_place_from_pool = _ObjectStore._place_from_pool

    def racing_place_from_pool(
        self: _ObjectStore, digest: str, size: int, pool_path: Path
    ) -> None:
        pool_path.unlink()
        original_place_from_pool(self, digest, size, pool_path)

    monkeypatch.setattr(_ObjectStore, "_place_from_pool", racing_place_from_pool)

    second = curate_dataset(source, tmp_path / "second")

    assert second.metrics.cache_misses == second.metrics.file_count
    world = tmp_path / "second/tasks/alpha/environment/world.bin"
    assert world.read_bytes() == b"w\n"


def test_prune_pool_never_follows_a_symlinked_shard_or_entry(
    tmp_path: Path,
) -> None:
    """A tampered or malformed pool must not turn pruning into deleting
    whatever a symlink happens to point at outside `.pool`."""
    pool_root = tmp_path / _POOL_DIRNAME
    outside = tmp_path / "outside"
    outside.mkdir()
    victim = outside / "do-not-delete.bin"
    victim.write_bytes(b"precious\n")

    (pool_root / "aa").mkdir(parents=True)
    (pool_root / "aa" / "bb-real").mkdir()
    (pool_root / "aa" / "bb-real" / "keepme").write_bytes(b"referenced\n")
    (pool_root / "aa" / "bb-link").symlink_to(outside, target_is_directory=True)
    (pool_root / "cc-link").symlink_to(outside, target_is_directory=True)

    removed = prune_pool(pool_root, referenced=set())

    assert removed == 1
    assert victim.exists() and victim.read_bytes() == b"precious\n"
    assert not (pool_root / "aa" / "bb-real" / "keepme").exists()


def test_a_second_curation_verifies_each_shared_digest_at_most_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Duplicate files sharing a digest must not each re-verify the pool
    object: within a run, the first cache hit proves it for every one after."""
    import ge_api.services.harbor_dataset_curate as hdc

    source = tmp_path / "source"
    write_strict_harbor_tree(
        source,
        tasks=("alpha", "beta", "gamma"),
        shared_payload=b"shared across every task\n",
    )
    _settle_cache_fixture(source, monkeypatch)
    curate_dataset(source, tmp_path / "first")

    calls: list[str] = []
    original_verify = hdc._verify_object

    def counting_verify(target: Path, digest: str, size: int) -> None:
        calls.append(digest)
        original_verify(target, digest, size)

    monkeypatch.setattr(hdc, "_verify_object", counting_verify)

    curate_dataset(source, tmp_path / "second")

    shared_digest = digest_bytes(b"shared across every task\n")
    assert calls.count(shared_digest) == 1


def test_a_kind_conflict_from_a_cache_hit_still_refuses_after_falling_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A digest already registered under a different kind is a curator bug,
    not a cache miss: the fallback must still discover and raise it."""
    source = tmp_path / "source"
    write_strict_harbor_tree(source, tasks=("alpha",), shared_payload=b"w\n")
    _settle_cache_fixture(source, monkeypatch)
    curate_dataset(source, tmp_path / "first")  # populates the cache and pool

    digest = digest_bytes(b"w\n")
    root = tmp_path / "second"
    store = _ObjectStore(
        root,
        pool_root=tmp_path / _POOL_DIRNAME,
        cache=_DigestCache(tmp_path / _DIGEST_CACHE_FILENAME),
    )
    # Simulate a digest collision with an object already recorded under a
    # different kind -- the same shape `record()` already refuses on its own.
    store.record(digest, 2, "evidence", "application/json")

    environment = source / "tasks/alpha/environment"
    source_fd = os.open(environment, os.O_RDONLY | os.O_DIRECTORY)
    try:
        path_stat = os.stat("world.bin", dir_fd=source_fd, follow_symlinks=False)
        with pytest.raises(CurationRefused) as caught:
            store.absorb(
                source_fd,
                "world.bin",
                root / "world.bin",
                "world.bin",
                "world.bin",
                path_stat,
                _Counters(),
                _Counters(),
                ImportLimits(),
            )
    finally:
        os.close(source_fd)

    assert caught.value.code == "object_kind_conflict"


def test_a_within_run_blobs_entry_of_the_wrong_size_is_not_trusted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The within-run short-circuit checks recorded size, not just membership."""
    import ge_api.services.harbor_dataset_curate as hdc

    source = tmp_path / "source"
    write_strict_harbor_tree(source, tasks=("alpha",), shared_payload=b"w\n")
    _settle_cache_fixture(source, monkeypatch)
    curate_dataset(source, tmp_path / "first")

    digest = digest_bytes(b"w\n")
    store = _ObjectStore(
        tmp_path / "second",
        pool_root=tmp_path / _POOL_DIRNAME,
        cache=_DigestCache(tmp_path / _DIGEST_CACHE_FILENAME),
    )
    store.blobs[digest] = 999  # a wrong size, as if from a corrupted entry

    verified: list[str] = []
    original_verify = hdc._verify_object

    def counting_verify(target: Path, verified_digest: str, size: int) -> None:
        verified.append(verified_digest)
        original_verify(target, verified_digest, size)

    monkeypatch.setattr(hdc, "_verify_object", counting_verify)

    environment = source / "tasks/alpha/environment"
    source_fd = os.open(environment, os.O_RDONLY | os.O_DIRECTORY)
    try:
        path_stat = os.stat("world.bin", dir_fd=source_fd, follow_symlinks=False)
        store._absorb_from_pool(path_stat)
    finally:
        os.close(source_fd)

    # A size mismatch must not short-circuit past real verification.
    assert digest in verified


def test_a_symlinked_pool_shard_is_never_trusted_or_touched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A symlinked fanout directory must not be descended into: the leaf's
    own lstat can't protect against an ancestor resolving somewhere else."""
    source = tmp_path / "source"
    write_strict_harbor_tree(source, tasks=("alpha",), shared_payload=b"correct!\n")
    _settle_cache_fixture(source, monkeypatch)
    curate_dataset(source, tmp_path / "first")

    digest = digest_bytes(b"correct!\n")
    hexdigest = digest.removeprefix("sha256:")
    prefix_dir = tmp_path / _POOL_DIRNAME / hexdigest[:2]

    outside = tmp_path / "outside"
    decoy_shard = outside / hexdigest[2:4]
    decoy_shard.mkdir(parents=True)
    decoy_object = decoy_shard / hexdigest
    decoy_object.write_bytes(b"correct!\n")  # would pass size + hash if trusted

    shutil.rmtree(prefix_dir)
    prefix_dir.symlink_to(outside, target_is_directory=True)

    second = curate_dataset(source, tmp_path / "second")

    assert second.metrics.cache_misses >= 1  # world.bin's digest fell back
    world = tmp_path / "second/tasks/alpha/environment/world.bin"
    assert world.read_bytes() == b"correct!\n"
    # the symlinked shard and the file behind it must survive untouched
    assert prefix_dir.is_symlink()
    assert decoy_object.read_bytes() == b"correct!\n"


def test_the_digest_cache_refuses_to_write_through_a_symlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A symlinked cache file must not become a write primitive into
    whatever it points at outside the envelope root."""
    source = tmp_path / "source"
    write_strict_harbor_tree(source, tasks=("alpha",), shared_payload=b"w\n")
    _settle_cache_fixture(source, monkeypatch)

    outside_target = tmp_path / "outside-cache-target"
    outside_target.write_bytes(b"do not touch\n")
    cache_path = tmp_path / _DIGEST_CACHE_FILENAME
    cache_path.symlink_to(outside_target)

    envelope = curate_dataset(source, tmp_path / "envelope")

    assert envelope.manifest.tasks  # curation still succeeds
    assert outside_target.read_bytes() == b"do not touch\n"
    assert cache_path.is_symlink()


def test_license_candidates_name_each_file_once_when_tasks_sit_at_the_root() -> None:
    """A bundle whose tasks path is its root has four candidates, not eight."""
    paths = [path for path, _ in _license_candidates(PurePosixPath("."))]

    assert len(paths) == len(set(paths)) == 4


async def test_curated_team_version_includes_declared_plugin(
    tmp_path: Path, bundle_storage
):
    """Curation and publication agree on both receipts."""
    from ge_api.services.bundles import prepare_bundle

    source = tmp_path / "source"
    write_strict_harbor_tree(
        source,
        tasks=("alpha",),
        shared_payload=b"world",
        extra_files={"team/plugins/sample/a": (b"first", 0o644)},
    )
    root = source / "tasks/alpha"
    task = root / "task.toml"
    task.write_text(
        task.read_text() + '[[metadata.team.plugins]]\nsource="team/plugins/sample"\n'
    )
    original = task.read_bytes()
    curate_dataset(source, tmp_path / "first")
    (root / "team/plugins/sample/a").write_bytes(b"second")
    receipt = curate_dataset(source, tmp_path / "second").manifest.tasks[0]
    first = (tmp_path / "first/tasks/alpha/task.toml").read_bytes()
    second = (tmp_path / "second/tasks/alpha/task.toml").read_bytes()
    assert first != second
    assert task.read_bytes() == original
    published = await prepare_bundle(bundle_storage, tmp_path / "second/tasks/alpha")
    assert (published.digest, published.archive_digest) == (
        receipt.bundle_digest,
        receipt.bundle_manifest_digest,
    )


async def test_team_missing_plugin_has_one_identity(tmp_path, bundle_storage):
    """An unrelated team file cannot make an absent plugin a different task."""
    from ge_api.services.bundles import prepare_bundle

    source = tmp_path / "source"
    write_strict_harbor_tree(
        source,
        tasks=("alpha",),
        shared_payload=b"world",
        extra_files={"team/notes": (b"note", 0o644)},
    )
    root = source / "tasks/alpha"
    task = root / "task.toml"
    task.write_text(
        task.read_text() + '[[metadata.team.plugins]]\nsource="team/plugins/sample"\n'
    )
    direct = await prepare_bundle(bundle_storage, root)
    receipt = curate_dataset(source, tmp_path / "out").manifest.tasks[0]
    assert (direct.digest, direct.archive_digest) == (
        receipt.bundle_digest,
        receipt.bundle_manifest_digest,
    )


def test_curated_last_plugin_removal_ignores_the_previous_digest(tmp_path):
    """A stale stamp cannot survive curation just because the team tree is gone."""
    from ge_api.services.bundles import harbor_content_digest

    source = tmp_path / "source"
    write_strict_harbor_tree(source, tasks=("alpha",), shared_payload=b"world")
    root = source / "tasks/alpha"
    task = root / "task.toml"
    task.write_text(
        task.read_text() + '[[metadata.team.plugins]]\nsource="team/plugins/sample"\n'
    )
    expected = harbor_content_digest(root)
    task.write_text(task.read_text() + "\n# se-team-plugins-sha256=" + "a" * 64 + "\n")
    receipt = curate_dataset(source, tmp_path / "out").manifest.tasks[0]
    assert receipt.bundle_digest == expected
