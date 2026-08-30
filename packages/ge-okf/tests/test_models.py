"""Unit tests for OKF Pydantic data models."""

from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from ge_okf.models import (
    ConfidenceLevel,
    FreshnessReport,
    GeneratedRecord,
    GraphEdge,
    GraphNode,
    KnowledgeGraph,
    KnowledgeGraphMetadata,
    NodeType,
    OKFFrontmatter,
    OKFStatus,
    RelationType,
    SourceRecord,
    StalenessItem,
    StalenessReason,
    TrustTier,
    ValidationErrorItem,
    ValidationReport,
    ValidationSeverity,
    VerificationRecord,
)


def test_okf_frontmatter_valid():
    fm = OKFFrontmatter(
        type="architecture",
        title="Task Store Architecture",
        description="Central storage layer for tasks.",
        resource="packages/ge-core/src/ge_core/models/task.py",
        tags=["task", "harbor"],
        timestamp="2026-08-29T16:00:00Z",
        status=OKFStatus.STABLE,
        sources=["docs/benchmark.md"],
        stale_after="2026-11-29T00:00:00Z",
        related=["okf/schemas/task-shape.md"],
        depends_on=["okf/schemas/task-shape.md"],
        implements=["okf/adrs/0001-dataset.md"],
        supersedes=["docs/old-task.md"],
        superseded_by=None,
        links=["https://example.com"],
    )
    assert fm.type == "architecture"
    assert fm.title == "Task Store Architecture"
    assert fm.status == OKFStatus.STABLE
    assert len(fm.tags) == 2
    assert len(fm.depends_on) == 1


def test_okf_frontmatter_only_requires_type():
    # Missing type
    with pytest.raises(ValidationError):
        OKFFrontmatter(
            title="Title",
            description="Desc",
        )

    fm = OKFFrontmatter(type="Unregistered Domain Type")
    assert fm.type == "Unregistered Domain Type"
    assert fm.title is None
    assert fm.description is None


def test_okf_frontmatter_preserves_open_status_for_profile_validation():
    fm = OKFFrontmatter(
        type="architecture",
        title="Title",
        description="Desc",
        status="future_status",
    )
    assert fm.status == "future_status"


def test_okf_frontmatter_preserves_extension_fields():
    fm = OKFFrontmatter(
        type="architecture",
        unknown_extra_field={"nested": "preserved"},
    )
    assert fm.model_dump()["unknown_extra_field"] == {"nested": "preserved"}


def test_okf_frontmatter_sequence_validation():
    # Scalar string passed to list field must raise ValueError
    with pytest.raises(ValidationError) as exc_info:
        OKFFrontmatter(
            type="architecture",
            title="Title",
            description="Desc",
            tags="scalar_tag_string",
        )
    assert "must be a sequence/list of strings" in str(exc_info.value)


def test_okf_frontmatter_trust_signals():
    gen = GeneratedRecord(
        by="agent:m1_worker_1", at="2026-08-29T16:00:00Z", tool="survey-tool"
    )
    ver = VerificationRecord(
        by="tool:okf-validator", method="automated-schema-check", status="pass"
    )

    fm = OKFFrontmatter(
        type="adr",
        title="ADR 0001",
        description="Architecture Decision",
        generated=gen,
        verified=[ver],
        stale_after="2026-12-01T00:00:00Z",
    )
    assert fm.generated is not None
    assert fm.verified is not None


def test_okf_frontmatter_structured_sources_and_bare_verifier():
    fm = OKFFrontmatter(
        type="Metric",
        sources=[
            {
                "id": "policy",
                "resource": "https://example.com/policy",
                "usage_count": 12,
                "usage_window": {
                    "from": "2026-08-01T00:00:00Z",
                    "to": "2026-09-01T00:00:00Z",
                },
            }
        ],
        verified={"by": "human:djb", "at": "2026-08-30T12:00:00Z"},
    )
    assert isinstance(fm.sources[0], SourceRecord)
    assert fm.sources[0].resource == "https://example.com/policy"
    assert isinstance(fm.verified, list)
    assert fm.verified[0].by == "human:djb"


def test_verification_requires_an_identity():
    with pytest.raises(ValidationError):
        OKFFrontmatter(
            type="adr",
            title="ADR 0001",
            description="Architecture Decision",
            verified={},
        )


def test_graph_node_and_edge_serialization():
    node = GraphNode(
        id="okf/architectures/task.md",
        label="Task Architecture",
        concept_type="Architecture",
        file_type=NodeType.OKF_CONCEPT,
        domain="architectures",
        source_file="okf/architectures/task.md",
        status="stable",
        trust_tier=TrustTier.MACHINE_CONFIRMED,
    )
    edge = GraphEdge(
        source="okf/architectures/task.md",
        target="okf/schemas/task-shape.md",
        relation=RelationType.DEPENDS_ON,
        confidence=ConfidenceLevel.EXTRACTED,
        confidence_score=1.0,
        provenance="frontmatter:depends_on",
    )

    kg_meta = KnowledgeGraphMetadata(
        extracted_at="2026-08-29T16:00:00Z",
        node_count=1,
        edge_count=1,
        domains=["architectures"],
    )
    kg = KnowledgeGraph(graph=kg_meta, nodes=[node], edges=[edge])

    dump = kg.model_dump()
    assert dump["nodes"][0]["id"] == "okf/architectures/task.md"
    assert dump["edges"][0]["relation"] == "depends_on"
    assert kg.domain_breakdown()["architectures"] == 1
    assert kg.domain_edge_count("architectures") == 1


def test_freshness_report_models():
    item = StalenessItem(
        rule_id="FRS-001",
        concept_id="okf/adrs/0001.md",
        concept_title="ADR 0001",
        reason=StalenessReason.HARD_EXPIRED,
        severity="ERROR",
        status="STALE",
        message="Expired concept",
    )
    report = FreshnessReport(
        evaluated_at=datetime.now(UTC),
        reference_time="2026-08-29T16:00:00Z",
        total_concepts_evaluated=5,
        items=[item],
    )
    assert not report.is_fresh
    assert report.stale_count == 1
    assert len(report.items) == 1
    assert report.items[0].file_path == "okf/adrs/0001.md"


def test_validation_report_models():
    err = ValidationErrorItem(
        rule_id="VAL-S02",
        message="Missing type",
        file_path="okf/test.md",
        line=2,
        severity=ValidationSeverity.ERROR,
    )
    warn = ValidationErrorItem(
        rule_id="VAL-S09",
        message="H1 mismatch",
        file_path="okf/test.md",
        line=5,
        severity=ValidationSeverity.WARNING,
    )
    report = ValidationReport(
        file_count=1,
        errors=[err],
        warnings=[warn],
        checked_files=["okf/test.md"],
    )
    assert not report.valid
    assert not report.is_valid
    assert report.error_count == 1
    assert report.warning_count == 1
    assert report.errors[0].line_number == 2
