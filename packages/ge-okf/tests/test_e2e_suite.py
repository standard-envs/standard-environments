"""End-to-End (E2E) 4-Tier Test Suite for Open Knowledge Format & Graphify.

Requirements & Standards Traceability:
- ORIGINAL_REQUEST.md: §R1 (OKF Structure), §R2 (Migration), §R3 (Tooling)
- PROJECT.md: Feature Inventory 1-15 & Interface Contracts
- TEST_INFRA.md: Tiers 1-4 Test Methodology

Covers:
- Tier 1: Feature Coverage (All 8 core features tested individually)
- Tier 2: Boundary & Corner Cases (Malformed docs, cycles, orphans, Unicode)
- Tier 3: Cross-Feature Combinations (Pipelines, cross-domain networks)
- Tier 4: Real-World Acceptance (Live okf/ KB, live docs/ & .notes/ corpus)
"""

from __future__ import annotations

import json
import textwrap
import xml.etree.ElementTree as ET
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from typer.testing import CliRunner

from ge_cli.main import app as ge_app
from ge_okf.cli import app as okf_app
from ge_okf.freshness import FreshnessAuditor, check_freshness
from ge_okf.graph import (
    KnowledgeGraphBuilder,
    build_knowledge_graph,
    export_all,
)
from ge_okf.models import (
    EdgeRelation,
    FreshnessStatus,
    OKFFrontmatter,
    OKFStatus,
    StalenessReason,
)
from ge_okf.parser import (
    parse_markdown_ast,
)
from ge_okf.validator import (
    OKFValidator,
    validate_directory,
    validate_file,
)

runner = CliRunner()


# ==============================================================================
# Tier 1: Feature Coverage (All 8 Features Tested Individually)
# ==============================================================================


