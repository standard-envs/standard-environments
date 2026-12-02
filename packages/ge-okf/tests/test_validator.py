"""Unit tests for OKF Schema and Link Integrity Validator."""

import os
import subprocess
import textwrap
from io import StringIO
from pathlib import Path

from rich.console import Console

from ge_okf import validator as validator_module
from ge_okf.models import ValidationErrorItem, ValidationReport
from ge_okf.validator import (
    OKFValidator,
    RichValidationFormatter,
    ValidationProfile,
    validate_directory,
    validate_file,
)


def test_validator_clean_pass(sample_populated_kb: Path, tmp_path: Path):
    report = validate_directory(sample_populated_kb, repo_root=tmp_path, strict=False)
    assert report.valid
    assert report.error_count == 0


def test_v02_profile_accepts_type_only_unknown_type_and_extensions(tmp_path: Path):
    okf_dir = tmp_path / "okf"
    okf_dir.mkdir()
    concept = okf_dir / "minimal.md"
    concept.write_text(
        "---\ntype: Bespoke Knowledge\ncustom:\n  retained: true\n---\n\nBody.\n",
        encoding="utf-8",
    )
    report = validate_directory(
        okf_dir,
        repo_root=tmp_path,
        profile=ValidationProfile.OKF_V02,
    )
    assert report.valid


def test_v02_profile_preserves_permissive_covers_extension(tmp_path: Path):
    okf_dir = tmp_path / "okf"
    okf_dir.mkdir()
    concept = okf_dir / "minimal.md"
    concept.write_text(
        "---\ntype: Bespoke Knowledge\ncovers:\n  query: anything\n---\n\nBody.\n",
        encoding="utf-8",
    )

    portable = validate_directory(
        okf_dir,
        repo_root=tmp_path,
        profile=ValidationProfile.OKF_V02,
    )
    ge_graph = validate_directory(
        okf_dir,
        repo_root=tmp_path,
        profile=ValidationProfile.GE_GRAPH,
    )

    assert portable.valid
    assert any(item.rule_id == "VAL-S08" for item in ge_graph.errors)


def test_v02_profile_reports_broken_links_without_failing(tmp_path: Path):
    okf_dir = tmp_path / "okf"
    okf_dir.mkdir()
    concept = okf_dir / "minimal.md"
    concept.write_text(
        "---\ntype: Metric\n---\n\nSee [future concept](missing.md).\n",
        encoding="utf-8",
    )
    report = validate_directory(
        okf_dir,
        repo_root=tmp_path,
        profile=ValidationProfile.OKF_V02,
    )
    assert report.valid
    assert any(item.rule_id == "LNK-002" for item in report.warnings)


def test_v02_profile_warns_for_legacy_source_and_date_only_staleness(tmp_path: Path):
    okf_dir = tmp_path / "okf"
    okf_dir.mkdir()
    concept = okf_dir / "legacy.md"
    concept.write_text(
        "---\ntype: Metric\nsources: [docs/policy.md]\nstale_after: 2027-08-30\n---\n",
        encoding="utf-8",
    )
    report = validate_directory(
        okf_dir,
        repo_root=tmp_path,
        profile=ValidationProfile.OKF_V02,
    )
    assert report.valid
    assert {item.rule_id for item in report.warnings} >= {"VAL-S06", "VAL-S08"}


def test_v02_profile_warns_for_malformed_optional_fields(tmp_path: Path):
    concept = tmp_path / "concept.md"
    concept.write_text(
        textwrap.dedent("""
        ---
        type: Metric
        title: []
        status: 42
        sources: malformed
        verified:
          by: human:djb
          at: not-a-timestamp
        related: {not: a-list}
        ---

        Body.
        """).strip(),
        encoding="utf-8",
    )

    report = validate_file(
        concept,
        repo_root=tmp_path,
        profile=ValidationProfile.OKF_V02,
    )

    assert report.valid
    assert not report.errors
    assert {item.rule_id for item in report.warnings} >= {
        "VAL-S03",
        "VAL-S07",
        "VAL-S08",
    }


def test_v02_profile_normalizes_bare_verified_mapping(tmp_path: Path):
    concept = tmp_path / "concept.md"
    concept.write_text(
        "---\ntype: Metric\nverified:\n  by: human:djb\n"
        '  at: "2026-08-30T12:00:00Z"\n---\n',
        encoding="utf-8",
    )
    validator = OKFValidator(
        repo_root=tmp_path,
        profile=ValidationProfile.OKF_V02,
    )

    doc, items = validator.validate_file_schema(concept)

    assert not items
    assert doc is not None
    assert doc.frontmatter.verified is not None
    assert len(doc.frontmatter.verified) == 1
    assert doc.frontmatter.verified[0].by == "human:djb"


def test_reserved_index_and_log_validation(tmp_path: Path):
    okf_dir = tmp_path / "okf"
    nested = okf_dir / "nested"
    nested.mkdir(parents=True)
    (okf_dir / "index.md").write_text(
        '---\nokf_version: "0.2"\n---\n\n# Catalog\n',
        encoding="utf-8",
    )
    (nested / "index.md").write_text(
        '---\nokf_version: "0.2"\n---\n\n# Nested\n',
        encoding="utf-8",
    )
    (okf_dir / "log.md").write_text(
        "# Log\n\n## August 30, 2026\n* Changed.\n",
        encoding="utf-8",
    )
    report = validate_directory(
        okf_dir,
        repo_root=tmp_path,
        profile=ValidationProfile.OKF_V02,
    )
    assert not report.valid
    assert {item.rule_id for item in report.errors} >= {"VAL-I01", "VAL-L01"}


def test_v02_profile_requires_dated_log_sections_with_list_entries(tmp_path: Path):
    log = tmp_path / "log.md"
    log.write_text("# Log\n\n* Undated change.\n", encoding="utf-8")
    report = validate_file(
        log,
        repo_root=tmp_path,
        profile=ValidationProfile.OKF_V02,
    )
    assert any(item.rule_id == "VAL-L01" for item in report.errors)

    log.write_text("# Log\n\n## 2026-08-30\n\nNo list entry.\n", encoding="utf-8")
    report = validate_file(
        log,
        repo_root=tmp_path,
        profile=ValidationProfile.OKF_V02,
    )
    assert any(item.rule_id == "VAL-L01" for item in report.errors)

    log.write_text("# Log\n\n## 2026-08-30\n\n* Added a concept.\n", encoding="utf-8")
    report = validate_file(
        log,
        repo_root=tmp_path,
        profile=ValidationProfile.OKF_V02,
    )
    assert not any(item.rule_id == "VAL-L01" for item in report.errors)


def test_v02_log_section_stops_at_equal_or_higher_heading(tmp_path: Path):
    log = tmp_path / "log.md"
    log.write_text(
        "# Log\n\n## 2026-08-30\n\nNo list entry.\n\n"
        "# Unrelated appendix\n\n* This must not satisfy the date section.\n",
        encoding="utf-8",
    )

    report = validate_file(
        log,
        repo_root=tmp_path,
        profile=ValidationProfile.OKF_V02,
    )

    assert any(item.rule_id == "VAL-L01" for item in report.errors)


def test_v02_profile_detects_bom_prefixed_reserved_frontmatter(tmp_path: Path):
    okf_dir = tmp_path / "okf"
    nested = okf_dir / "nested"
    nested.mkdir(parents=True)
    (nested / "index.md").write_text(
        '\ufeff---\nokf_version: "0.2"\n---\n\n# Nested\n\n* [Metric](metric.md)\n',
        encoding="utf-8",
    )
    (nested / "log.md").write_text(
        "\ufeff---\ncustom: forbidden\n---\n\n# Log\n\n## 2026-08-30\n\n* Changed.\n",
        encoding="utf-8",
    )

    report = validate_directory(
        okf_dir,
        repo_root=tmp_path,
        profile=ValidationProfile.OKF_V02,
    )

    assert {item.rule_id for item in report.errors} >= {"VAL-I01", "VAL-L01"}


def test_v02_leading_slash_sources_are_bundle_absolute(tmp_path: Path):
    okf_dir = tmp_path / "okf"
    nested = okf_dir / "nested"
    nested.mkdir(parents=True)
    (okf_dir / "shared.txt").write_text("source", encoding="utf-8")
    concept = nested / "concept.md"
    concept.write_text(
        "---\ntype: concept\ntitle: Bundle source\n"
        "description: Tests bundle-absolute source resolution.\n"
        "sources:\n  - resource: /shared.txt\n---\n",
        encoding="utf-8",
    )

    canonical = validate_directory(
        okf_dir,
        repo_root=tmp_path,
        profile=ValidationProfile.OKF_V02,
    )
    assert not any(item.rule_id == "LNK-001" for item in canonical.warnings)

    graph = validate_file(
        concept,
        repo_root=tmp_path,
        profile=ValidationProfile.GE_GRAPH,
    )
    assert any(item.rule_id == "LNK-001" for item in graph.errors)


