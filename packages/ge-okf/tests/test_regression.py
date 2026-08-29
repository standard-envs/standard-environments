"""Dedicated regression test suite for ge-okf remediation fixes."""

import os
import textwrap
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from ge_okf.freshness import FreshnessAuditor
from ge_okf.graph import KnowledgeGraphBuilder
from ge_okf.models import (
    GraphNode,
    KnowledgeGraph,
    KnowledgeGraphMetadata,
    NodeType,
)
from ge_okf.parser import (
    ParserError,
    parse_markdown_ast,
    parse_okf_file,
    slugify_heading,
)
from ge_okf.validator import OKFValidator

# ==============================================================================
# Regression 1: Out-of-Range Date & Invalid YAML Frontmatter Exception Handling
# ==============================================================================


@pytest.mark.parametrize(
    "invalid_date",
    [
        "2026-99-99",
        "2026-02-30",
        "2026-13-01",
        "2026-00-10",
        "2026-04-31",
    ],
)
def test_regression_out_of_range_date_validator_no_crash(
    tmp_path: Path, invalid_date: str
):
    """Verify PyYAML timestamp ValueError is caught and reported as VAL-S01."""
    doc_path = tmp_path / "invalid_date.md"
    doc_path.write_text(
        textwrap.dedent(f"""
        ---
        type: concept
        title: Invalid Date Concept
        description: Concept with out-of-range date
        timestamp: {invalid_date}
        ---
        # Invalid Date Concept
        """).strip(),
        encoding="utf-8",
    )

    validator = OKFValidator(repo_root=tmp_path)
    doc, errors = validator.validate_file_schema(doc_path)

    assert doc is None
    assert len(errors) > 0
    assert any(e.rule_id == "VAL-S01" for e in errors)
    assert any("YAML syntax/parsing error" in e.message for e in errors)


def test_regression_out_of_range_date_parser_raises_parser_error(tmp_path: Path):
    """Verify parse_okf_file raises ParserError rather than uncaught ValueError."""
    doc_path = tmp_path / "bad_date_parser.md"
    doc_path.write_text(
        textwrap.dedent("""
        ---
        type: concept
        title: Bad Date
        description: Bad date test
        stale_after: 2026-99-99
        ---
        # Bad Date
        """).strip(),
        encoding="utf-8",
    )

    with pytest.raises(ParserError) as exc_info:
        parse_okf_file(doc_path, repo_root=tmp_path)

    assert "YAML Syntax Error" in str(exc_info.value)


# ==============================================================================
# Regression 2: Workspace Boundary Isolation & Path Traversal Rejection
# ==============================================================================


def test_regression_workspace_boundary_relative_traversal(tmp_path: Path):
    """Verify relative path traversal out of workspace root is rejected."""
    okf_dir = tmp_path / "okf"
    okf_dir.mkdir(parents=True)

    # Reference /etc/passwd via relative directory traversal
    rel_traversal = os.path.relpath("/etc/passwd", str(okf_dir))

    doc_path = okf_dir / "traversal.md"
    doc_path.write_text(
        textwrap.dedent(f"""
        ---
        type: concept
        title: Traversal Concept
        description: Attempts to escape repo root
        depends_on:
          - {rel_traversal}
        ---
        # Traversal Concept

        Link to [secret host file]({rel_traversal})
        """).strip(),
        encoding="utf-8",
    )

    validator = OKFValidator(repo_root=tmp_path)
    report = validator.validate_knowledge_base(okf_dir)

    assert not report.valid
    error_rules = {e.rule_id for e in report.errors}
    assert "LNK-001" in error_rules
    assert "LNK-002" in error_rules


def test_regression_workspace_boundary_absolute_path_rejection(tmp_path: Path):
    """Verify absolute host paths are rejected if not contained in repo root."""
    okf_dir = tmp_path / "okf"
    okf_dir.mkdir(parents=True)

    doc_path = okf_dir / "absolute_ref.md"
    doc_path.write_text(
        textwrap.dedent("""
        ---
        type: concept
        title: Absolute Ref Concept
        description: Attempts to reference absolute /etc/hosts
        depends_on:
          - /etc/hosts
        ---
        # Absolute Ref Concept
        """).strip(),
        encoding="utf-8",
    )

    validator = OKFValidator(repo_root=tmp_path)
    report = validator.validate_knowledge_base(okf_dir)

    assert not report.valid
    assert any(e.rule_id == "LNK-001" for e in report.errors)


# ==============================================================================
# Regression 3: Datetime & Date Objects in Freshness & Knowledge Graph Exporters
# ==============================================================================


