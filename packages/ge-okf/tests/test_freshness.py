"""Unit tests for deterministic graph freshness and drift auditor."""

import os
import subprocess
import textwrap
from pathlib import Path

import pytest

from ge_okf.freshness import FreshnessAuditor, check_freshness
from ge_okf.graph import KnowledgeGraphBuilder


def test_freshness_clean_future_stale_after(sample_populated_kb: Path, tmp_path: Path):
    # Reference date is before stale_after (2026-11-29)
    as_of = "2026-09-01T00:00:00Z"
    report = check_freshness(
        sample_populated_kb,
        as_of=as_of,
        workspace_root=tmp_path,
        strict=False,
    )
    assert report.is_fresh
    assert report.stale_count == 0
    assert report.exit_code == 0


def test_freshness_hard_expiration_frs001(temp_okf_workspace: Path, tmp_path: Path):
    file_p = temp_okf_workspace / "architectures" / "expired.md"
    file_p.write_text(
        textwrap.dedent("""
        ---
        type: architecture
        title: Expired Concept
        description: This concept is past its stale_after date.
        timestamp: 2026-01-01T00:00:00Z
        stale_after: 2026-06-01T00:00:00Z
        ---
        # Expired Concept
    """).strip(),
        encoding="utf-8",
    )

    as_of = "2026-08-29T16:00:00Z"
    report = check_freshness(temp_okf_workspace, as_of=as_of, workspace_root=tmp_path)
    # A passed date asks for a re-read: it is reported and does not fail the check.
    assert report.is_fresh
    assert report.stale_count >= 1
    assert report.exit_code == 0
    assert any(
        it.reason == "HARD_EXPIRED"
        and it.severity == "WARN"
        and it.concept_id.endswith("expired.md")
        for it in report.items
    )
    strict = check_freshness(
        temp_okf_workspace, as_of=as_of, strict=True, workspace_root=tmp_path
    )
    assert not strict.is_fresh
    assert strict.exit_code == 2


def test_freshness_expiring_soon_warning(temp_okf_workspace: Path, tmp_path: Path):
    file_p = temp_okf_workspace / "architectures" / "expiring_soon.md"
    file_p.write_text(
        textwrap.dedent("""
        ---
        type: architecture
        title: Expiring Soon Concept
        description: Expires in 5 days.
        timestamp: 2026-08-01T00:00:00Z
        stale_after: 2026-08-20T00:00:00Z
        ---
        # Expiring Soon Concept
    """).strip(),
        encoding="utf-8",
    )

    as_of = "2026-08-15T00:00:00Z"
    report = check_freshness(
        temp_okf_workspace,
        as_of=as_of,
        workspace_root=tmp_path,
        strict=False,
        warn_days=14,
    )
    assert report.expiring_soon_count >= 1
    assert any(it.reason == "EXPIRING_SOON" for it in report.items)


def test_freshness_transitive_staleness_frs002(
    temp_okf_workspace: Path, tmp_path: Path
):
    upstream = temp_okf_workspace / "schemas" / "upstream_stale.md"
    upstream.write_text(
        textwrap.dedent("""
        ---
        type: schema
        title: Upstream Stale
        description: Upstream expired schema.
        timestamp: 2026-01-01T00:00:00Z
        stale_after: 2026-05-01T00:00:00Z
        ---
        # Upstream Stale
    """).strip(),
        encoding="utf-8",
    )

    downstream = temp_okf_workspace / "architectures" / "downstream_fresh.md"
    downstream.write_text(
        textwrap.dedent("""
        ---
        type: architecture
        title: Downstream Fresh
        description: Downstream fresh architecture.
        timestamp: 2026-08-01T00:00:00Z
        stale_after: 2026-12-01T00:00:00Z
        depends_on:
          - okf/schemas/upstream_stale.md
        ---
        # Downstream Fresh
    """).strip(),
        encoding="utf-8",
    )

    as_of = "2026-08-29T16:00:00Z"
    report = check_freshness(
        temp_okf_workspace, as_of=as_of, workspace_root=tmp_path, strict=False
    )
    assert any(it.reason == "TRANSITIVE_DEPENDENCY_STALE" for it in report.items)