def test_v02_external_bundle_uses_bundle_relative_link_bookkeeping(tmp_path: Path):
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    bundle = tmp_path / "external" / "bundle"
    nested = bundle / "nested"
    nested.mkdir(parents=True)
    (bundle / "target.md").write_text(
        "---\ntype: Concept\n---\n\n# Target\n",
        encoding="utf-8",
    )
    (nested / "source.md").write_text(
        "---\ntype: Concept\nrelated: [/target.md]\n---\n\n"
        "See [target](/target.md#target).\n",
        encoding="utf-8",
    )

    report = validate_directory(
        bundle,
        repo_root=repo_root,
        profile=ValidationProfile.OKF_V02,
    )

    assert report.valid
    assert not any(item.rule_id.startswith("LNK-") for item in report.warnings)


def test_v02_attested_computation_asset_references_are_advisory(tmp_path: Path):
    bundle = tmp_path / "okf"
    bundle_references = bundle / "references"
    nested_references = bundle / "nested" / "references"
    bundle_references.mkdir(parents=True)
    nested_references.mkdir(parents=True)
    (bundle_references / "execute.txt").write_text("asset\n", encoding="utf-8")
    for name in ("query.sql", "attest.py"):
        (nested_references / name).write_text("asset\n", encoding="utf-8")
    concept = bundle / "nested" / "metric.md"
    concept.write_text(
        "---\ntype: Attested Computation\nruntime: sql\n"
        "computation: references/query.sql\n"
        "executor:\n  resource: /references/execute.txt\n"
        "attester:\n  resource: references/attest.py\n---\n",
        encoding="utf-8",
    )

    report = validate_directory(
        bundle,
        repo_root=tmp_path,
        profile=ValidationProfile.OKF_V02,
    )
    assert not any(item.rule_id == "LNK-001" for item in report.warnings)

    concept.write_text(
        "---\ntype: Attested Computation\nruntime: sql\n"
        "computation: references/missing.sql\n"
        "executor:\n  resource: /references/missing.txt\n"
        "attester:\n  resource: references/missing.py\n---\n",
        encoding="utf-8",
    )
    report = validate_directory(
        bundle,
        repo_root=tmp_path,
        profile=ValidationProfile.OKF_V02,
    )
    missing_assets = [
        item
        for item in report.warnings
        if item.rule_id == "LNK-001" and "Attested Computation" in item.message
    ]
    assert len(missing_assets) == 3


def test_v02_attested_computation_uses_section_boundaries_and_fence_ast(
    tmp_path: Path,
):
    concept = tmp_path / "metric.md"
    prefix = "---\ntype: Attested Computation\nruntime: sql\n---\n\n"

    concept.write_text(
        prefix + "# Computation\n\n~~~sql\nSELECT 1\n~~~\n",
        encoding="utf-8",
    )
    report = validate_file(
        concept,
        repo_root=tmp_path,
        profile=ValidationProfile.OKF_V02,
    )
    assert not any(item.rule_id == "VAL-A02" for item in report.warnings)

    concept.write_text(
        prefix + "# Computation\n\nNo query.\n\n# Example\n\n```sql\nSELECT 1\n```\n",
        encoding="utf-8",
    )
    report = validate_file(
        concept,
        repo_root=tmp_path,
        profile=ValidationProfile.OKF_V02,
    )
    assert any(item.rule_id == "VAL-A02" for item in report.warnings)

    concept.write_text(
        prefix + "# Computation\n\n```sql\nSELECT 1\n```\n\n~~~sql\nSELECT 2\n~~~\n",
        encoding="utf-8",
    )
    report = validate_file(
        concept,
        repo_root=tmp_path,
        profile=ValidationProfile.OKF_V02,
    )
    assert any(item.rule_id == "VAL-A02" for item in report.warnings)


def test_v02_reserved_file_links_are_advisory(tmp_path: Path):
    bundle = tmp_path / "okf"
    bundle.mkdir()
    (bundle / "target.md").write_text(
        "---\ntype: Concept\n---\n\n# Target\n",
        encoding="utf-8",
    )
    index = bundle / "index.md"
    log = bundle / "log.md"
    index.write_text("# Catalog\n\n* [Target](/target.md#target)\n", encoding="utf-8")
    log.write_text(
        "# Log\n\n## 2026-08-30\n\n* Updated [target](/target.md#target).\n",
        encoding="utf-8",
    )

    report = validate_directory(
        bundle,
        repo_root=tmp_path,
        profile=ValidationProfile.OKF_V02,
    )
    assert not any(item.rule_id in {"LNK-002", "LNK-003"} for item in report.warnings)

    index.write_text(
        "# Catalog\n\n* [Target](/target.md#missing-anchor)\n",
        encoding="utf-8",
    )
    log.write_text(
        "# Log\n\n## 2026-08-30\n\n* Updated [missing](/missing.md).\n",
        encoding="utf-8",
    )
    report = validate_directory(
        bundle,
        repo_root=tmp_path,
        profile=ValidationProfile.OKF_V02,
    )
    assert {item.rule_id for item in report.warnings} >= {"LNK-002", "LNK-003"}


def test_v02_profile_requires_structured_index_body(tmp_path: Path):
    okf_dir = tmp_path / "okf"
    okf_dir.mkdir()
    (okf_dir / "concept.md").write_text("---\ntype: Metric\n---\n", encoding="utf-8")

    index = okf_dir / "index.md"
    index.write_text("", encoding="utf-8")
    report = validate_directory(
        okf_dir,
        repo_root=tmp_path,
        profile=ValidationProfile.OKF_V02,
    )
    assert any(item.rule_id == "VAL-I01" for item in report.errors)

    index.write_text("# Catalog\n\nNo concept list.\n", encoding="utf-8")
    report = validate_directory(
        okf_dir,
        repo_root=tmp_path,
        profile=ValidationProfile.OKF_V02,
    )
    assert any(item.rule_id == "VAL-I01" for item in report.errors)

    index.write_text("* [Metric](concept.md)\n", encoding="utf-8")
    report = validate_directory(
        okf_dir,
        repo_root=tmp_path,
        profile=ValidationProfile.OKF_V02,
    )
    assert any(item.rule_id == "VAL-I01" for item in report.errors)

    index.write_text(
        "# Catalog\n\n* [External](https://example.com/concept.md)\n"
        "* [Not a concept](asset.json)\n",
        encoding="utf-8",
    )
    report = validate_directory(
        okf_dir,
        repo_root=tmp_path,
        profile=ValidationProfile.OKF_V02,
    )
    assert any(item.rule_id == "VAL-I01" for item in report.errors)

    index.write_text("# Catalog\n\n* [Metric](concept.md)\n", encoding="utf-8")
    report = validate_directory(
        okf_dir,
        repo_root=tmp_path,
        profile=ValidationProfile.OKF_V02,
    )
    assert not any(item.rule_id == "VAL-I01" for item in report.errors)


def test_validate_reserved_file_outside_repo_root_returns_report(tmp_path: Path):
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    outside = tmp_path / "outside" / "index.md"
    outside.parent.mkdir()
    outside.write_text("# Catalog\n\n* [Metric](metric.md)\n", encoding="utf-8")

    report = validate_file(
        outside,
        repo_root=repo_root,
        profile=ValidationProfile.OKF_V02,
    )

    assert report.file_count == 1
    assert report.errors == []


def test_v02_profile_scans_non_reserved_generated_markdown(tmp_path: Path):
    okf_dir = tmp_path / "okf"
    okf_dir.mkdir()
    (okf_dir / "GRAPH_REPORT.md").write_text("# Generated graph\n", encoding="utf-8")
    report = validate_directory(
        okf_dir,
        repo_root=tmp_path,
        profile=ValidationProfile.OKF_V02,
    )
    assert not report.valid
    assert any(item.rule_id == "VAL-S01" for item in report.errors)


def test_v02_attested_computation_contract(tmp_path: Path):
    okf_dir = tmp_path / "okf"
    okf_dir.mkdir()
    valid = okf_dir / "revenue.md"
    valid.write_text(
        textwrap.dedent("""
        ---
        type: Attested Computation
        runtime: bigquery
        parameters:
          - {name: year, type: integer, required: true}
        executor:
          resource: references/run.md
          receipt: [job_id, executed_sql, result]
        attester:
          resource: references/attest.py
        ---
        # Computation

        ```sql
        SELECT @year
        ```
        """).strip(),
        encoding="utf-8",
    )
    report = validate_file(
        valid,
        repo_root=tmp_path,
        profile=ValidationProfile.OKF_V02,
    )
    assert report.valid

    invalid = okf_dir / "missing-runtime.md"
    invalid.write_text(
        "---\ntype: Attested Computation\ncomputation: query.sql\n---\n",
        encoding="utf-8",
    )
    report = validate_file(
        invalid,
        repo_root=tmp_path,
        profile=ValidationProfile.OKF_V02,
    )
    assert report.valid
    assert any(item.rule_id == "VAL-A01" for item in report.warnings)