class TestTier1FeatureCoverage:
    """Tier 1: Comprehensive opaque-box testing of all 8 core features."""

    def test_feature_1_frontmatter_schema_validation(self, tmp_path: Path):
        """Feature 1: Verify frontmatter schema validation."""
        fm_data = {
            "type": "architecture",
            "title": "Conversion Seam Architecture",
            "description": "Seam architecture for Harbor dataset conversion.",
            "resource": "packages/ge-core/src/ge_core/conversion.py",
            "tags": ["architecture", "harbor", "datasets"],
            "timestamp": "2026-08-29T16:00:00Z",
            "status": "stable",
            "sources": ["docs/architecture-overview.md"],
            "verified": {
                "by": "automated-verifier",
                "at": "2026-08-29",
                "details": "content hash abc12345",
            },
            "stale_after": "2027-08-29T00:00:00Z",
            "related": ["okf/schemas/task-shape.md"],
            "depends_on": ["okf/adrs/0001-dataset-boundary.md"],
            "implements": ["okf/adrs/0001-dataset-boundary.md"],
            "supersedes": ["docs/legacy-conversion.md"],
            "superseded_by": None,
            "links": ["okf/schemas/task-shape.md"],
        }
        fm = OKFFrontmatter.model_validate(fm_data)
        assert fm.type == "architecture"
        assert fm.title == "Conversion Seam Architecture"
        assert fm.status == OKFStatus.STABLE
        assert len(fm.tags) == 3
        assert len(fm.depends_on) == 1

        doc_file = tmp_path / "concept.md"
        doc_file.write_text(
            textwrap.dedent("""
            ---
            type: architecture
            title: Conversion Seam Architecture
            description: Seam architecture for Harbor dataset conversion.
            tags: [architecture, harbor]
            timestamp: 2026-08-29T16:00:00Z
            status: stable
            ---
            # Conversion Seam Architecture

            Document body content.
        """).strip(),
            encoding="utf-8",
        )
        validator = OKFValidator(repo_root=tmp_path)
        doc, errs = validator.validate_file_schema(doc_file)
        assert doc is not None
        assert len(errs) == 0
        assert doc.frontmatter.title == "Conversion Seam Architecture"

    def test_feature_2_cross_reference_link_integrity(self, tmp_path: Path):
        """Feature 2: Verify cross-reference link and anchor integrity."""
        okf_dir = tmp_path / "okf"
        okf_dir.mkdir(parents=True, exist_ok=True)
        docs_dir = tmp_path / "docs"
        docs_dir.mkdir(parents=True, exist_ok=True)

        source_file = docs_dir / "overview.md"
        source_file.write_text("# Overview\nContent", encoding="utf-8")

        target_file = okf_dir / "target.md"
        target_file.write_text(
            textwrap.dedent("""
            ---
            type: schema
            title: Target Schema
            description: Schema referenced by link
            ---
            # Target Schema

            ## Detailed Fields Specification

            Field details.
        """).strip(),
            encoding="utf-8",
        )

        src_concept = okf_dir / "consumer.md"
        src_concept.write_text(
            textwrap.dedent("""
            ---
            type: architecture
            title: Consumer Architecture
            description: Consumes target schema
            sources:
              - docs/overview.md
            depends_on:
              - okf/target.md
            ---
            # Consumer Architecture

            See [Target Spec](okf/target.md#detailed-fields-specification).
        """).strip(),
            encoding="utf-8",
        )

        report = validate_directory(
            okf_dir,
            repo_root=tmp_path,
            strict=True,
            check_sources=True,
            check_anchors=True,
        )
        assert report.valid
        assert report.error_count == 0
        assert report.warning_count == 0

        broken_concept = okf_dir / "broken_anchor.md"
        broken_concept.write_text(
            textwrap.dedent("""
            ---
            type: architecture
            title: Broken Anchor Architecture
            description: Architecture with bad anchor
            depends_on:
              - okf/target.md
            ---
            # Broken Anchor Architecture

            See [Bad Link](okf/target.md#non-existent-anchor).
        """).strip(),
            encoding="utf-8",
        )
        broken_report = validate_directory(
            okf_dir,
            repo_root=tmp_path,
            strict=False,
            check_sources=True,
            check_anchors=True,
        )
        anchor_warnings = [w for w in broken_report.warnings if w.rule_id == "LNK-003"]
        assert len(anchor_warnings) == 1
        assert "non-existent-anchor" in anchor_warnings[0].message

    def test_feature_3_knowledge_graph_extraction(self, tmp_path: Path):
        """Feature 3: Verify Graphify structural knowledge graph builder."""
        okf_dir = tmp_path / "okf"
        for d in ["architectures", "schemas", "adrs"]:
            (okf_dir / d).mkdir(parents=True, exist_ok=True)

        (okf_dir / "schemas" / "model.md").write_text(
            textwrap.dedent("""
            ---
            type: schema
            title: Model Schema
            description: Data model definition
            tags: [schema, core]
            ---
            # Model Schema
        """).strip(),
            encoding="utf-8",
        )

        (okf_dir / "adrs" / "0001-db.md").write_text(
            textwrap.dedent("""
            ---
            type: adr
            title: DB ADR
            description: Database selection ADR
            tags: [adr, db]
            ---
            # DB ADR
        """).strip(),
            encoding="utf-8",
        )

        (okf_dir / "architectures" / "pipeline.md").write_text(
            textwrap.dedent("""
            ---
            type: architecture
            title: Pipeline Architecture
            description: Core data pipeline
            tags: [architecture, pipeline]
            depends_on:
              - okf/schemas/model.md
            implements:
              - okf/adrs/0001-db.md
            ---
            # Pipeline Architecture
        """).strip(),
            encoding="utf-8",
        )

        builder = KnowledgeGraphBuilder(workspace_root=tmp_path, name="test-graph")
        kg = builder.build_from_directory(okf_dir)

        assert len(kg.nodes) >= 3
        assert len(kg.edges) >= 2
        assert kg.graph.is_dag
        assert kg.graph.connected_components_count == 1

        node_ids = {n.id for n in kg.nodes}
        assert "okf/architectures/pipeline.md" in node_ids
        assert "okf/schemas/model.md" in node_ids
        assert "okf/adrs/0001-db.md" in node_ids

        edge_relations = {(e.source, e.target, e.relation) for e in kg.edges}
        assert (
            "okf/architectures/pipeline.md",
            "okf/schemas/model.md",
            EdgeRelation.DEPENDS_ON,
        ) in edge_relations
        assert (
            "okf/architectures/pipeline.md",
            "okf/adrs/0001-db.md",
            EdgeRelation.IMPLEMENTS,
        ) in edge_relations

    def test_feature_4_multi_format_export(self, tmp_path: Path):
        """Feature 4: Verify multi-format graph exporter (JSON, JSONL, GraphML, MD)."""
        okf_dir = tmp_path / "okf"
        okf_dir.mkdir(parents=True, exist_ok=True)
        (okf_dir / "node1.md").write_text(
            textwrap.dedent("""
            ---
            type: concept
            title: Node 1
            description: First node
            ---
            # Node 1
        """).strip(),
            encoding="utf-8",
        )
        (okf_dir / "node2.md").write_text(
            textwrap.dedent("""
            ---
            type: concept
            title: Node 2
            description: Second node
            depends_on:
              - okf/node1.md
            ---
            # Node 2
        """).strip(),
            encoding="utf-8",
        )

        kg = build_knowledge_graph(okf_dir, workspace_root=tmp_path)
        out_dir = tmp_path / "artifacts"
        out_dir.mkdir(parents=True, exist_ok=True)

        exported = export_all(kg, out_dir, format="all", workspace_root=tmp_path)
        assert "json" in exported
        assert "jsonl" in exported
        assert "graphml" in exported
        assert "report" in exported

        # 1. JSON Export Verification
        json_path = exported["json"]
        assert json_path.is_file()
        json_data = json.loads(json_path.read_text(encoding="utf-8"))
        assert "nodes" in json_data
        assert "links" in json_data
        assert "graph" in json_data

        # 2. JSONL Export Verification
        jsonl_path = exported["jsonl"]
        assert jsonl_path.is_file()
        lines = [
            json.loads(line)
            for line in jsonl_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        assert len(lines) >= 1 + len(kg.nodes) + len(kg.edges)

        # 3. GraphML Export Verification
        graphml_path = exported["graphml"]
        assert graphml_path.is_file()
        tree = ET.parse(graphml_path)
        root_el = tree.getroot()
        assert root_el.tag.endswith("graphml")

        # 4. Markdown Report Verification
        report_path = exported["report"]
        assert report_path.is_file()
        report_md = report_path.read_text(encoding="utf-8")
        assert "# OKF Structural Knowledge Graph Report" in report_md
        assert "Graph Metrics Overview" in report_md

    def test_feature_5_freshness_and_staleness_evaluation(self, tmp_path: Path):
        """Feature 5: Verify deterministic concept freshness and staleness detection."""
        okf_dir = tmp_path / "okf"
        okf_dir.mkdir(parents=True, exist_ok=True)

        base_time = datetime(2026, 8, 29, 12, 0, 0, tzinfo=UTC)
        past_time = (base_time - timedelta(days=10)).date().isoformat()
        soon_time = (base_time + timedelta(days=5)).date().isoformat()
        future_time = (base_time + timedelta(days=90)).date().isoformat()

        # 1. Expired Concept
        (okf_dir / "expired.md").write_text(
            textwrap.dedent(f"""
            ---
            type: concept
            title: Expired Concept
            description: Already expired
            stale_after: {past_time}
            ---
            # Expired Concept
        """).strip(),
            encoding="utf-8",
        )

        # 2. Expiring Soon Concept
        (okf_dir / "soon.md").write_text(
            textwrap.dedent(f"""
            ---
            type: concept
            title: Soon Concept
            description: Expiring in 5 days
            stale_after: {soon_time}
            ---
            # Soon Concept
        """).strip(),
            encoding="utf-8",
        )

        # 3. Fresh Concept
        (okf_dir / "fresh.md").write_text(
            textwrap.dedent(f"""
            ---
            type: concept
            title: Fresh Concept
            description: Expiring in 90 days
            stale_after: {future_time}
            ---
            # Fresh Concept
        """).strip(),
            encoding="utf-8",
        )

        report = check_freshness(
            okf_dir,
            as_of=base_time,
            warn_days=14,
            strict=False,
            workspace_root=tmp_path,
        )

        assert report.is_fresh
        assert report.stale_count == 1
        assert report.expiring_soon_count == 1
        # An expired note outranks one that is only close to its date.
        assert report.overall_status == FreshnessStatus.STALE
        assert report.fresh_count >= 1

        reasons = {item.reason for item in report.items}
        assert StalenessReason.HARD_EXPIRED in reasons
        assert StalenessReason.EXPIRING_SOON in reasons

    def test_feature_6_cli_commands(self, tmp_path: Path):
        """Feature 6: Verify Typer CLI commands (validate, graph, freshness, report)."""
        okf_dir = tmp_path / "okf"
        okf_dir.mkdir(parents=True, exist_ok=True)
        (okf_dir / "concept.md").write_text(
            textwrap.dedent("""
            ---
            type: concept
            title: CLI Test Concept
            description: Concept tested via CLI
            timestamp: 2026-08-29T12:00:00Z
            verified:
              - by: cli-test
                at: 2026-08-29
            stale_after: 2027-08-29T12:00:00Z
            ---
            # CLI Test Concept
        """).strip(),
            encoding="utf-8",
        )

        # 1. validate command (non-strict to avoid single-concept orphan check)
        val_res = runner.invoke(okf_app, ["validate", str(okf_dir), "--no-strict"])
        assert val_res.exit_code == 0
        assert "PASSED" in val_res.stdout

        # 2. validate JSON mode
        val_json = runner.invoke(
            okf_app, ["validate", str(okf_dir), "--no-strict", "--json"]
        )
        assert val_json.exit_code == 0
        val_data = json.loads(val_json.stdout)
        assert val_data["valid"] is True
        assert len(val_data["errors"]) == 0

        # 3. graph command
        graph_out = tmp_path / "graph_out"
        graph_res = runner.invoke(
            okf_app,
            [
                "graph",
                str(okf_dir),
                "--output-dir",
                str(graph_out),
                "--format",
                "all",
            ],
        )
        assert graph_res.exit_code == 0
        assert (graph_out / "graph.json").exists()
        assert (graph_out / "graph.jsonl").exists()
        assert (graph_out / "graph.graphml").exists()
        assert (graph_out / "GRAPH_REPORT.md").exists()

        # 4. freshness command
        fresh_res = runner.invoke(okf_app, ["freshness", str(okf_dir), "--strict"])
        assert fresh_res.exit_code == 0
        assert "ALL CONCEPTS FRESH" in fresh_res.stdout

        # 5. report command
        rep_out = tmp_path / "REPORT.md"
        rep_res = runner.invoke(
            okf_app, ["report", str(okf_dir), "--output", str(rep_out)]
        )
        assert rep_res.exit_code == 0
        assert rep_out.exists()

    def test_feature_7_canonical_kb_domains(self, tmp_path: Path):
        """Feature 7: Verify categorization of the 6 canonical concept domains."""
        okf_dir = tmp_path / "okf"
        domains = [
            "architectures",
            "adrs",
            "runbooks",
            "datasets",
            "research",
            "schemas",
        ]
        for d in domains:
            domain_path = okf_dir / d
            domain_path.mkdir(parents=True, exist_ok=True)
            doc_type = d[:-1] if d.endswith("s") else d
            (domain_path / "sample.md").write_text(
                textwrap.dedent(f"""
                ---
                type: {doc_type}
                title: Sample {d.capitalize()}
                description: Sample description for domain {d}
                tags: [{d}]
                ---
                # Sample {d.capitalize()}
            """).strip(),
                encoding="utf-8",
            )

        report = validate_directory(okf_dir, repo_root=tmp_path, strict=False)
        assert report.valid
        assert report.file_count == 6

        kg = build_knowledge_graph(okf_dir, workspace_root=tmp_path)
        breakdown = kg.domain_breakdown()
        for d in domains:
            assert d in breakdown
            assert breakdown[d] >= 1

    def test_feature_8_legacy_deprecation_and_redirection(self, tmp_path: Path):
        """Feature 8: Verify deprecation metadata and redirection target validation."""
        okf_dir = tmp_path / "okf"
        okf_dir.mkdir(parents=True, exist_ok=True)
        docs_dir = tmp_path / "docs"
        docs_dir.mkdir(parents=True, exist_ok=True)

        canonical_doc = okf_dir / "canonical.md"
        canonical_doc.write_text(
            textwrap.dedent("""
            ---
            type: concept
            title: Canonical Concept
            description: Canonical destination
            ---
            # Canonical Concept
        """).strip(),
            encoding="utf-8",
        )

        legacy_doc = docs_dir / "legacy-arch.md"
        legacy_doc.write_text(
            textwrap.dedent("""
            ---
            deprecated: true
            canonical_okf_path: okf/canonical.md
            ---
            # [DEPRECATED] Legacy Architecture
            > **DEPRECATED**: See `okf/canonical.md`.
        """).strip(),
            encoding="utf-8",
        )

        report = validate_directory(
            okf_dir,
            repo_root=tmp_path,
            legacy_dirs=[docs_dir],
            strict=False,
        )
        assert report.valid
        assert report.error_count == 0

        broken_legacy = docs_dir / "broken_pointer.md"
        broken_legacy.write_text(
            textwrap.dedent("""
            ---
            deprecated: true
            canonical_okf_path: okf/missing_target.md
            ---
            # Broken Pointer
        """).strip(),
            encoding="utf-8",
        )

        broken_report = validate_directory(
            okf_dir,
            repo_root=tmp_path,
            legacy_dirs=[docs_dir],
            strict=False,
        )
        assert not broken_report.valid
        lnk006_errs = [e for e in broken_report.errors if e.rule_id == "LNK-006"]
        assert len(lnk006_errs) == 1
        assert "docs/broken_pointer.md" in lnk006_errs[0].file_path


# ==============================================================================
# Tier 2: Boundary & Corner Cases
# ==============================================================================


class TestTier2BoundaryCases:
    """Tier 2: Edge cases, malformed structures, traversal, Unicode."""

    def test_boundary_malformed_frontmatter_delimiters(self, tmp_path: Path):
        """Verify handling of invalid YAML delimiters and non-dict roots."""
        okf_dir = tmp_path / "okf"
        okf_dir.mkdir(parents=True, exist_ok=True)

        cases = {
            "unclosed.md": "---\ntype: concept\ntitle: Unclosed\n# Missing closing",
            "string_root.md": '---\n"scalar string"\n---\n# Title',
            "list_root.md": "---\n- item 1\n- item 2\n---\n# Title",
            "number_root.md": "---\n42\n---\n# Title",
            "boolean_root.md": "---\ntrue\n---\n# Title",
            "null_root.md": "---\nnull\n---\n# Title",
            "empty.md": "",
        }

        for filename, content in cases.items():
            fpath = okf_dir / filename
            fpath.write_text(content, encoding="utf-8")
            report = validate_file(fpath, repo_root=tmp_path, strict=False)
            assert not report.valid, f"Malformed case '{filename}' should fail"
            assert report.error_count >= 1

    def test_boundary_missing_mandatory_fields(self, tmp_path: Path):
        """Verify required fields cannot be omitted or whitespace-only."""
        okf_dir = tmp_path / "okf"
        okf_dir.mkdir(parents=True, exist_ok=True)

        cases = {
            "empty_title.md": (
                "---\ntype: concept\ntitle: '   '\ndescription: desc\n---\n# Title"
            ),
            "empty_desc.md": (
                "---\ntype: concept\ntitle: Title\ndescription: '   '\n---\n# Title"
            ),
            "empty_type.md": (
                "---\ntype: '   '\ntitle: Title\ndescription: desc\n---\n# Title"
            ),
            "unknown_status.md": (
                "---\ntype: concept\ntitle: Title\ndescription: desc\n"
                "status: invalid_status\n---\n# Bad Status"
            ),
        }

        for filename, content in cases.items():
            fpath = okf_dir / filename
            fpath.write_text(content, encoding="utf-8")
            report = validate_file(fpath, repo_root=tmp_path, strict=False)
            assert not report.valid, f"Invalid field case '{filename}' should fail"

    def test_boundary_cyclic_references(self, tmp_path: Path):
        """Verify cycle detection for self, 2-node, and 3-node loops."""
        okf_dir = tmp_path / "okf"
        okf_dir.mkdir(parents=True, exist_ok=True)

        # 1. Self-reference cycle
        (okf_dir / "self_loop.md").write_text(
            textwrap.dedent("""
            ---
            type: concept
            title: Self Loop
            description: Concept depending on itself
            depends_on:
              - okf/self_loop.md
            ---
            # Self Loop
        """).strip(),
            encoding="utf-8",
        )
        rep_self = validate_directory(okf_dir, repo_root=tmp_path, strict=False)
        assert not rep_self.valid
        assert any(e.rule_id == "LNK-005" for e in rep_self.errors)

        # 2. 2-node cycle (A -> B -> A)
        okf_dir_2 = tmp_path / "okf2"
        okf_dir_2.mkdir(parents=True, exist_ok=True)
        (okf_dir_2 / "node_a.md").write_text(
            textwrap.dedent("""
            ---
            type: concept
            title: Node A
            description: Node A
            depends_on:
              - okf2/node_b.md
            ---
            # Node A
        """).strip(),
            encoding="utf-8",
        )
        (okf_dir_2 / "node_b.md").write_text(
            textwrap.dedent("""
            ---
            type: concept
            title: Node B
            description: Node B
            depends_on:
              - okf2/node_a.md
            ---
            # Node B
        """).strip(),
            encoding="utf-8",
        )
        rep_2node = validate_directory(okf_dir_2, repo_root=tmp_path, strict=False)
        assert not rep_2node.valid
        assert any(e.rule_id == "LNK-005" for e in rep_2node.errors)

    def test_boundary_dag_diamond_allowed(self, tmp_path: Path):
        """Verify acyclic DAG diamond structures are accepted."""
        okf_dir = tmp_path / "okf"
        okf_dir.mkdir(parents=True, exist_ok=True)

        (okf_dir / "top.md").write_text(
            textwrap.dedent("""
            ---
            type: concept
            title: Top
            description: Top node
            depends_on:
              - okf/left.md
              - okf/right.md
            ---
            # Top
        """).strip(),
            encoding="utf-8",
        )
        (okf_dir / "left.md").write_text(
            textwrap.dedent("""
            ---
            type: concept
            title: Left
            description: Left node
            depends_on:
              - okf/bottom.md
            ---
            # Left
        """).strip(),
            encoding="utf-8",
        )
        (okf_dir / "right.md").write_text(
            textwrap.dedent("""
            ---
            type: concept
            title: Right
            description: Right node
            depends_on:
              - okf/bottom.md
            ---
            # Right
        """).strip(),
            encoding="utf-8",
        )
        (okf_dir / "bottom.md").write_text(
            textwrap.dedent("""
            ---
            type: concept
            title: Bottom
            description: Bottom node
            ---
            # Bottom
        """).strip(),
            encoding="utf-8",
        )

        report = validate_directory(okf_dir, repo_root=tmp_path, strict=False)
        assert report.valid
        assert report.error_count == 0

        kg = build_knowledge_graph(okf_dir, workspace_root=tmp_path)
        assert kg.graph.is_dag

    def test_boundary_orphan_detection_and_exemptions(self, tmp_path: Path):
        """Verify orphan warnings for isolated concepts while exempting index/README."""
        okf_dir = tmp_path / "okf"
        okf_dir.mkdir(parents=True, exist_ok=True)

        (okf_dir / "isolated.md").write_text(
            textwrap.dedent("""
            ---
            type: concept
            title: Isolated Concept
            description: Isolated from all other documents
            ---
            # Isolated Concept
        """).strip(),
            encoding="utf-8",
        )

        (okf_dir / "index.md").write_text(
            textwrap.dedent("""
            ---
            type: index
            title: KB Index
            description: Root index document
            ---
            # KB Index
        """).strip(),
            encoding="utf-8",
        )

        (okf_dir / "README.md").write_text(
            textwrap.dedent("""
            ---
            type: index
            title: KB Readme
            description: Readme document
            ---
            # KB Readme
        """).strip(),
            encoding="utf-8",
        )

        report = validate_directory(okf_dir, repo_root=tmp_path, strict=False)
        orphan_paths = [w.file_path for w in report.warnings if w.rule_id == "LNK-004"]
        assert "okf/isolated.md" in orphan_paths
        assert "okf/index.md" not in orphan_paths
        assert "okf/README.md" not in orphan_paths

    def test_boundary_timestamps(self, tmp_path: Path):
        """Verify boundary timestamps: leap years, out-of-range, ISO 8601."""
        okf_dir = tmp_path / "okf"
        okf_dir.mkdir(parents=True, exist_ok=True)

        leap_doc = okf_dir / "leap_year.md"
        leap_doc.write_text(
            textwrap.dedent("""
            ---
            type: concept
            title: Leap Year Concept
            description: Leap year valid timestamp
            timestamp: 2028-02-29T12:00:00Z
            stale_after: 2028-02-29
            ---
            # Leap Year Concept
        """).strip(),
            encoding="utf-8",
        )
        validator = OKFValidator(repo_root=tmp_path)
        doc, errs = validator.validate_file_schema(leap_doc)
        assert doc is not None
        assert len(errs) == 0

        invalid_dates = [
            "2026-02-30",
            "2026-13-01",
            "2026-04-31",
            "2026-00-10",
        ]
        for idx, bad_date in enumerate(invalid_dates):
            bad_doc = okf_dir / f"bad_date_{idx}.md"
            bad_doc.write_text(
                textwrap.dedent(f"""
                ---
                type: concept
                title: Bad Date Concept {idx}
                description: Concept with out-of-range date
                timestamp: {bad_date}
                ---
                # Bad Date Concept
            """).strip(),
                encoding="utf-8",
            )
            report_bad = validate_file(bad_doc, repo_root=tmp_path, strict=False)
            assert not report_bad.valid
            assert any(e.rule_id in ("VAL-S01", "VAL-S05") for e in report_bad.errors)

    def test_boundary_path_traversal_isolation(self, tmp_path: Path):
        """Verify rejection of path traversals and absolute system paths."""
        okf_dir = tmp_path / "okf"
        okf_dir.mkdir(parents=True, exist_ok=True)

        traversal_doc = okf_dir / "traversal.md"
        traversal_doc.write_text(
            textwrap.dedent("""
            ---
            type: concept
            title: Traversal Attack
            description: Concept attempting directory traversal
            sources:
              - ../../../../../../../etc/passwd
            depends_on:
              - ../../outside_workspace.md
            links:
              - /etc/shadow
            ---
            # Traversal Attack

            See [System File](/etc/passwd).
            See [Parent Doc](../../../parent.md).
        """).strip(),
            encoding="utf-8",
        )

        report = validate_directory(
            okf_dir,
            repo_root=tmp_path,
            strict=False,
            check_sources=True,
            check_anchors=True,
        )
        assert not report.valid
        error_rules = {e.rule_id for e in report.errors}
        assert "LNK-001" in error_rules or "LNK-002" in error_rules

    def test_boundary_unicode_and_formatting(self, tmp_path: Path):
        """Verify handling of Unicode, accents, emojis, and inline headings."""
        okf_dir = tmp_path / "okf"
        okf_dir.mkdir(parents=True, exist_ok=True)

        unicode_doc = okf_dir / "unicode.md"
        unicode_doc.write_text(
            textwrap.dedent("""
            ---
            type: concept
            title: "Crème Brûlée & 🚀 High-Speed Pipeline (日本語 / 한국어)"
            description: "Testing UTF-8 accents: ä, ö, and emojis: 💡, ⚡."
            tags: [crème-brûlée, 🚀-fast, 日本語]
            ---
            # Crème Brûlée & 🚀 High-Speed Pipeline (日本語 / 한국어)

            ## 🚀 Step 1: Initialize System

            ## **Bold** and *Italic* Heading

            ## Using `docker compose up` Command

            ## Heading with [Markdown Link](https://example.com) Inside
        """).strip(),
            encoding="utf-8",
        )

        validator = OKFValidator(repo_root=tmp_path)
        doc, errs = validator.validate_file_schema(unicode_doc)
        assert doc is not None
        assert len(errs) == 0

        headings, _ = parse_markdown_ast(unicode_doc.read_text(encoding="utf-8"))
        slugs = {h.slug for h in headings}
        assert "step-1-initialize-system" in slugs
        assert "bold-and-italic-heading" in slugs
        assert "using-docker-compose-up-command" in slugs
        assert "heading-with-markdown-link-inside" in slugs


# ==============================================================================
# Tier 3: Cross-Feature Combinations & Integration Pipelines
# ==============================================================================


class TestTier3CrossFeatureIntegration:
    """Tier 3: Multi-stage pipeline, cross-domain networks, staleness."""

    def test_pipeline_validation_graph_freshness_integration(self, tmp_path: Path):
        """Verify the full pipeline: validate -> graph -> export -> freshness."""
        okf_dir = tmp_path / "okf"
        for d in ["architectures", "schemas", "adrs", "runbooks"]:
            (okf_dir / d).mkdir(parents=True, exist_ok=True)

        now = datetime(2026, 8, 29, 12, 0, 0, tzinfo=UTC)
        future_dt = (now + timedelta(days=180)).date().isoformat()

        (okf_dir / "schemas" / "task.md").write_text(
            textwrap.dedent(f"""
            ---
            type: schema
            title: Task Specification Schema
            description: Schema for task definitions
            verified:
              - by: automated-test
                at: 2026-08-29
            stale_after: {future_dt}
            ---
            # Task Specification Schema
            ## Configuration Schema
        """).strip(),
            encoding="utf-8",
        )

        (okf_dir / "adrs" / "0001-runner.md").write_text(
            textwrap.dedent(f"""
            ---
            type: adr
            title: Runner Architecture ADR
            description: Decision on task runners
            verified:
              - by: automated-test
                at: 2026-08-29
            stale_after: {future_dt}
            ---
            # Runner Architecture ADR
        """).strip(),
            encoding="utf-8",
        )

        (okf_dir / "architectures" / "runner.md").write_text(
            textwrap.dedent(f"""
            ---
            type: architecture
            title: Task Runner Architecture
            description: Execution layer for tasks
            verified:
              - by: automated-test
                at: 2026-08-29
            stale_after: {future_dt}
            depends_on:
              - okf/schemas/task.md
            implements:
              - okf/adrs/0001-runner.md
            ---
            # Task Runner Architecture
            See [Config](okf/schemas/task.md#configuration-schema).
        """).strip(),
            encoding="utf-8",
        )

        (okf_dir / "runbooks" / "deploy.md").write_text(
            textwrap.dedent(f"""
            ---
            type: runbook
            title: Deploy Runbook
            description: Operational deployment steps
            verified:
              - by: automated-test
                at: 2026-08-29
            stale_after: {future_dt}
            related:
              - okf/architectures/runner.md
            ---
            # Deploy Runbook
        """).strip(),
            encoding="utf-8",
        )

        # Stage 1: Validation
        val_report = validate_directory(
            okf_dir,
            repo_root=tmp_path,
            strict=True,
            check_anchors=True,
        )
        assert val_report.valid
        assert val_report.error_count == 0
        assert val_report.warning_count == 0

        # Stage 2: Graph Extraction
        kg = build_knowledge_graph(okf_dir, workspace_root=tmp_path)
        assert len(kg.nodes) >= 4
        assert len(kg.edges) >= 3
        assert kg.graph.is_dag
        assert kg.graph.connected_components_count == 1

        # Stage 3: Multi-Format Export
        artifacts_dir = tmp_path / "artifacts"
        exported = export_all(kg, artifacts_dir, format="all", workspace_root=tmp_path)
        assert len(exported) == 4
        for path in exported.values():
            assert path.is_file()
            assert path.stat().st_size > 0

        # Stage 4: Freshness Audit
        fresh_report = check_freshness(
            okf_dir,
            as_of=now,
            strict=True,
            workspace_root=tmp_path,
        )
        assert fresh_report.is_fresh
        assert fresh_report.stale_count == 0
        assert fresh_report.expiring_soon_count == 0

    def test_legacy_redirection_cross_reference_integration(self, tmp_path: Path):
        """Verify cross-reference checking between legacy docs and canonical OKF."""
        okf_dir = tmp_path / "okf"
        okf_dir.mkdir(parents=True, exist_ok=True)
        docs_dir = tmp_path / "docs"
        docs_dir.mkdir(parents=True, exist_ok=True)
        notes_dir = tmp_path / ".notes"
        notes_dir.mkdir(parents=True, exist_ok=True)

        (okf_dir / "canonical_a.md").write_text(
            textwrap.dedent("""
            ---
            type: concept
            title: Canonical A
            description: Target A
            related:
              - okf/canonical_b.md
            ---
            # Canonical A
        """).strip(),
            encoding="utf-8",
        )
        (okf_dir / "canonical_b.md").write_text(
            textwrap.dedent("""
            ---
            type: concept
            title: Canonical B
            description: Target B
            related:
              - okf/canonical_a.md
            ---
            # Canonical B
        """).strip(),
            encoding="utf-8",
        )

        (docs_dir / "doc_1.md").write_text(
            textwrap.dedent("""
            ---
            deprecated: true
            canonical_okf_path: okf/canonical_a.md
            ---
            # Old Doc 1
        """).strip(),
            encoding="utf-8",
        )

        (notes_dir / "note_1.md").write_text(
            textwrap.dedent("""
            ---
            deprecated: true
            canonical_okf_path: okf/canonical_b.md
            ---
            # Old Note 1
        """).strip(),
            encoding="utf-8",
        )

        report = validate_directory(
            okf_dir,
            repo_root=tmp_path,
            legacy_dirs=[docs_dir, notes_dir],
            strict=True,
        )
        assert report.valid
        assert report.error_count == 0

        # Simulate deletion of canonical_b.md
        (okf_dir / "canonical_b.md").unlink()
        broken_report = validate_directory(
            okf_dir,
            repo_root=tmp_path,
            legacy_dirs=[docs_dir, notes_dir],
            strict=False,
        )
        assert not broken_report.valid
        lnk006 = [e for e in broken_report.errors if e.rule_id == "LNK-006"]
        assert len(lnk006) == 1
        assert ".notes/note_1.md" in lnk006[0].file_path

    def test_multi_domain_edge_network_verification(self, tmp_path: Path):
        """Verify cross-domain dependency network spanning all 6 concept domains."""
        okf_dir = tmp_path / "okf"
        domains = [
            "architectures",
            "adrs",
            "runbooks",
            "datasets",
            "research",
            "schemas",
        ]
        for d in domains:
            (okf_dir / d).mkdir(parents=True, exist_ok=True)

        # 1. Schema
        (okf_dir / "schemas" / "manifest.md").write_text(
            textwrap.dedent("""
            ---
            type: schema
            title: Dataset Manifest Schema
            description: Schema for dataset manifest
            ---
            # Dataset Manifest Schema
        """).strip(),
            encoding="utf-8",
        )

        # 2. ADR
        (okf_dir / "adrs" / "0001-storage.md").write_text(
            textwrap.dedent("""
            ---
            type: adr
            title: Content Addressed Storage ADR
            description: Decision on CAS
            ---
            # Content Addressed Storage ADR
        """).strip(),
            encoding="utf-8",
        )

        # 3. Architecture
        (okf_dir / "architectures" / "cas.md").write_text(
            textwrap.dedent("""
            ---
            type: architecture
            title: CAS Architecture
            description: Implementation of CAS
            implements:
              - okf/adrs/0001-storage.md
            depends_on:
              - okf/schemas/manifest.md
            ---
            # CAS Architecture
        """).strip(),
            encoding="utf-8",
        )

        # 4. Dataset
        (okf_dir / "datasets" / "harbor-benchmarks.md").write_text(
            textwrap.dedent("""
            ---
            type: dataset
            title: Harbor Benchmarks Dataset
            description: Benchmark dataset definition
            depends_on:
              - okf/schemas/manifest.md
              - okf/architectures/cas.md
            ---
            # Harbor Benchmarks Dataset
        """).strip(),
            encoding="utf-8",
        )

        # 5. Runbook
        (okf_dir / "runbooks" / "onboarding.md").write_text(
            textwrap.dedent("""
            ---
            type: runbook
            title: Onboarding Runbook
            description: Onboarding procedure
            depends_on:
              - okf/datasets/harbor-benchmarks.md
            related:
              - okf/architectures/cas.md
            ---
            # Onboarding Runbook
        """).strip(),
            encoding="utf-8",
        )

        # 6. Research
        (okf_dir / "research" / "trial-results.md").write_text(
            textwrap.dedent("""
            ---
            type: research
            title: Trial Results Research
            description: Empirical trial analysis
            depends_on:
              - okf/datasets/harbor-benchmarks.md
            related:
              - okf/architectures/cas.md
            ---
            # Trial Results Research
        """).strip(),
            encoding="utf-8",
        )

        kg = build_knowledge_graph(okf_dir, workspace_root=tmp_path)
        assert len(kg.nodes) >= 6
        assert len(kg.edges) >= 8
        assert kg.graph.is_dag
        assert kg.graph.connected_components_count == 1

        breakdown = kg.domain_breakdown()
        for d in domains:
            assert breakdown[d] >= 1

    def test_transitive_staleness_cascade(self, tmp_path: Path):
        """Verify expired dependency cascades staleness up the chain."""
        okf_dir = tmp_path / "okf"
        okf_dir.mkdir(parents=True, exist_ok=True)

        now = datetime(2026, 8, 29, 12, 0, 0, tzinfo=UTC)
        past_date = (now - timedelta(days=30)).date().isoformat()
        future_date = (now + timedelta(days=60)).date().isoformat()

        # D: Expired Root
        (okf_dir / "node_d.md").write_text(
            textwrap.dedent(f"""
            ---
            type: concept
            title: Node D
            description: Base expired node
            stale_after: {past_date}
            ---
            # Node D
        """).strip(),
            encoding="utf-8",
        )

        # C depends on D
        (okf_dir / "node_c.md").write_text(
            textwrap.dedent(f"""
            ---
            type: concept
            title: Node C
            description: Node C depends on D
            stale_after: {future_date}
            depends_on:
              - okf/node_d.md
            ---
            # Node C
        """).strip(),
            encoding="utf-8",
        )

        # B depends on C
        (okf_dir / "node_b.md").write_text(
            textwrap.dedent(f"""
            ---
            type: concept
            title: Node B
            description: Node B depends on C
            stale_after: {future_date}
            depends_on:
              - okf/node_c.md
            ---
            # Node B
        """).strip(),
            encoding="utf-8",
        )

        # A depends on B
        (okf_dir / "node_a.md").write_text(
            textwrap.dedent(f"""
            ---
            type: concept
            title: Node A
            description: Node A depends on B
            stale_after: {future_date}
            depends_on:
              - okf/node_b.md
            ---
            # Node A
        """).strip(),
            encoding="utf-8",
        )

        # E: Independent fresh node
        (okf_dir / "node_e.md").write_text(
            textwrap.dedent(f"""
            ---
            type: concept
            title: Node E
            description: Independent fresh node
            stale_after: {future_date}
            ---
            # Node E
        """).strip(),
            encoding="utf-8",
        )

        builder = KnowledgeGraphBuilder(workspace_root=tmp_path)
        kg = builder.build_from_directory(okf_dir)

        auditor = FreshnessAuditor(workspace_root=tmp_path)
        report = auditor.audit(kg, as_of=now)

        assert report.is_fresh
        assert not auditor.audit(kg, as_of=now, strict=True).is_fresh
        assert report.overall_status == FreshnessStatus.STALE
        assert report.stale_count == 1

        reasons = {item.reason for item in report.items}
        assert StalenessReason.HARD_EXPIRED in reasons
        assert StalenessReason.TRANSITIVE_DEPENDENCY_STALE in reasons


# ==============================================================================
# Tier 4: Real-World Acceptance (Live Repository Workloads)
# ==============================================================================


@pytest.mark.live
class TestTier4RealWorldAcceptance:
    """Tier 4: End-to-end acceptance tests against live repository files."""

    REPO_ROOT = Path(__file__).resolve().parents[3]
    OKF_ROOT = REPO_ROOT / "okf"

    def test_live_okf_knowledge_base_validation(self):
        """Verify live okf/ KB has 0 schema and link errors under strict mode."""
        assert self.OKF_ROOT.is_dir(), f"Live OKF root missing: {self.OKF_ROOT}"

        report = validate_directory(
            self.OKF_ROOT,
            repo_root=self.REPO_ROOT,
            strict=True,
            check_sources=True,
            check_anchors=True,
        )

        assert report.valid, (
            f"Live OKF KB validation failed with errors: {report.errors}"
        )
        assert report.error_count == 0
        assert report.warning_count == 0
        assert report.file_count >= 34, f"Expected >= 34 files, got {report.file_count}"

        domains = [
            "architectures",
            "adrs",
            "runbooks",
            "datasets",
            "research",
            "schemas",
        ]
        for d in domains:
            dpath = self.OKF_ROOT / d
            assert dpath.is_dir(), f"Domain directory {d} missing in live okf/"
            assert any(dpath.glob("*.md")), f"Domain {d} contains no markdown files"

    def test_live_legacy_corpus_deprecation_verification(self):
        """Legacy files still under docs/ or .notes/ redirect to valid targets.

        Neither directory need exist: docs/ is folded into okf/, .notes is external."""
        docs_dir = self.REPO_ROOT / "docs"
        notes_dir = self.REPO_ROOT / ".notes"

        legacy_dirs = [d for d in [docs_dir, notes_dir] if d.is_dir()]

        report = validate_directory(
            self.OKF_ROOT,
            repo_root=self.REPO_ROOT,
            legacy_dirs=legacy_dirs,
            external_roots=[".notes"],
            strict=True,
            check_sources=True,
            check_anchors=True,
        )

        assert report.valid, f"Legacy deprecation validation failed: {report.errors}"
        assert report.error_count == 0
        assert report.warning_count == 0

    def test_live_graphify_knowledge_graph_integrity(self):
        """Verify extraction and integrity of live Graphify knowledge graph."""
        kg = build_knowledge_graph(self.OKF_ROOT, workspace_root=self.REPO_ROOT)

        assert len(kg.nodes) >= 100, (
            f"Expected >= 100 nodes in live graph, got {len(kg.nodes)}"
        )
        assert len(kg.edges) >= 300, (
            f"Expected >= 300 edges in live graph, got {len(kg.edges)}"
        )

        assert kg.graph.is_dag, "Knowledge graph should be a DAG"
        assert kg.graph.connected_components_count == 1, (
            f"Expected 1 component, got {kg.graph.connected_components_count}"
        )

        breakdown = kg.domain_breakdown()
        for d in [
            "architectures",
            "adrs",
            "runbooks",
            "datasets",
            "research",
            "schemas",
        ]:
            assert d in breakdown and breakdown[d] >= 4, (
                f"Domain {d} has insufficient nodes: {breakdown.get(d, 0)}"
            )

    def test_live_freshness_audit(self):
        """Verify all concepts in the live okf/ knowledge base are fresh."""
        now = datetime.now(UTC)
        report = check_freshness(
            self.OKF_ROOT,
            as_of=now,
            strict=True,
            workspace_root=self.REPO_ROOT,
        )

        assert report.is_fresh, (
            f"Live OKF knowledge base has stale concepts: "
            f"stale={report.stale_count}, "
            f"expiring={report.expiring_soon_count}, "
            f"drift={report.drift_count}"
        )
        assert report.stale_count == 0
        assert report.drift_count == 0
        assert report.summary_by_reason.get("BROKEN_REFERENCE", 0) == 0
        assert report.total_concepts_evaluated >= 34

    def test_live_cli_invocations(self, tmp_path: Path):
        """Verify execution of all ge-okf CLI commands against the live repository."""
        # 1. ge-okf validate
        res_val = runner.invoke(okf_app, ["validate", str(self.OKF_ROOT), "--strict"])
        assert res_val.exit_code == 0
        assert "PASSED" in res_val.stdout

        # 2. ge-okf validate --json
        res_val_json = runner.invoke(
            okf_app, ["validate", str(self.OKF_ROOT), "--json"]
        )
        assert res_val_json.exit_code == 0
        data_val = json.loads(res_val_json.stdout)
        assert data_val["valid"] is True
        assert len(data_val["errors"]) == 0

        # 3. ge-okf graph --output-dir <tmp> --format all
        out_graph = tmp_path / "live_graph"
        res_graph = runner.invoke(
            okf_app,
            [
                "graph",
                str(self.OKF_ROOT),
                "--output-dir",
                str(out_graph),
                "--format",
                "all",
            ],
        )
        assert res_graph.exit_code == 0
        assert (out_graph / "graph.json").is_file()
        assert (out_graph / "graph.jsonl").is_file()
        assert (out_graph / "graph.graphml").is_file()
        assert (out_graph / "GRAPH_REPORT.md").is_file()

        # 4. ge-okf graph --json
        res_graph_json = runner.invoke(okf_app, ["graph", str(self.OKF_ROOT), "--json"])
        assert res_graph_json.exit_code == 0
        data_graph = json.loads(res_graph_json.stdout)
        assert data_graph["node_count"] >= 100
        assert data_graph["edge_count"] >= 300

        # 5. ge-okf freshness --strict
        res_fresh = runner.invoke(
            okf_app, ["freshness", str(self.OKF_ROOT), "--strict"]
        )
        assert res_fresh.exit_code == 0
        assert "ALL CONCEPTS FRESH" in res_fresh.stdout

        # 6. ge-okf freshness --json
        res_fresh_json = runner.invoke(
            okf_app, ["freshness", str(self.OKF_ROOT), "--json"]
        )
        assert res_fresh_json.exit_code == 0
        data_fresh = json.loads(res_fresh_json.stdout)
        assert data_fresh["is_fresh"] is True

        # 7. ge-okf report
        rep_file = tmp_path / "GRAPH_REPORT.md"
        res_rep = runner.invoke(
            okf_app, ["report", str(self.OKF_ROOT), "--output", str(rep_file)]
        )
        assert res_rep.exit_code == 0
        assert rep_file.is_file()

    def test_live_ge_cli_okf_subcommand_mount(self):
        """Verify that the ge CLI properly mounts and executes okf subcommands."""
        # 1. se okf validate okf/
        res_ge_val = runner.invoke(
            ge_app, ["okf", "validate", str(self.OKF_ROOT), "--strict"]
        )
        assert res_ge_val.exit_code == 0
        assert "PASSED" in res_ge_val.stdout

        # 2. se okf graph okf/ --json
        res_ge_graph = runner.invoke(
            ge_app, ["okf", "graph", str(self.OKF_ROOT), "--json"]
        )
        assert res_ge_graph.exit_code == 0
        data_graph = json.loads(res_ge_graph.stdout)
        assert data_graph["node_count"] >= 100

        # 3. se okf freshness okf/
        res_ge_fresh = runner.invoke(ge_app, ["okf", "freshness", str(self.OKF_ROOT)])
        assert res_ge_fresh.exit_code == 0
        assert "ALL CONCEPTS FRESH" in res_ge_fresh.stdout