def test_freshness_source_drift_frs003(temp_okf_workspace: Path, tmp_path: Path):
    code_file = tmp_path / "packages" / "ge-core" / "models" / "service.py"
    code_file.parent.mkdir(parents=True, exist_ok=True)
    code_file.write_text("# Initial code", encoding="utf-8")

    concept = temp_okf_workspace / "architectures" / "service_doc.md"
    concept.write_text(
        textwrap.dedent("""
        ---
        type: architecture
        title: Service Doc
        description: Service documentation.
        resource: packages/ge-core/models/service.py
        timestamp: 2026-01-01T00:00:00Z
        stale_after: 2026-12-31T00:00:00Z
        ---
        # Service Doc
    """).strip(),
        encoding="utf-8",
    )

    as_of = "2026-08-29T16:00:00Z"
    report = check_freshness(
        temp_okf_workspace, as_of=as_of, workspace_root=tmp_path, strict=False
    )
    assert report.drift_count >= 1
    assert any(it.reason == "SOURCE_CODE_DRIFT_MTIME" for it in report.items)


def test_freshness_broken_reference_frs005(temp_okf_workspace: Path, tmp_path: Path):
    concept = temp_okf_workspace / "architectures" / "broken_res.md"
    concept.write_text(
        textwrap.dedent("""
        ---
        type: architecture
        title: Broken Resource Doc
        description: Broken resource.
        resource: packages/ge-core/non_existent_file.py
        ---
        # Broken Resource Doc
    """).strip(),
        encoding="utf-8",
    )

    report = check_freshness(
        temp_okf_workspace,
        as_of="2026-08-29T16:00:00Z",
        workspace_root=tmp_path,
    )
    assert not report.is_fresh
    assert any(it.reason == "BROKEN_REFERENCE" for it in report.items)


def test_freshness_allows_missing_declared_external_root(
    temp_okf_workspace: Path, tmp_path: Path
):
    concept = temp_okf_workspace / "architectures" / "external_source.md"
    concept.write_text(
        textwrap.dedent("""
        ---
        type: architecture
        title: External Source
        description: Source is stored in a companion repository.
        timestamp: 2026-08-01T00:00:00Z
        stale_after: 2027-01-01T00:00:00Z
        sources:
          - resource: .notes/research/source.md
        ---
        # External Source
        """).strip(),
        encoding="utf-8",
    )

    report = check_freshness(
        temp_okf_workspace,
        as_of="2026-08-29T16:00:00Z",
        workspace_root=tmp_path,
        external_roots=[".notes"],
    )

    assert not any(
        item.reason == "BROKEN_REFERENCE"
        and item.concept_id.endswith("external_source.md")
        for item in report.items
    )


def test_freshness_matches_external_root_before_symlink_resolution(
    temp_okf_workspace: Path, tmp_path: Path
):
    (tmp_path / ".notes").symlink_to(
        tmp_path.parent / "missing-external-notes",
        target_is_directory=True,
    )
    concept = temp_okf_workspace / "architectures" / "external_relative.md"
    concept.write_text(
        textwrap.dedent("""
        ---
        type: architecture
        title: External Relative
        description: Source is relative to a companion symlink.
        timestamp: 2026-08-01T00:00:00Z
        stale_after: 2027-01-01T00:00:00Z
        sources:
          - resource: ../../.notes/research/source.md
        ---
        # External Relative
        """).strip(),
        encoding="utf-8",
    )

    report = check_freshness(
        temp_okf_workspace,
        as_of="2026-08-29T16:00:00Z",
        workspace_root=tmp_path,
        external_roots=[".notes"],
    )

    assert not any(
        item.reason == "BROKEN_REFERENCE"
        and item.concept_id.endswith("external_relative.md")
        for item in report.items
    )