def test_validator_schema_rule_s01_yaml_syntax(
    temp_okf_workspace: Path, tmp_path: Path
):
    bad_file = temp_okf_workspace / "architectures" / "bad_yaml.md"
    bad_file.write_text(
        "---\ntype: architecture\ntitle: [unclosed list\n---\n# Title",
        encoding="utf-8",
    )

    validator = OKFValidator(repo_root=tmp_path)
    report = validator.validate_knowledge_base(bad_file)
    assert not report.valid
    assert any(err.rule_id == "VAL-S01" for err in report.errors)


def test_validator_schema_rule_s02_s03_s04_required_fields(
    temp_okf_workspace: Path, tmp_path: Path
):
    # Missing description and empty title
    file_p = temp_okf_workspace / "architectures" / "missing.md"
    file_p.write_text(
        "---\ntype: architecture\ntitle: '  '\n---\n# Body", encoding="utf-8"
    )

    validator = OKFValidator(repo_root=tmp_path)
    report = validator.validate_knowledge_base(file_p)
    assert not report.valid
    rule_ids = {e.rule_id for e in report.errors}
    assert "VAL-S03" in rule_ids
    assert "VAL-S04" in rule_ids


def test_validator_schema_rule_s05_s06_timestamps(
    temp_okf_workspace: Path, tmp_path: Path
):
    file_p = temp_okf_workspace / "architectures" / "dates.md"
    file_p.write_text(
        textwrap.dedent("""
        ---
        type: architecture
        title: Dates Test
        description: Testing date parsing.
        timestamp: invalid-date-format
        stale_after: not-a-date
        ---
        # Dates Test
    """).strip(),
        encoding="utf-8",
    )

    validator = OKFValidator(repo_root=tmp_path)
    report = validator.validate_knowledge_base(file_p)
    assert not report.valid
    rule_ids = {e.rule_id for e in report.errors}
    assert "VAL-S05" in rule_ids
    assert "VAL-S06" in rule_ids


def test_validator_schema_rule_s07_status_enum(
    temp_okf_workspace: Path, tmp_path: Path
):
    file_p = temp_okf_workspace / "architectures" / "status.md"
    file_p.write_text(
        textwrap.dedent("""
        ---
        type: architecture
        title: Status Test
        description: Testing status enum.
        status: bogus_status
        ---
        # Status Test
    """).strip(),
        encoding="utf-8",
    )

    validator = OKFValidator(repo_root=tmp_path)
    report = validator.validate_knowledge_base(file_p)
    assert not report.valid
    assert any(e.rule_id == "VAL-S07" for e in report.errors)


def test_validator_schema_rule_s08_sequence_types(
    temp_okf_workspace: Path, tmp_path: Path
):
    file_p = temp_okf_workspace / "architectures" / "seq.md"
    file_p.write_text(
        textwrap.dedent("""
        ---
        type: architecture
        title: Sequence Test
        description: Testing sequence types.
        tags: not-a-list
        ---
        # Sequence Test
    """).strip(),
        encoding="utf-8",
    )

    validator = OKFValidator(repo_root=tmp_path)
    report = validator.validate_knowledge_base(file_p)
    assert not report.valid
    assert any(e.rule_id == "VAL-S08" for e in report.errors)


def test_validator_schema_rule_s09_heading_mismatch(
    temp_okf_workspace: Path, tmp_path: Path
):
    file_p = temp_okf_workspace / "architectures" / "h1.md"
    file_p.write_text(
        textwrap.dedent("""
        ---
        type: architecture
        title: Stated Title
        description: Testing H1 mismatch.
        ---
        # Divergent Heading
    """).strip(),
        encoding="utf-8",
    )

    validator = OKFValidator(repo_root=tmp_path, strict=False)
    report = validator.validate_knowledge_base(file_p)
    assert any(w.rule_id == "VAL-S09" for w in report.warnings)


def test_validator_link_rule_lnk001_and_lnk002_missing_targets(
    temp_okf_workspace: Path, tmp_path: Path
):
    file_p = temp_okf_workspace / "architectures" / "broken_links.md"
    file_p.write_text(
        textwrap.dedent("""
        ---
        type: architecture
        title: Broken Links
        description: Testing broken links.
        depends_on:
          - okf/schemas/non-existent.md
        ---
        # Broken Links

        See [Dead Target](../schemas/does-not-exist.md).
    """).strip(),
        encoding="utf-8",
    )

    report = validate_file(file_p, repo_root=tmp_path)
    assert not report.valid
    rule_ids = {e.rule_id for e in report.errors}
    assert "LNK-001" in rule_ids
    assert "LNK-002" in rule_ids


def test_validator_allows_missing_references_below_declared_external_root(
    tmp_path: Path,
):
    okf_dir = tmp_path / "okf"
    okf_dir.mkdir()
    (okf_dir / "concept.md").write_text(
        textwrap.dedent("""
        ---
        type: architecture
        title: External companion references
        description: References knowledge stored outside this checkout.
        sources:
          - resource: .notes/research/source.md
        supersedes:
          - .notes/tickets/old.md
        ---
        # External companion references

        See [supporting notes](../.notes/research/source.md).
        """).strip(),
        encoding="utf-8",
    )

    report = validate_directory(
        okf_dir,
        repo_root=tmp_path,
        strict=False,
        external_roots=[".notes"],
    )

    assert report.valid
    assert not any(item.rule_id in {"LNK-001", "LNK-002"} for item in report.errors)


def test_v02_bundle_absolute_reference_is_not_repository_external_root(
    tmp_path: Path,
):
    okf_dir = tmp_path / "okf"
    okf_dir.mkdir()
    (okf_dir / "concept.md").write_text(
        "---\ntype: Concept\nsources:\n  - resource: /.notes/missing.md\n---\n",
        encoding="utf-8",
    )

    report = validate_directory(
        okf_dir,
        repo_root=tmp_path,
        external_roots=[".notes"],
        profile=ValidationProfile.OKF_V02,
    )

    assert any(item.rule_id == "LNK-001" for item in report.warnings)


def test_v02_relative_reference_uses_source_directory_for_external_boundary(
    tmp_path: Path,
):
    okf_dir = tmp_path / "okf"
    okf_dir.mkdir()
    (okf_dir / "concept.md").write_text(
        "---\ntype: Concept\nsources:\n  - resource: .notes/missing.md\n---\n",
        encoding="utf-8",
    )

    report = validate_directory(
        okf_dir,
        repo_root=tmp_path,
        external_roots=[".notes"],
        profile=ValidationProfile.OKF_V02,
    )

    assert any(item.rule_id == "LNK-001" for item in report.warnings)


def test_validator_public_positional_profile_order_is_preserved(tmp_path: Path):
    concept = tmp_path / "concept.md"
    concept.write_text("---\ntype: Custom\n---\n", encoding="utf-8")
    okf_dir = tmp_path / "okf"
    okf_dir.mkdir()
    (okf_dir / "concept.md").write_text("---\ntype: Custom\n---\n", encoding="utf-8")

    validator = OKFValidator(
        tmp_path,
        False,
        True,
        True,
        ValidationProfile.OKF_V02,
    )
    report = validate_file(
        concept,
        tmp_path,
        False,
        True,
        True,
        ValidationProfile.OKF_V02,
    )
    directory_report = validate_directory(
        okf_dir,
        tmp_path,
        False,
        True,
        True,
        None,
        ValidationProfile.OKF_V02,
    )

    assert validator.profile == ValidationProfile.OKF_V02
    assert report.valid
    assert directory_report.valid


def test_validator_still_rejects_missing_references_outside_external_root(
    tmp_path: Path,
):
    okf_dir = tmp_path / "okf"
    okf_dir.mkdir()
    (okf_dir / "concept.md").write_text(
        textwrap.dedent("""
        ---
        type: architecture
        title: Broken repository reference
        description: Repository-owned references remain mandatory.
        sources:
          - resource: docs/missing.md
        ---
        # Broken repository reference
        """).strip(),
        encoding="utf-8",
    )

    report = validate_directory(
        okf_dir,
        repo_root=tmp_path,
        external_roots=[".notes"],
    )

    assert not report.valid
    assert any(item.rule_id == "LNK-001" for item in report.errors)