def test_regression_freshness_auditor_with_datetime_and_date_instances(tmp_path: Path):
    """Verify FreshnessAuditor handles datetime and date object instances
    without TypeError."""
    now = datetime.now(UTC)
    stale_past = now - timedelta(days=30)
    expiring_soon_date = (now + timedelta(days=5)).date()

    stale_node = GraphNode(
        id="okf/stale.md",
        label="Stale Concept",
        concept_type="Architecture",
        file_type=NodeType.OKF_CONCEPT,
        domain="architectures",
        source_file="okf/stale.md",
        timestamp=now - timedelta(days=100),
        stale_after=stale_past,  # datetime object
    )

    expiring_node = GraphNode(
        id="okf/expiring.md",
        label="Expiring Concept",
        concept_type="Architecture",
        file_type=NodeType.OKF_CONCEPT,
        domain="architectures",
        source_file="okf/expiring.md",
        timestamp=(now - timedelta(days=10)).date(),  # date object
        stale_after=expiring_soon_date,  # date object
    )

    kg = KnowledgeGraph(
        graph=KnowledgeGraphMetadata(
            name="test-graph",
            extracted_at=now.isoformat(),
            root_path="okf",
            node_count=2,
        ),
        nodes=[stale_node, expiring_node],
        edges=[],
    )

    auditor = FreshnessAuditor(workspace_root=tmp_path, warn_days=14)
    report = auditor.audit(kg, as_of=now)

    assert not report.is_fresh
    assert report.stale_count == 1
    assert report.expiring_soon_count == 1

    reasons = {item.reason for item in report.items}
    assert "HARD_EXPIRED" in reasons
    assert "EXPIRING_SOON" in reasons


def test_regression_graph_exporters_with_datetime_and_date_instances(tmp_path: Path):
    """Verify export_graphml, export_json, and export_jsonl handle datetime/date."""
    now = datetime.now(UTC)
    target_date = (now + timedelta(days=10)).date()

    node = GraphNode(
        id="okf/test_export.md",
        label="Export Test",
        concept_type="Architecture",
        file_type=NodeType.OKF_CONCEPT,
        domain="architectures",
        source_file="okf/test_export.md",
        timestamp=now,
        stale_after=target_date,
    )

    builder = KnowledgeGraphBuilder(workspace_root=tmp_path)
    builder._nodes[node.id] = node

    # 1. GraphML export
    graphml_path = tmp_path / "output.graphml"
    xml_str = builder.export_graphml(graphml_path)
    assert graphml_path.exists()
    assert "<graphml" in xml_str
    assert node.id in xml_str

    # 2. JSON export
    json_path = tmp_path / "output.json"
    json_str = builder.export_json(json_path)
    assert json_path.exists()
    assert '"Export Test"' in json_str

    # 3. JSONL export
    jsonl_path = tmp_path / "output.jsonl"
    builder.export_jsonl(jsonl_path)
    assert jsonl_path.exists()
    lines = jsonl_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2  # header + 1 node


# ==============================================================================
# Regression 4: Heading Slugification with Markdown Links & Images
# ==============================================================================


@pytest.mark.parametrize(
    "heading_raw,expected_slug",
    [
        ("Read [The Guide](guide.md) Today", "read-the-guide-today"),
        ("See [RFC 2119](https://ietf.org/rfc/rfc2119.txt)", "see-rfc-2119"),
        ("[Architecture Overview](../arch.md)", "architecture-overview"),
        ("Check [Reference][ref-1]", "check-reference"),
        ("![Logo](logo.png) Component Architecture", "logo-component-architecture"),
        ("Complex [Link A](a.md) and [Link B](b.md)", "complex-link-a-and-link-b"),
    ],
)
def test_regression_slugify_heading_with_markdown_links(
    heading_raw: str, expected_slug: str
):
    """Verify slugify_heading strips link destinations and preserves link text."""
    assert slugify_heading(heading_raw) == expected_slug


def test_regression_heading_link_slug_anchor_validation(tmp_path: Path):
    """Verify inline link anchor resolution against heading with markdown link."""
    okf_dir = tmp_path / "okf"
    okf_dir.mkdir(parents=True)

    manual_file = okf_dir / "manual.md"
    manual_file.write_text(
        textwrap.dedent("""
        ---
        type: concept
        title: Manual
        description: Manual concept
        ---
        # Manual
        """).strip(),
        encoding="utf-8",
    )

    target_file = okf_dir / "target.md"
    target_file.write_text(
        textwrap.dedent("""
        ---
        type: concept
        title: Target
        description: Target concept
        depends_on:
          - okf/manual.md
        ---
        # Target

        ## Read [The Manual](manual.md) Section
        """).strip(),
        encoding="utf-8",
    )

    source_file = okf_dir / "source.md"
    source_file.write_text(
        textwrap.dedent("""
        ---
        type: concept
        title: Source
        description: Source concept
        depends_on:
          - okf/target.md
        ---
        # Source

        Refer to [Manual Anchor](okf/target.md#read-the-manual-section).
        """).strip(),
        encoding="utf-8",
    )

    validator = OKFValidator(repo_root=tmp_path)
    report = validator.validate_knowledge_base(okf_dir)

    assert report.valid
    assert len(report.errors) == 0
    assert len(report.warnings) == 0


# ==============================================================================
# Regression 5: Parser AST Type Annotations & Safety
# ==============================================================================


def test_regression_parser_link_type_safety():
    """Verify parse_markdown_ast returns string types for all InlineLink attributes."""
    body = textwrap.dedent("""
    # Header

    Link to [Example](https://example.com) and [Relative](rel.md#sec).
    """).strip()

    headings, links = parse_markdown_ast(body)
    assert len(links) == 2
    for link in links:
        assert isinstance(link.text, str)
        assert isinstance(link.raw_target, str)
        assert link.target_path is None or isinstance(link.target_path, str)
        assert link.target_anchor is None or isinstance(link.target_anchor, str)
        assert isinstance(link.line, int)