def test_freshness_matches_inline_external_link_before_symlink_resolution(
    temp_okf_workspace: Path, tmp_path: Path
):
    (tmp_path / ".notes").symlink_to(
        tmp_path.parent / "missing-external-notes",
        target_is_directory=True,
    )
    concept = temp_okf_workspace / "architectures" / "external_link.md"
    concept.write_text(
        textwrap.dedent("""
        ---
        type: architecture
        title: External Link
        description: Body link is relative to a companion symlink.
        timestamp: 2026-08-01T00:00:00Z
        stale_after: 2027-01-01T00:00:00Z
        ---
        # External Link

        See [research](../../.notes/research/source.md).
        """).strip(),
        encoding="utf-8",
    )

    report = check_freshness(
        temp_okf_workspace,
        as_of="2026-08-29T16:00:00Z",
        workspace_root=tmp_path,
        external_roots=[".notes"],
    )

    assert not any(
        item.reason == "BROKEN_REFERENCE"
        and item.concept_id.endswith("external_link.md")
        for item in report.items
    )


@pytest.mark.parametrize(
    "relation", ["depends_on", "implements", "supersedes", "related"]
)
def test_freshness_preserves_external_relationship_target(
    temp_okf_workspace: Path, tmp_path: Path, relation: str
):
    concept = temp_okf_workspace / "architectures" / f"external_{relation}.md"
    concept.write_text(
        textwrap.dedent(f"""
        ---
        type: architecture
        title: External {relation}
        description: Relationship points into a repository companion root.
        timestamp: 2026-08-01T00:00:00Z
        stale_after: 2027-01-01T00:00:00Z
        {relation}:
          - /.notes/research/source.md
        ---
        # External {relation}
        """).strip(),
        encoding="utf-8",
    )

    report = check_freshness(
        temp_okf_workspace,
        as_of="2026-08-29T16:00:00Z",
        workspace_root=tmp_path,
        external_roots=[".notes"],
    )

    assert not any(
        item.reason == "BROKEN_REFERENCE"
        and item.concept_id.endswith(f"external_{relation}.md")
        for item in report.items
    )


def test_freshness_ignores_source_scope_descriptors(
    temp_okf_workspace: Path, tmp_path: Path
):
    (temp_okf_workspace / "shared.txt").write_text("source\n", encoding="utf-8")
    concept = temp_okf_workspace / "architectures" / "scoped-source.md"
    concept.write_text(
        textwrap.dedent("""
        ---
        type: Architecture
        title: Scoped Source
        status: draft
        sources:
          - resource: all queries in BigQuery project X
          - resource: /shared.txt
          - resource: https://example.com/source
        ---
        # Scoped Source
    """).strip(),
        encoding="utf-8",
    )

    report = check_freshness(
        temp_okf_workspace,
        as_of="2026-08-29T16:00:00Z",
        workspace_root=tmp_path,
    )

    assert not any(item.reason == "BROKEN_REFERENCE" for item in report.items)


def test_freshness_can_disable_source_drift(temp_okf_workspace: Path, tmp_path: Path):
    source = tmp_path / "source.py"
    source.write_text("# current\n", encoding="utf-8")
    concept = temp_okf_workspace / "architectures" / "source.md"
    concept.write_text(
        "---\n"
        "type: architecture\n"
        "title: Source\n"
        "description: Documents a source file.\n"
        "resource: source.py\n"
        "timestamp: 2020-01-01T00:00:00Z\n"
        "---\n"
        "# Source\n",
        encoding="utf-8",
    )

    report = check_freshness(
        temp_okf_workspace,
        as_of="2026-08-29T16:00:00Z",
        workspace_root=tmp_path,
        check_git=False,
    )

    assert report.drift_count == 0