def test_validator_rejects_repository_root_as_external_root(tmp_path: Path):
    try:
        OKFValidator(repo_root=tmp_path, external_roots=["."])
    except ValueError as exc:
        assert "non-empty repository-relative paths" in str(exc)
    else:
        raise AssertionError("repository root must not disable all link validation")


def test_validator_link_rule_lnk003_anchor_target(
    temp_okf_workspace: Path, tmp_path: Path
):
    target = temp_okf_workspace / "schemas" / "target.md"
    target.write_text(
        textwrap.dedent("""
        ---
        type: schema
        title: Target Schema
        description: Target schema.
        ---
        # Target Schema
        ## Real Section
    """).strip(),
        encoding="utf-8",
    )

    source = temp_okf_workspace / "architectures" / "source.md"
    source.write_text(
        textwrap.dedent("""
        ---
        type: architecture
        title: Source Architecture
        description: Source architecture.
        ---
        # Source Architecture

        Link to [Real](okf/schemas/target.md#real-section) and
        [Fake](okf/schemas/target.md#non-existent-section).
    """).strip(),
        encoding="utf-8",
    )

    report = validate_directory(temp_okf_workspace, repo_root=tmp_path, strict=False)
    assert any(w.rule_id == "LNK-003" for w in report.warnings)


def test_validator_link_rule_lnk004_orphan_concept(
    temp_okf_workspace: Path, tmp_path: Path
):
    orphan = temp_okf_workspace / "research" / "lonely-study.md"
    orphan.write_text(
        textwrap.dedent("""
        ---
        type: research
        title: Lonely Study
        description: Unconnected research note.
        ---
        # Lonely Study
        No incoming or outgoing links.
    """).strip(),
        encoding="utf-8",
    )

    report = validate_directory(temp_okf_workspace, repo_root=tmp_path, strict=False)
    assert any(w.rule_id == "LNK-004" for w in report.warnings)


def test_validator_link_rule_lnk005_cycle_detection(
    temp_okf_workspace: Path, tmp_path: Path
):
    node_a = temp_okf_workspace / "architectures" / "node_a.md"
    node_b = temp_okf_workspace / "architectures" / "node_b.md"

    node_a.write_text(
        textwrap.dedent("""
        ---
        type: architecture
        title: Node A
        description: Node A
        depends_on:
          - okf/architectures/node_b.md
        ---
        # Node A
    """).strip(),
        encoding="utf-8",
    )

    node_b.write_text(
        textwrap.dedent("""
        ---
        type: architecture
        title: Node B
        description: Node B
        depends_on:
          - okf/architectures/node_a.md
        ---
        # Node B
    """).strip(),
        encoding="utf-8",
    )

    report = validate_directory(temp_okf_workspace, repo_root=tmp_path, strict=False)
    assert not report.valid
    assert any(e.rule_id == "LNK-005" for e in report.errors)


def test_validator_link_rule_lnk006_legacy_redirection(
    temp_okf_workspace: Path, tmp_path: Path
):
    legacy_dir = tmp_path / "docs"
    legacy_dir.mkdir(parents=True, exist_ok=True)

    bad_legacy = legacy_dir / "old_doc.md"
    bad_legacy.write_text(
        textwrap.dedent("""
        ---
        deprecated: true
        canonical_okf_path: okf/non-existent-target.md
        ---
        # Old Doc
    """).strip(),
        encoding="utf-8",
    )

    validator = OKFValidator(repo_root=tmp_path)
    report = validator.validate_knowledge_base(
        temp_okf_workspace, legacy_dirs=[legacy_dir]
    )
    assert not report.valid
    assert any(e.rule_id == "LNK-006" for e in report.errors)


def test_validator_strict_mode_escalates_warnings(
    temp_okf_workspace: Path, tmp_path: Path
):
    file_p = temp_okf_workspace / "architectures" / "h1_strict.md"
    file_p.write_text(
        textwrap.dedent("""
        ---
        type: architecture
        title: Official Title
        description: Testing strict mode.
        ---
        # Differing Heading
    """).strip(),
        encoding="utf-8",
    )

    # In strict mode, VAL-S09 warning becomes error
    report = validate_file(file_p, repo_root=tmp_path, strict=True)
    assert not report.valid
    assert report.error_count >= 1


def test_rich_validation_formatter(sample_populated_kb: Path, tmp_path: Path):
    report = validate_directory(sample_populated_kb, repo_root=tmp_path)
    buf = StringIO()
    console = Console(file=buf, color_system=None)
    formatter = RichValidationFormatter(console=console)
    formatter.format_report(report)

    output = buf.getvalue()
    assert "OKF v0.2 Knowledge Base Validation" in output
    assert "VALIDATION SUCCEEDED" in output


def test_rich_validation_formatter_prints_markup_in_findings_literally():
    """A validation finding whose text looks like Rich markup prints it as written."""
    report = ValidationReport(
        file_count=1,
        errors=[
            ValidationErrorItem(
                rule_id="LNK-007",
                message="[b]X[/b]",
                file_path="[i]f[/i].md",
                line=3,
            )
        ],
    )
    buf = StringIO()
    formatter = RichValidationFormatter(
        console=Console(file=buf, color_system=None, width=200)
    )

    formatter.format_report(report)

    assert "[b]X[/b]" in buf.getvalue()
    assert "[i]f[/i].md" in buf.getvalue()


def _ignore_dot_notes(monkeypatch) -> None:
    """Treat every path under .notes/ as git-ignored, without running git."""
    monkeypatch.setattr(
        validator_module,
        "_git_ignored_paths",
        lambda root, paths: {path for path in paths if path.startswith(".notes/")},
    )


def _lnk007(report) -> list:
    """Return the LNK-007 errors in a validation report."""
    return [item for item in report.errors if item.rule_id == "LNK-007"]


def _concept(tmp_path: Path, frontmatter: str, body: str = "Body.\n") -> Path:
    """Write one concept under tmp_path/okf and return the okf directory."""
    okf_dir = tmp_path / "okf"
    okf_dir.mkdir(exist_ok=True)
    (okf_dir / "concept.md").write_text(
        "---\ntype: concept\ntitle: Pointer\n"
        f"description: Points at a gitignored file.\n{frontmatter}---\n\n{body}",
        encoding="utf-8",
    )
    return okf_dir


def test_lnk007_flags_resource_pointer_into_gitignored_path(tmp_path, monkeypatch):
    """A resource pointer into a git-ignored path gets one LNK-007 error.

    Invalid review note: CLAUDE.md Code rule 2 requires a docstring on every test,
    so this one stays; it states the one-error count the name omits.
    """
    _ignore_dot_notes(monkeypatch)
    okf_dir = _concept(tmp_path, 'resource: ".notes/planning/inventory.jsonl"\n')

    report = validate_directory(okf_dir, repo_root=tmp_path)

    assert len(_lnk007(report)) == 1


def test_lnk007_flags_gitignored_pointer_even_when_the_file_exists(
    tmp_path, monkeypatch
):
    """A git-ignored pointer gets LNK-007 even when the file exists locally."""
    _ignore_dot_notes(monkeypatch)
    (tmp_path / ".notes" / "planning").mkdir(parents=True)
    (tmp_path / ".notes" / "planning" / "inventory.jsonl").write_text(
        "{}\n", encoding="utf-8"
    )
    okf_dir = _concept(tmp_path, 'resource: ".notes/planning/inventory.jsonl"\n')

    report = validate_directory(okf_dir, repo_root=tmp_path)

    assert len(_lnk007(report)) == 1


def test_lnk007_passes_a_pointer_to_a_tracked_path(tmp_path, monkeypatch):
    """A pointer to a tracked path gets no LNK-007."""
    _ignore_dot_notes(monkeypatch)
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text("x = 1\n", encoding="utf-8")
    okf_dir = _concept(tmp_path, 'resource: "src/app.py"\n')

    report = validate_directory(okf_dir, repo_root=tmp_path)

    assert _lnk007(report) == []


def test_lnk007_flags_relationship_fields_and_inline_links_into_gitignored_paths(
    tmp_path, monkeypatch
):
    """A relationship field and an inline link into an ignored path each get LNK-007."""
    _ignore_dot_notes(monkeypatch)
    okf_dir = _concept(
        tmp_path,
        'related: [".notes/planning/inventory.jsonl"]\n',
        "See [inventory](.notes/planning/inventory.jsonl).\n",
    )

    report = validate_directory(okf_dir, repo_root=tmp_path)

    assert len(_lnk007(report)) == 2
    # The target is missing here too, so its existence checks report it as well.
    assert {item.rule_id for item in report.errors} >= {"LNK-001", "LNK-002"}


def test_lnk007_ignores_a_gitignored_path_named_only_in_a_code_span(
    tmp_path, monkeypatch
):
    """A git-ignored path named only in a code span is prose, not a link."""
    _ignore_dot_notes(monkeypatch)
    okf_dir = _concept(
        tmp_path, "", "The plan lives under `.notes/plans/` by convention.\n"
    )

    report = validate_directory(okf_dir, repo_root=tmp_path)

    assert _lnk007(report) == []


