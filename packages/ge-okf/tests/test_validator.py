"""Unit tests for OKF Schema and Link Integrity Validator."""

import textwrap
from io import StringIO
from pathlib import Path

from rich.console import Console

from ge_okf.validator import (
    OKFValidator,
    RichValidationFormatter,
    validate_directory,
    validate_file,
)


def test_validator_clean_pass(sample_populated_kb: Path, tmp_path: Path):
    report = validate_directory(sample_populated_kb, repo_root=tmp_path, strict=False)
    assert report.valid
    assert report.error_count == 0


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