def test_freshness_uses_git_timestamp_in_a_checkout(
    temp_okf_workspace: Path, tmp_path: Path
):
    source = tmp_path / "source.py"
    source.write_text("# committed\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "add", "source.py"], cwd=tmp_path, check=True)
    commit_env = {
        **os.environ,
        "GIT_AUTHOR_DATE": "2020-01-01T00:00:00Z",
        "GIT_COMMITTER_DATE": "2020-01-01T00:00:00Z",
    }
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "-qm",
            "source",
        ],
        cwd=tmp_path,
        env=commit_env,
        check=True,
    )
    source.touch()
    concept = temp_okf_workspace / "architectures" / "source-git.md"
    concept.write_text(
        "---\n"
        "type: architecture\n"
        "title: Source Git\n"
        "description: Documents a committed source file.\n"
        "resource: source.py\n"
        "timestamp: 2021-01-01T00:00:00Z\n"
        "---\n"
        "# Source Git\n",
        encoding="utf-8",
    )

    report = check_freshness(
        temp_okf_workspace,
        as_of="2026-08-29T16:00:00Z",
        workspace_root=tmp_path,
        check_git=True,
    )

    assert report.drift_count == 0


def test_freshness_strict_mode_exit_code(temp_okf_workspace: Path, tmp_path: Path):
    concept = temp_okf_workspace / "architectures" / "unverified.md"
    concept.write_text(
        textwrap.dedent("""
        ---
        type: architecture
        title: Unverified Stable
        description: Stable concept without verified records.
        status: stable
        timestamp: 2026-08-29T00:00:00Z
        stale_after: 2026-12-29T00:00:00Z
        ---
        # Unverified Stable
    """).strip(),
        encoding="utf-8",
    )

    builder = KnowledgeGraphBuilder(
        workspace_root=tmp_path, okf_root=temp_okf_workspace
    )
    kg = builder.build_from_directory(temp_okf_workspace)

    auditor = FreshnessAuditor(workspace_root=tmp_path)
    rep_non_strict = auditor.audit(kg, as_of="2026-08-29T16:00:00Z", strict=False)
    assert rep_non_strict.exit_code == 0

    rep_strict = auditor.audit(kg, as_of="2026-08-29T16:00:00Z", strict=True)
    assert rep_strict.exit_code == 2


def test_freshness_includes_lowercase_ge_index_document(tmp_path: Path):
    okf_root = tmp_path / "okf"
    okf_root.mkdir()
    (okf_root / "index.md").write_text(
        "---\ntype: index\ntitle: GE Index\n---\n\n# GE Index\n",
        encoding="utf-8",
    )

    report = check_freshness(
        okf_root,
        as_of="2026-08-30T00:00:00Z",
        workspace_root=tmp_path,
        check_git=False,
    )

    assert report.total_concepts_evaluated == 1


def test_freshness_includes_canonical_reserved_index(tmp_path: Path):
    okf_root = tmp_path / "okf"
    okf_root.mkdir()
    (okf_root / "index.md").write_text(
        '---\nokf_version: "0.2"\n---\n\n# Catalog\n\n* [Concept](concept.md)\n',
        encoding="utf-8",
    )
    (okf_root / "concept.md").write_text(
        "---\ntype: Concept\n---\n\n# Concept\n",
        encoding="utf-8",
    )

    report = check_freshness(
        okf_root,
        as_of="2026-08-30T00:00:00Z",
        workspace_root=tmp_path,
        check_git=False,
    )

    assert report.total_concepts_evaluated == 2