def test_lnk007_flags_reserved_index_and_log_links_into_gitignored_paths(
    tmp_path, monkeypatch
):
    """An okf-v0.2 index.md or log.md link into a git-ignored path gets LNK-007 too."""
    _ignore_dot_notes(monkeypatch)
    (tmp_path / ".notes" / "planning").mkdir(parents=True)
    (tmp_path / ".notes" / "planning" / "inventory.jsonl").write_text(
        "{}\n", encoding="utf-8"
    )
    okf_dir = tmp_path / "okf"
    okf_dir.mkdir()
    (okf_dir / "index.md").write_text(
        "# Index\n\n## Planning\n\n- [Inventory](../.notes/planning/inventory.jsonl)\n",
        encoding="utf-8",
    )
    (okf_dir / "log.md").write_text(
        "# Log\n\n## 2026-12-01\n\n"
        "- Read [inventory](../.notes/planning/inventory.jsonl)\n",
        encoding="utf-8",
    )

    report = validate_directory(
        okf_dir, repo_root=tmp_path, profile=ValidationProfile.OKF_V02
    )

    assert len([item for item in report.warnings if item.rule_id == "LNK-007"]) == 2


def test_reserved_files_with_bad_encoding_keep_the_report(tmp_path, monkeypatch):
    """A non-UTF-8 index.md or log.md reports VAL-S01 instead of ending validation."""
    _ignore_dot_notes(monkeypatch)
    okf_dir = tmp_path / "okf"
    okf_dir.mkdir()
    (okf_dir / "index.md").write_bytes(b"# Index\n\n- Read \xff\xfe\n")
    (okf_dir / "log.md").write_bytes(b"# Log\n\n## 2026-12-01\n\n- Read \xff\xfe\n")

    report = validate_directory(
        okf_dir, repo_root=tmp_path, profile=ValidationProfile.OKF_V02
    )

    assert len([item for item in report.errors if item.rule_id == "VAL-S01"]) == 2


def test_markup_free_drops_terminal_control_characters():
    """An ESC sequence or other control byte in printed text is dropped, not run."""
    text = "a\x1b[2Jb\x1b]0;x\x07c\x9bd\x7fe\tf\ng"

    assert validator_module.markup_free(text) == "a[2Jb]0;xcde\tf\ng"


def test_reserved_files_are_parsed_once(tmp_path, monkeypatch):
    """Each reserved index.md and log.md is parsed once, and its links are kept."""
    _ignore_dot_notes(monkeypatch)
    (tmp_path / ".notes").mkdir()
    (tmp_path / ".notes" / "x.jsonl").write_text("{}\n", encoding="utf-8")
    okf_dir = tmp_path / "okf"
    okf_dir.mkdir()
    (okf_dir / "index.md").write_text(
        "# Index\n\n## Planning\n\n- [X](../.notes/x.jsonl)\n", encoding="utf-8"
    )
    (okf_dir / "log.md").write_text(
        "# Log\n\n## 2026-12-01\n\n- Read [x](../.notes/x.jsonl)\n", encoding="utf-8"
    )
    parses: list[str] = []

    def counting(name: str):
        """Wrap a parser so each call is recorded by name."""
        real = getattr(validator_module, name)

        def counted(*args, **kwargs):
            parses.append(name)
            return real(*args, **kwargs)

        return counted

    for name in ("parse_okf_index_file", "parse_okf_log_file"):
        monkeypatch.setattr(validator_module, name, counting(name))

    report = validate_directory(
        okf_dir, repo_root=tmp_path, profile=ValidationProfile.OKF_V02
    )

    assert sorted(parses) == ["parse_okf_index_file", "parse_okf_log_file"]
    assert len([item for item in report.warnings if item.rule_id == "LNK-007"]) == 2


def test_gitignored_check_judges_nothing_when_git_cannot_answer(tmp_path, monkeypatch):
    """When git cannot answer, no path is judged as ignored."""
    completed = subprocess.CompletedProcess(
        args=[], returncode=128, stdout="", stderr="fatal: not a git repository"
    )
    monkeypatch.setattr(
        validator_module.subprocess, "run", lambda *args, **kwargs: completed
    )

    assert validator_module._git_ignored_paths(tmp_path, [".notes/x.md"]) == set()


def test_gitignored_check_judges_nothing_when_git_cannot_start(tmp_path, monkeypatch):
    """A missing git binary leaves every path unjudged, not an aborted validation."""

    def no_git(*args, **kwargs):
        raise FileNotFoundError("git")

    monkeypatch.setattr(validator_module.subprocess, "run", no_git)

    assert validator_module._git_ignored_paths(tmp_path, [".notes/x.md"]) == set()


def test_gitignored_check_parses_nul_separated_ignored_paths(tmp_path, monkeypatch):
    """Git's NUL-separated answer yields each ignored path."""
    completed = subprocess.CompletedProcess(
        args=[], returncode=0, stdout=".notes/x.md\0", stderr=""
    )
    monkeypatch.setattr(
        validator_module.subprocess, "run", lambda *args, **kwargs: completed
    )

    assert validator_module._git_ignored_paths(tmp_path, [".notes/x.md", "a.md"]) == {
        ".notes/x.md"
    }


def test_gitignored_check_judges_each_path_when_one_fails_the_batch(
    tmp_path, monkeypatch
):
    """A refused batch is judged path by path, so one bad path hides nothing."""

    def fake_run(args, input=None, **_kwargs):
        """Answer the git probe and refuse a batch that holds the symlinked path."""
        if "rev-parse" in args:
            return subprocess.CompletedProcess(args, 0, "true\n", "")
        paths = [path for path in (input or "").split("\0") if path]
        if "link/x" in paths and len(paths) > 1:
            return subprocess.CompletedProcess(args, 128, "", "beyond a symbolic link")
        ignored = [path for path in paths if path.startswith(".notes/")]
        stdout = "".join(f"{path}\0" for path in ignored)
        return subprocess.CompletedProcess(args, 0 if ignored else 1, stdout, "")

    monkeypatch.setattr(validator_module.subprocess, "run", fake_run)

    assert validator_module._git_ignored_paths(tmp_path, ["link/x", ".notes/y"]) == {
        ".notes/y"
    }


def test_lnk007_judges_only_the_spelling_a_link_resolves_to(tmp_path, monkeypatch):
    """A link is judged at the one spelling the resolver reads."""
    monkeypatch.setattr(
        validator_module,
        "_git_ignored_paths",
        lambda root, paths: {path for path in paths if path == "okf/sub/dist/a.md"},
    )
    (tmp_path / "dist").mkdir()
    (tmp_path / "dist" / "a.md").write_text("# A\n", encoding="utf-8")
    sub = tmp_path / "okf" / "sub"
    sub.mkdir(parents=True)
    (sub / "concept.md").write_text(
        "---\ntype: concept\ntitle: Pointer\n"
        "description: Links to a tracked file.\n---\n\n"
        "See [a](dist/a.md).\n",
        encoding="utf-8",
    )

    report = validate_directory(tmp_path / "okf", repo_root=tmp_path)

    assert _lnk007(report) == []


def test_gitignore_spelling_follows_the_v02_bundle_root_for_a_leading_slash(tmp_path):
    """An okf-v0.2 leading slash is judged against the bundle root."""
    bundle = tmp_path / "okf"
    bundle.mkdir()
    validator = OKFValidator(repo_root=tmp_path, profile=ValidationProfile.OKF_V02)

    spelling = validator._gitignore_spelling(
        bundle / "concept.md", "/x.md", tmp_path, bundle_root=bundle
    )

    assert spelling == "okf/x.md"


def test_lnk007_judges_a_top_level_resource_at_the_repository_root(
    tmp_path, monkeypatch
):
    """Judge a top-level resource at the repository root, where freshness reads it."""
    monkeypatch.setattr(
        validator_module,
        "_git_ignored_paths",
        lambda root, paths: {path for path in paths if path == "dist/app.py"},
    )
    (tmp_path / "okf" / "dist").mkdir(parents=True)
    (tmp_path / "okf" / "dist" / "app.py").write_text("x = 1\n", encoding="utf-8")
    okf_dir = _concept(tmp_path, "resource: dist/app.py\n")

    report = validate_directory(okf_dir, repo_root=tmp_path)

    assert len(_lnk007(report)) == 1


def test_gitignore_spelling_keeps_a_missing_relative_target_in_repo(tmp_path):
    """Judge a missing target at its first spelling inside the repository."""
    okf = tmp_path / "okf"
    okf.mkdir()
    validator = OKFValidator(repo_root=tmp_path)

    spelling = validator._gitignore_spelling(
        okf / "concept.md", "../.notes/missing.md", tmp_path
    )

    assert spelling == ".notes/missing.md"


def test_gitignored_check_probes_git_once_when_it_cannot_use_the_repo(
    tmp_path, monkeypatch
):
    """Outside a git checkout, git is probed once rather than once per path."""
    calls = []

    def fake_run(args, **_kwargs):
        """Refuse every git call and record its arguments."""
        calls.append(args)
        return subprocess.CompletedProcess(args, 128, "", "not a git repository")

    monkeypatch.setattr(validator_module.subprocess, "run", fake_run)

    ignored = validator_module._git_ignored_paths(tmp_path, ["a.md", "b.md", "c.md"])

    assert ignored == set()
    assert len(calls) == 2


def test_gitignored_check_isolates_one_refused_path_in_few_probes(
    tmp_path, monkeypatch
):
    """One path git refuses costs a handful of probes, not one per candidate."""
    candidates = [f"d/{index:03d}.md" for index in range(64)]
    ignored_paths = {"d/002.md"}
    probes = []

    def fake_check_ignore(root, paths):
        """Refuse any batch holding d/031.md; otherwise report the ignored paths."""
        probes.append(list(paths))
        if "d/031.md" in paths:
            return None
        return {path for path in paths if path in ignored_paths}

    monkeypatch.setattr(validator_module, "_check_ignore", fake_check_ignore)
    monkeypatch.setattr(validator_module, "_in_git_checkout", lambda root: True)

    ignored = validator_module._git_ignored_paths(tmp_path, candidates)

    assert ignored == {"d/002.md"}
    assert len(probes) <= 20


def test_gitignore_spelling_judges_the_in_repo_candidate_the_resolver_reads(tmp_path):
    """Judge the in-repository spelling even when a sibling outside the repo exists."""
    repo = tmp_path / "repo"
    (repo / "okf").mkdir(parents=True)
    (repo / ".notes").mkdir()
    (repo / ".notes" / "x.md").write_text("# X\n", encoding="utf-8")
    (tmp_path / ".notes").mkdir()
    (tmp_path / ".notes" / "x.md").write_text("# X\n", encoding="utf-8")
    validator = OKFValidator(repo_root=repo)

    spelling = validator._gitignore_spelling(
        repo / "okf" / "concept.md", "../.notes/x.md", repo
    )

    assert spelling == ".notes/x.md"


def test_git_env_drops_inherited_object_directory(monkeypatch):
    """An inherited GIT_OBJECT_DIRECTORY can point git at another checkout's objects."""
    monkeypatch.setenv("GIT_OBJECT_DIRECTORY", "missing/objects")
    assert "GIT_OBJECT_DIRECTORY" not in validator_module._git_env()


def test_git_calls_drop_inherited_repository_location(tmp_path, monkeypatch):
    """Git calls ignore GIT_DIR and GIT_WORK_TREE inherited from another repository."""
    monkeypatch.setenv("GIT_DIR", "/elsewhere/.git")
    monkeypatch.setenv("GIT_WORK_TREE", "/elsewhere")
    seen = []

    def fake_run(args, **kwargs):
        """Record the environment each git call would run with."""
        seen.append(kwargs["env"] if kwargs.get("env") is not None else os.environ)
        return subprocess.CompletedProcess(args, 1, "", "")

    monkeypatch.setattr(validator_module.subprocess, "run", fake_run)

    validator_module._check_ignore(tmp_path, ["a.md"])
    validator_module._in_git_checkout(tmp_path)

    assert len(seen) == 2
    for env in seen:
        assert "GIT_DIR" not in env
        assert "GIT_WORK_TREE" not in env


def test_git_calls_disable_repo_configured_fsmonitor(tmp_path, monkeypatch):
    """Git calls disable a checkout's core.fsmonitor, which would run a command."""
    seen = []

    def fake_run(args, **kwargs):
        """Record the argument list each git call would run with."""
        seen.append(list(args))
        return subprocess.CompletedProcess(args, 1, "", "")

    monkeypatch.setattr(validator_module.subprocess, "run", fake_run)

    validator_module._check_ignore(tmp_path, ["a.md"])
    validator_module._in_git_checkout(tmp_path)

    assert len(seen) == 2
    for args in seen:
        assert args[:3] == ["git", "-c", "core.fsmonitor=false"]


def test_lnk007_skips_a_uri_resource_that_a_rule_would_match(tmp_path, monkeypatch):
    """A resource that names a URI is external, so no ignore rule judges its path."""
    monkeypatch.setattr(
        validator_module,
        "_git_ignored_paths",
        lambda root, paths: {path for path in paths if path.endswith(".parquet")},
    )
    okf_dir = _concept(tmp_path, 'resource: "gs://bucket/data.parquet"\n')

    report = validate_directory(okf_dir, repo_root=tmp_path)

    assert _lnk007(report) == []


def test_lnk007_skips_a_file_uri_with_a_scheme_but_no_slashes(tmp_path, monkeypatch):
    """A file: URI has a scheme without //, so it names nothing in the repository."""
    monkeypatch.setattr(
        validator_module,
        "_git_ignored_paths",
        lambda root, paths: {path for path in paths if path.endswith(".parquet")},
    )
    okf_dir = _concept(tmp_path, 'resource: "file:/data.parquet"\n')

    report = validate_directory(okf_dir, repo_root=tmp_path)

    assert _lnk007(report) == []


def test_lnk007_judges_a_local_path_whose_first_segment_has_a_colon(
    tmp_path, monkeypatch
):
    """A ./ prefix keeps a local path with a colon in its first segment judged."""
    monkeypatch.setattr(
        validator_module,
        "_git_ignored_paths",
        lambda root, paths: {path for path in paths if path.endswith(".parquet")},
    )
    okf_dir = _concept(tmp_path, 'resource: "./notes:x.parquet"\n')

    report = validate_directory(okf_dir, repo_root=tmp_path)

    assert len(_lnk007(report)) == 1


def test_lnk007_flags_a_pointer_through_a_git_ignored_symlink(tmp_path, monkeypatch):
    """A pointer through an ignored alias is flagged, since other checkouts lack it."""
    (tmp_path / "runs" / "2026").mkdir(parents=True)
    (tmp_path / "runs" / "2026" / "out.csv").write_text("x")
    (tmp_path / "latest").symlink_to("runs/2026")
    monkeypatch.setattr(
        validator_module,
        "_git_ignored_paths",
        lambda root, paths: {path for path in paths if path == "latest"},
    )
    okf_dir = _concept(tmp_path, 'resource: "latest/out.csv"\n')

    report = validate_directory(okf_dir, repo_root=tmp_path)

    assert len(_lnk007(report)) == 1


def test_lnk007_flags_an_ignored_symlink_to_a_tracked_file(tmp_path, monkeypatch):
    """An ignored symlink is judged at its own spelling, not only its tracked target."""
    (tmp_path / "tracked.txt").write_text("x")
    (tmp_path / "ignored-link").symlink_to("tracked.txt")
    monkeypatch.setattr(
        validator_module,
        "_git_ignored_paths",
        lambda root, paths: {path for path in paths if path == "ignored-link"},
    )
    okf_dir = _concept(tmp_path, 'resource: "ignored-link"\n')

    report = validate_directory(okf_dir, repo_root=tmp_path)

    assert len(_lnk007(report)) == 1


def _ignoring(monkeypatch, *names: str) -> None:
    """Treat exactly the named repo paths as git-ignored, without running git."""
    monkeypatch.setattr(
        validator_module,
        "_git_ignored_paths",
        lambda root, paths: {path for path in paths if path in names},
    )


# Review note (ej3_, invalid): these LNK-007 tests use helpers defined in this file.
# Splitting the file is a refactor, not a defect: test_validator.py was 1,716 lines
# at 59b2bf5e3f, before this PR.
def test_lnk007_flags_an_ignored_symlink_in_the_middle_of_a_link_chain(
    tmp_path, monkeypatch
):
    """A tracked link through an ignored alias to a tracked file gets LNK-007."""
    (tmp_path / "tracked.txt").write_text("x")
    (tmp_path / "ignored-alias").symlink_to("tracked.txt")
    (tmp_path / "latest").symlink_to("ignored-alias")
    _ignoring(monkeypatch, "ignored-alias")
    okf_dir = _concept(tmp_path, 'resource: "latest"\n')

    report = validate_directory(okf_dir, repo_root=tmp_path)

    assert len(_lnk007(report)) == 1