def test_a_stable_note_with_only_a_dependency_only_record_is_flagged_frs004(
    temp_okf_workspace: Path, tmp_path: Path
):
    """A stable note with no passing record draws FRS-004, as one with none does."""
    note = temp_okf_workspace / "architectures" / "never-read.md"
    note.write_text(
        textwrap.dedent("""
        ---
        type: architecture
        title: Never Read
        description: Stable, and its only record says nothing was re-read.
        status: stable
        timestamp: 2026-08-01T00:00:00Z
        verified:
          - by: claude/a
            at: 2026-08-02T00:00:00Z
            method: "Dependency-only: searched, not read."
            status: unknown
        ---
        # Never Read
    """).strip(),
        encoding="utf-8",
    )

    report = check_freshness(
        temp_okf_workspace, as_of="2026-08-29T16:00:00Z", workspace_root=tmp_path
    )

    assert any(
        it.rule_id == "FRS-004" and it.concept_id.endswith("never-read.md")
        for it in report.items
    )


@pytest.mark.parametrize("status", ["deprecated", "superseded", "archived"])
def test_a_retired_note_reports_no_drift_or_broken_reference(
    temp_okf_workspace: Path, tmp_path: Path, status: str
):
    """A tombstone names code that has moved on or gone; neither is drift."""
    code_file = tmp_path / "packages" / "ge-core" / "models" / "service.py"
    code_file.parent.mkdir(parents=True, exist_ok=True)
    code_file.write_text("# Initial code", encoding="utf-8")
    for name, mapping in (
        ("drifted", "resource: packages/ge-core/models/service.py"),
        ("gone", "resource: packages/ge-core/non_existent_file.py"),
        ("gone_source", "sources:\n  - resource: packages/ge-core/also_gone.py"),
    ):
        (temp_okf_workspace / "architectures" / f"{name}.md").write_text(
            "---\ntype: architecture\n"
            f"title: {name}\ndescription: Tombstone.\nstatus: {status}\n"
            f"{mapping}\ntimestamp: 2026-01-01T00:00:00Z\n"
            f"stale_after: 2026-12-31T00:00:00Z\n---\n# {name}\n",
            encoding="utf-8",
        )

    report = check_freshness(
        temp_okf_workspace,
        as_of="2026-08-29T16:00:00Z",
        workspace_root=tmp_path,
        strict=False,
    )

    assert not any(
        it.reason in ("SOURCE_CODE_DRIFT_MTIME", "BROKEN_REFERENCE")
        for it in report.items
    )


@pytest.mark.parametrize("status", ["deprecated", "superseded", "archived"])
def test_depending_on_any_retired_note_warns(
    temp_okf_workspace: Path, tmp_path: Path, status: str
):
    """FRS-006 names a dependency on every retired status, superseded included."""
    (temp_okf_workspace / "schemas" / "old.md").write_text(
        f"---\ntype: schema\ntitle: Old\ndescription: Old.\nstatus: {status}\n"
        "---\n# Old\n",
        encoding="utf-8",
    )
    (temp_okf_workspace / "architectures" / "user.md").write_text(
        "---\ntype: architecture\ntitle: User\ndescription: User.\n"
        "depends_on:\n  - okf/schemas/old.md\n---\n# User\n",
        encoding="utf-8",
    )

    report = check_freshness(
        temp_okf_workspace,
        as_of="2026-08-29T16:00:00Z",
        workspace_root=tmp_path,
        strict=False,
    )

    assert any(it.reason == "ARCHIVED_DEPENDENCY" for it in report.items)


def test_a_live_notes_missing_sources_reference_is_broken(
    temp_okf_workspace: Path, tmp_path: Path
):
    """Only a retired note skips its source edges; a live note's missing source is
    still a broken reference."""
    (temp_okf_workspace / "architectures" / "live_source.md").write_text(
        "---\ntype: architecture\ntitle: Live Source\ndescription: Live.\n"
        "sources:\n  - resource: packages/ge-core/gone.py\n---\n# Live Source\n",
        encoding="utf-8",
    )

    report = check_freshness(
        temp_okf_workspace,
        as_of="2026-08-29T16:00:00Z",
        workspace_root=tmp_path,
    )

    assert any(
        item.reason == "BROKEN_REFERENCE" and item.concept_id.endswith("live_source.md")
        for item in report.items
    )