def test_lnk007_flags_an_ignored_symlink_after_a_tracked_link_in_the_same_path(
    tmp_path, monkeypatch
):
    """A tracked dir link, then an ignored symlink inside it, gets LNK-007."""
    (tmp_path / "real").mkdir()
    (tmp_path / "real" / "tracked.txt").write_text("x")
    (tmp_path / "real" / "ignored-alias").symlink_to("tracked.txt")
    (tmp_path / "linked").symlink_to("real")
    _ignoring(monkeypatch, "real/ignored-alias")
    okf_dir = _concept(tmp_path, 'resource: "linked/ignored-alias"\n')

    report = validate_directory(okf_dir, repo_root=tmp_path)

    assert len(_lnk007(report)) == 1


def _dotdot_after_a_symlink(tmp_path) -> None:
    """Lay out `latest -> dir/jump/../file`, with `dir/jump` a link to `other/deep`."""
    (tmp_path / "dir").mkdir()
    (tmp_path / "other" / "deep").mkdir(parents=True)
    (tmp_path / "tracked.txt").write_text("x")
    (tmp_path / "dir" / "jump").symlink_to("../other/deep")
    (tmp_path / "latest").symlink_to("dir/jump/../file")


def test_lnk007_applies_dotdot_after_a_symlink_at_the_links_real_place(
    tmp_path, monkeypatch
):
    """A `..` after a directory link steps up from the link's target, as the OS does."""
    _dotdot_after_a_symlink(tmp_path)
    (tmp_path / "other" / "file").write_text("x")
    (tmp_path / "dir" / "file").symlink_to("../tracked.txt")
    _ignoring(monkeypatch, "dir/file")
    okf_dir = _concept(tmp_path, 'resource: "latest"\n')

    report = validate_directory(okf_dir, repo_root=tmp_path)

    assert _lnk007(report) == []


def test_lnk007_judges_the_symlink_a_dotdot_path_really_reaches(tmp_path, monkeypatch):
    """The ignored link at `other/file` is judged, not the one at `dir/file`."""
    _dotdot_after_a_symlink(tmp_path)
    (tmp_path / "other" / "file").symlink_to("../tracked.txt")
    _ignoring(monkeypatch, "other/file")
    okf_dir = _concept(tmp_path, 'resource: "latest"\n')

    report = validate_directory(okf_dir, repo_root=tmp_path)

    assert len(_lnk007(report)) == 1


def test_lnk007_judges_every_hop_of_a_symlink_loop_once(tmp_path, monkeypatch):
    """A loop of links ends the walk, and an ignored hop in it still gets LNK-007."""
    (tmp_path / "a").symlink_to("b")
    (tmp_path / "b").symlink_to("a")
    _ignoring(monkeypatch, "b")
    okf_dir = _concept(tmp_path, 'resource: "a"\n')

    report = validate_directory(okf_dir, repo_root=tmp_path)

    assert len(_lnk007(report)) == 1


def test_lnk007_judges_an_ignored_alias_after_a_directory_link_met_twice(
    tmp_path, monkeypatch
):
    """A path through one directory link twice still reaches the alias after it."""
    (tmp_path / "tracked.txt").write_text("x\n", encoding="utf-8")
    (tmp_path / "again").symlink_to(".")
    (tmp_path / "ignored-alias").symlink_to("tracked.txt")
    _ignoring(monkeypatch, "ignored-alias")
    okf_dir = _concept(tmp_path, 'resource: "again/again/ignored-alias"\n')

    report = validate_directory(okf_dir, repo_root=tmp_path)

    assert len(_lnk007(report)) == 1


def test_lnk007_ends_a_self_loop_reached_after_a_repeated_link(tmp_path, monkeypatch):
    """A loop after a repeated link is judged once, and the walk still ends."""
    (tmp_path / "again").symlink_to(".")
    (tmp_path / "spin").symlink_to("spin")
    _ignoring(monkeypatch, "spin")
    okf_dir = _concept(tmp_path, 'resource: "again/spin"\n')

    report = validate_directory(okf_dir, repo_root=tmp_path)

    assert len(_lnk007(report)) == 1


def test_lnk007_reads_each_link_of_a_branching_chain_once(tmp_path, monkeypatch):
    """Each link in a branching chain is read once, not once per path to it."""
    links = 30
    for index in range(links):
        (tmp_path / f"a{index}").symlink_to(f"a{index + 1}/a{index + 1}")
    (tmp_path / f"a{links}").symlink_to(".")
    budget = 4 * (links + 1)
    reads = 0
    real_readlink = os.readlink

    def bounded_readlink(path, *args, **kwargs):
        """Read a link, failing fast once the walk has read more than it needs."""
        nonlocal reads
        reads += 1
        if reads > budget:
            raise AssertionError(f"the walk read links more than {budget} times")
        return real_readlink(path, *args, **kwargs)

    monkeypatch.setattr(os, "readlink", bounded_readlink)
    hops = OKFValidator(repo_root=tmp_path)._literal_symlink_spellings(
        tmp_path / "doc.md", "a0", tmp_path, resource=True
    )

    assert reads <= 2 * (links + 1)
    assert hops == [f"a{index}" for index in range(links + 1)]


def test_lnk007_judges_an_ignored_alias_behind_a_link_outside_the_repository(
    tmp_path, tmp_path_factory, monkeypatch
):
    """An outside link into an ignored in-repository alias still judges the alias."""
    outside = tmp_path_factory.mktemp("outside")
    (tmp_path / "tracked.txt").write_text("x\n", encoding="utf-8")
    (tmp_path / "ignored-alias").symlink_to("tracked.txt")
    (outside / "link").symlink_to(tmp_path / "ignored-alias")
    (tmp_path / "ext").symlink_to(outside / "link")
    _ignoring(monkeypatch, "ignored-alias")
    okf_dir = _concept(tmp_path, 'resource: "ext"\n')

    report = validate_directory(okf_dir, repo_root=tmp_path)

    assert len(_lnk007(report)) == 1


def test_lnk007_ends_a_loop_of_links_outside_the_repository(
    tmp_path, tmp_path_factory, monkeypatch
):
    """A loop of links outside the repository ends the walk without an LNK-007."""
    outside = tmp_path_factory.mktemp("outside")
    (outside / "a").symlink_to("b")
    (outside / "b").symlink_to("a")
    (tmp_path / "ext").symlink_to(outside / "a")
    _ignoring(monkeypatch)
    okf_dir = _concept(tmp_path, 'resource: "ext"\n')

    report = validate_directory(okf_dir, repo_root=tmp_path)

    assert _lnk007(report) == []


def test_lnk007_follows_an_absolute_target_spelled_through_an_alias_of_the_root(
    tmp_path, monkeypatch
):
    """An absolute link target through an alias of the repo is judged in the repo."""
    repo = tmp_path / "repo"
    repo.mkdir()
    (tmp_path / "alias-of-repo").symlink_to(repo)
    (repo / "tracked.txt").write_text("x")
    (repo / "ignored-alias").symlink_to("tracked.txt")
    (repo / "latest").symlink_to(tmp_path / "alias-of-repo" / "ignored-alias")
    _ignoring(monkeypatch, "ignored-alias")
    okf_dir = _concept(repo, 'resource: "latest"\n')

    report = validate_directory(okf_dir, repo_root=repo)

    assert len(_lnk007(report)) == 1


def test_lnk007_a_resource_with_a_nul_byte_does_not_end_the_report(
    tmp_path, monkeypatch
):
    """A NUL in a resource is one git cannot judge; the other files still validate."""
    _ignoring(monkeypatch)
    okf_dir = _concept(tmp_path, 'resource: "bad\\0file"\n')
    (okf_dir / "other.md").write_text(
        "---\ntype: concept\ntitle: Other\ndescription: Has a broken link.\n---\n\n"
        "See [gone](gone.md).\n",
        encoding="utf-8",
    )

    report = validate_directory(okf_dir, repo_root=tmp_path)

    assert _lnk007(report) == []
    assert any(item.rule_id == "LNK-002" for item in report.errors)


def test_lnk007_a_depends_on_with_a_nul_byte_is_reported_by_lnk001(
    tmp_path, monkeypatch
):
    """A NUL in a frontmatter pointer ends at the existing LNK-001, not an abort."""
    _ignoring(monkeypatch)
    okf_dir = _concept(tmp_path, 'depends_on: ["bad\\0file.md"]\n')

    report = validate_directory(okf_dir, repo_root=tmp_path)

    assert any(item.rule_id == "LNK-001" for item in report.errors)


def test_lnk007_still_checks_the_anchor_of_an_ignored_link(tmp_path, monkeypatch):
    """An ignored link to an existing file still has its fragment checked."""
    _ignore_dot_notes(monkeypatch)
    (tmp_path / ".notes").mkdir()
    (tmp_path / ".notes" / "target.md").write_text("# Real\n", encoding="utf-8")
    okf_dir = _concept(tmp_path, "", body="See [t](../.notes/target.md#missing).\n")

    report = validate_directory(okf_dir, repo_root=tmp_path)

    assert len(_lnk007(report)) == 1
    assert any(item.rule_id == "LNK-003" for item in report.errors + report.warnings)


def test_lnk007_flags_an_inline_link_through_a_git_ignored_alias(tmp_path, monkeypatch):
    """An inline link through an ignored alias gets LNK-007."""
    (tmp_path / "runs" / "2026").mkdir(parents=True)
    (tmp_path / "runs" / "2026" / "out.csv").write_text("x")
    (tmp_path / "latest").symlink_to("runs/2026")
    monkeypatch.setattr(
        validator_module,
        "_git_ignored_paths",
        lambda root, paths: {path for path in paths if path == "latest"},
    )
    okf_dir = _concept(tmp_path, "", body="See [out](latest/out.csv).\n")

    report = validate_directory(okf_dir, repo_root=tmp_path)

    assert len(_lnk007(report)) == 1


def test_lnk007_judges_a_link_through_a_symlink_at_its_real_location(
    tmp_path, monkeypatch
):
    """A pointer through an in-repo symlink into an ignored directory gets LNK-007."""
    _ignore_dot_notes(monkeypatch)
    (tmp_path / ".notes").mkdir()
    (tmp_path / ".notes" / "inventory.jsonl").write_text("{}\n", encoding="utf-8")
    (tmp_path / "alias").symlink_to(".notes")
    okf_dir = _concept(tmp_path, 'resource: "alias/inventory.jsonl"\n')

    report = validate_directory(okf_dir, repo_root=tmp_path)

    assert len(_lnk007(report)) == 1


def test_lnk007_flags_attested_computation_assets_into_gitignored_paths(
    tmp_path, monkeypatch
):
    """The computation, executor and attester paths are each judged for LNK-007."""
    _ignore_dot_notes(monkeypatch)
    okf_dir = tmp_path / "okf"
    okf_dir.mkdir()
    (okf_dir / "revenue.md").write_text(
        textwrap.dedent("""
        ---
        type: Attested Computation
        runtime: bigquery
        computation: "../.notes/revenue.sql"
        executor:
          resource: "../.notes/run.md"
          receipt: [job_id]
        attester:
          resource: "../.notes/attest.py"
        ---
        # Computation
        """).strip(),
        encoding="utf-8",
    )

    report = validate_directory(
        okf_dir, repo_root=tmp_path, profile=ValidationProfile.OKF_V02
    )

    assert len([i for i in report.warnings if i.rule_id == "LNK-007"]) == 3


def test_gitignore_spelling_names_the_file_the_resolver_resolves(tmp_path):
    """The ignore check judges the file the resolver reads, for each reference form."""
    (tmp_path / "okf").mkdir()
    (tmp_path / ".notes").mkdir()
    (tmp_path / ".notes" / "x.md").write_text("# X\n", encoding="utf-8")
    source = tmp_path / "okf" / "concept.md"
    validator = OKFValidator(repo_root=tmp_path)

    for ref in ("../.notes/x.md", ".notes/x.md", "/.notes/x.md"):
        assert validator._gitignore_spelling(source, ref, tmp_path) == ".notes/x.md"


def test_git_calls_read_paths_as_utf8_under_any_locale(monkeypatch):
    """Git's paths decode as UTF-8, so a non-UTF-8 locale cannot fail them."""
    seen = []

    def fake_run(args, **kwargs):
        """Record the keyword arguments of each git call."""
        seen.append(kwargs)
        return subprocess.CompletedProcess(args, 1, "", "")

    monkeypatch.setattr(validator_module.subprocess, "run", fake_run)

    validator_module._check_ignore(Path("."), ["données/é.md"])

    assert seen[0]["encoding"] == "utf-8"
    assert seen[0]["errors"] == "surrogateescape"


def test_lnk007_skips_a_resource_with_a_leading_slash(tmp_path, monkeypatch):
    """A leading slash is an absolute path to freshness, so it is not judged."""
    _ignore_dot_notes(monkeypatch)
    (tmp_path / ".notes").mkdir()
    (tmp_path / ".notes" / "x.md").write_text("# X\n", encoding="utf-8")
    okf_dir = _concept(tmp_path, "resource: /.notes/x.md\n")

    report = validate_directory(okf_dir, repo_root=tmp_path)

    assert _lnk007(report) == []


def test_gitignore_spelling_does_not_judge_a_symlink_loop(tmp_path, monkeypatch):
    """A symlink loop that resolve() rejects on Python 3.12 is not judged."""
    real_resolve = Path.resolve

    def resolve_or_loop(self, *args, **kwargs):
        """Raise the RuntimeError Python 3.12 raises for a symlink loop."""
        if "loop" in self.parts:
            raise RuntimeError(f"Symlink loop from '{self}'")
        return real_resolve(self, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", resolve_or_loop)
    (tmp_path / "okf").mkdir()
    validator = OKFValidator(repo_root=tmp_path)

    spelling = validator._gitignore_spelling(
        tmp_path / "okf" / "concept.md", "loop/a.md", tmp_path
    )

    assert spelling is None


def test_gitignore_spelling_skips_a_symlink_out_of_the_repo(tmp_path):
    """A path through a symlink out of the repository is not judged."""
    repo = tmp_path / "repo"
    (repo / "okf").mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (repo / "alias").symlink_to(outside, target_is_directory=True)
    validator = OKFValidator(repo_root=repo)

    spelling = validator._gitignore_spelling(
        repo / "okf" / "concept.md", "alias/x.md", repo
    )

    assert spelling is None


def test_lnk007_preserves_symlink_semantics_for_resource_parent_traversal(
    tmp_path, monkeypatch
):
    """Top-level resource `jump/../out.csv` resolves through `jump` like freshness."""
    (tmp_path / "real" / "deep").mkdir(parents=True)
    (tmp_path / "real" / "out.csv").write_text("x\n", encoding="utf-8")
    (tmp_path / "out.csv").write_text("y\n", encoding="utf-8")
    (tmp_path / "jump").symlink_to(Path("real/deep"), target_is_directory=True)
    okf_dir = _concept(tmp_path, "resource: jump/../out.csv\n")

    monkeypatch.setattr(
        validator_module,
        "_git_ignored_paths",
        lambda root, paths: {p for p in paths if p == "real/out.csv"},
    )
    assert len(_lnk007(validate_directory(okf_dir, repo_root=tmp_path))) == 1

    monkeypatch.setattr(
        validator_module,
        "_git_ignored_paths",
        lambda root, paths: {p for p in paths if p == "jump"},
    )
    assert len(_lnk007(validate_directory(okf_dir, repo_root=tmp_path))) == 1

    monkeypatch.setattr(
        validator_module,
        "_git_ignored_paths",
        lambda root, paths: {p for p in paths if p == "out.csv"},
    )
    assert _lnk007(validate_directory(okf_dir, repo_root=tmp_path)) == []


def test_lnk007_keeps_literal_hash_in_top_level_resource_filename(
    tmp_path, monkeypatch
):
    """Freshness treats top-level resource as a filesystem path, keeping `#` literal."""
    (tmp_path / "report#1.csv").write_text("x\n", encoding="utf-8")
    okf_dir = _concept(tmp_path, "resource: report#1.csv\n")

    monkeypatch.setattr(
        validator_module,
        "_git_ignored_paths",
        lambda root, paths: {p for p in paths if p == "report#1.csv"},
    )
    assert len(_lnk007(validate_directory(okf_dir, repo_root=tmp_path))) == 1

    monkeypatch.setattr(
        validator_module,
        "_git_ignored_paths",
        lambda root, paths: {p for p in paths if p == "report"},
    )
    assert _lnk007(validate_directory(okf_dir, repo_root=tmp_path)) == []


def test_lnk007_handles_oserror_for_overlong_paths_without_aborting_report(
    tmp_path, monkeypatch
):
    """Overlong filenames (ENAMETOOLONG) must not crash candidate selection or walk."""
    _ignore_dot_notes(monkeypatch)
    long_name = "a" * 256
    okf_dir = _concept(tmp_path, f"resource: {long_name}\n")
    (okf_dir / "other.md").write_text(
        textwrap.dedent("""
        ---
        type: concept
        title: "Other"
        resource: ".notes/secret.md"
        ---
        # Other
        """).strip(),
        encoding="utf-8",
    )

    validator = OKFValidator(repo_root=tmp_path)
    # Candidate selection for link references also tolerates ENAMETOOLONG.
    validator._gitignore_spellings(okf_dir / "concept.md", long_name, tmp_path)
    report = validate_directory(okf_dir, repo_root=tmp_path)

    assert len(_lnk007(report)) == 1
    assert _lnk007(report)[0].file_path.endswith("other.md")
