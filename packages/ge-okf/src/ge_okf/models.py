"""Pydantic data models and enums for OKF v0.2 and Graphify structural tooling."""

from __future__ import annotations

from datetime import date, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, computed_field, field_validator


class OKFStatus(StrEnum):
    """Lifecycle status for OKF concept entries."""

    DRAFT = "draft"
    STABLE = "stable"
    DEPRECATED = "deprecated"
    SUPERSEDED = "superseded"
    ARCHIVED = "archived"


class OKFConceptType(StrEnum):
    """Recognized top-level concept types and domain taxonomies."""

    ARCHITECTURE = "architecture"
    ADR = "adr"
    RUNBOOK = "runbook"
    DATASET = "dataset"
    RESEARCH = "research"
    SCHEMA = "schema"
    CONCEPT = "concept"
    INDEX = "index"


class TrustTier(StrEnum):
    """Assessment tiers for knowledge trustworthiness."""

    HUMAN_REVIEWED = "human_reviewed"
    MACHINE_CONFIRMED = "machine_confirmed"
    UNVERIFIED = "unverified"
    DEPRECATED = "deprecated"
    AUTHORITATIVE = "authoritative"


class RelationType(StrEnum):
    """Standardized directional edge relations in the OKF knowledge graph."""

    DEPENDS_ON = "depends_on"
    REFERENCES = "references"
    IMPLEMENTS = "implements"
    SUPERSEDES = "supersedes"
    SOURCES_FROM = "sources_from"
    CONTAINS = "contains"
    RELATED_TO = "related_to"
    IMPLEMENTS_RESOURCE = "implements_resource"


# Backward compatibility alias
EdgeRelation = RelationType


class ConfidenceLevel(StrEnum):
    """Confidence classification for extracted or inferred graph edges."""

    EXTRACTED = "EXTRACTED"  # Direct frontmatter / link (1.0)
    INFERRED = "INFERRED"  # Inferred hierarchy / reciprocal (0.75)
    AMBIGUOUS = "AMBIGUOUS"  # Fuzzy filename match (0.40)


# Backward compatibility alias
EdgeConfidence = ConfidenceLevel


class NodeType(StrEnum):
    """Classification of graph node origin."""

    OKF_CONCEPT = "okf_concept"
    OKF_INDEX = "okf_index"
    SOURCE_CODE = "source_code"
    LEGACY_DOC = "legacy_doc"
    EXTERNAL_URL = "external_url"
    UNRESOLVED_REFERENCE = "unresolved_reference"


class ValidationSeverity(StrEnum):
    """Validation issue severity."""

    ERROR = "ERROR"
    WARNING = "WARNING"
    INFO = "INFO"


class FreshnessStatus(StrEnum):
    """Overall freshness evaluation state."""

    FRESH = "FRESH"
    DEGRADED = "DEGRADED"
    EXPIRING_SOON = "EXPIRING_SOON"
    STALE = "STALE"


class StalenessReason(StrEnum):
    """Detailed category of staleness or drift trigger."""

    HARD_EXPIRED = "HARD_EXPIRED"
    EXPIRING_SOON = "EXPIRING_SOON"
    TRANSITIVE_DEPENDENCY_STALE = "TRANSITIVE_DEPENDENCY_STALE"
    SOURCE_CODE_DRIFT_SHA = "SOURCE_CODE_DRIFT_SHA"
    SOURCE_CODE_DRIFT_MTIME = "SOURCE_CODE_DRIFT_MTIME"
    VERIFICATION_OVERDUE = "VERIFICATION_OVERDUE"
    UNVERIFIED_STABLE = "UNVERIFIED_STABLE"
    BROKEN_REFERENCE = "BROKEN_REFERENCE"
    ARCHIVED_DEPENDENCY = "ARCHIVED_DEPENDENCY"
    UNLINKED_DEPRECATION = "UNLINKED_DEPRECATION"
    WITHIN_EXPIRY_WINDOW = "WITHIN_EXPIRY_WINDOW"
    NO_EXPIRY = "NO_EXPIRY"


class GeneratedRecord(BaseModel):
    """Record of generation actor and timestamp."""

    model_config = ConfigDict(extra="allow", str_strip_whitespace=True)

    by: str = Field(..., description="Actor or tool that generated entry")
    at: datetime | date | None = Field(
        None, description="Generation timestamp (ISO 8601)"
    )
    tool: str | None = Field(default=None, description="Tool name or version used")
    metadata: dict[str, Any] = Field(
        default_factory=dict, description="Arbitrary generator metadata"
    )


class VerificationRecord(BaseModel):
    """Verification assertion recorded by reviewers or automated tooling."""

    model_config = ConfigDict(extra="allow", str_strip_whitespace=True)

    by: str = Field(..., description="Verifier identity, e.g. 'tool:okf-validator'")
    at: datetime | date | None = Field(
        None, description="Verification timestamp (ISO 8601)"
    )
    method: str | None = Field(
        None, description="Verification method, e.g. 'automated-schema-check'"
    )
    status: Literal["pass", "fail", "warning", "unknown"] = Field(
        "pass", description="Verification verdict"
    )
    details: str | None = Field(
        default=None, description="Verification findings or logs"
    )


class UsageWindow(BaseModel):
    """Time window associated with a source usage count."""

    model_config = ConfigDict(
        extra="allow", str_strip_whitespace=True, populate_by_name=True
    )

    from_: datetime | date = Field(..., alias="from")
    to: datetime | date


class SourceRecord(BaseModel):
    """Canonical OKF v0.2 provenance source."""

    model_config = ConfigDict(extra="allow", str_strip_whitespace=True)

    resource: str = Field(..., min_length=1)
    id: str | None = None
    title: str | None = None
    author: str | None = None
    usage_count: int | None = Field(default=None, ge=0)
    last_modified: datetime | date | None = None
    usage_window: UsageWindow | None = None


class ComputationParameter(BaseModel):
    """Named, typed value accepted by an Attested Computation."""

    model_config = ConfigDict(extra="allow", str_strip_whitespace=True)

    name: str = Field(..., min_length=1)
    type: str = Field(..., min_length=1)
    required: bool


class ExecutorRecord(BaseModel):
    """Instructions and receipt fields for an Attested Computation."""

    model_config = ConfigDict(extra="allow", str_strip_whitespace=True)

    resource: str = Field(..., min_length=1)
    receipt: list[str] = Field(default_factory=list)


class AttesterRecord(BaseModel):
    """Deterministic verifier for an Attested Computation receipt."""

    model_config = ConfigDict(extra="allow", str_strip_whitespace=True)

    resource: str = Field(..., min_length=1)


class OKFFrontmatter(BaseModel):
    """Pydantic model validating OKF v0.2 YAML frontmatter."""

    model_config = ConfigDict(
        extra="allow",
        str_strip_whitespace=True,
        validate_default=True,
    )

    # OKF v0.2 requires only a non-empty, open type string.
    type: str = Field(
        ...,
        min_length=1,
        description="Concept type/domain (e.g. 'Architecture', 'ADR', 'Schema')",
    )
    title: str | None = Field(
        None,
        min_length=1,
        description="Human-readable concept title",
    )
    description: str | None = Field(
        None,
        min_length=1,
        description="1-3 sentence summary of concept scope and purpose",
    )

    # Optional metadata
    resource: str | None = Field(
        None, description="Canonical source file path, URI, or module locator"
    )
    tags: list[str] = Field(
        default_factory=list,
        description="List of domain keywords and indexing tags",
    )
    timestamp: datetime | date | None = Field(
        None,
        description="Creation or primary modification timestamp (ISO 8601)",
    )

    # OKF v0.2 Trust Signals
    status: str = Field(
        default=OKFStatus.STABLE.value,
        description="Lifecycle state (draft, stable, deprecated, archived)",
    )
    sources: list[SourceRecord | str] = Field(
        default_factory=list,
        description="Provenance sources (legacy files, tickets, repos)",
    )
    covers: list[str] = Field(
        default_factory=list,
        description="Repository-relative paths or globs governed by this concept",
    )
    generated: GeneratedRecord | None = Field(
        None, description="Record of generation actor and timestamp"
    )
    verified: list[VerificationRecord] | None = Field(
        None, description="List of verification assertions"
    )
    stale_after: datetime | date | None = Field(
        None,
        description="Hard expiration deadline for freshness checks (ISO 8601)",
    )

    # Graph cross-references
    related: list[str] = Field(
        default_factory=list, description="Associative/symmetric concept links"
    )
    depends_on: list[str] = Field(
        default_factory=list,
        description="Directional operational or architectural dependencies",
    )
    implements: list[str] = Field(
        default_factory=list,
        description="Architectural patterns, schemas, or ADRs implemented",
    )
    supersedes: list[str] = Field(
        default_factory=list,
        description="Prior concepts or legacy documents superseded",
    )
    superseded_by: str | None = Field(
        None, description="Pointer to replacement concept if deprecated"
    )
    links: list[str] = Field(
        default_factory=list,
        description="Supplementary external or internal links",
    )

    usage_window: UsageWindow | None = None
    runtime: str | None = None
    parameters: list[ComputationParameter] = Field(default_factory=list)
    computation: str | None = None
    executor: ExecutorRecord | None = None
    attester: AttesterRecord | None = None

    @field_validator("type", mode="before")
    @classmethod
    def validate_type_string(cls, v: Any) -> str:
        if not isinstance(v, str) or not v.strip():
            raise ValueError("Field 'type' must be a non-empty string")
        return v.strip()

    @field_validator("title", mode="before")
    @classmethod
    def validate_title_string(cls, v: Any) -> str | None:
        if v is None:
            return None
        if not isinstance(v, str) or not v.strip():
            raise ValueError("Field 'title' must be a non-empty string")
        return v.strip()

    @field_validator("description", mode="before")
    @classmethod
    def validate_description_string(cls, v: Any) -> str | None:
        if v is None:
            return None
        if not isinstance(v, str) or not v.strip():
            raise ValueError("Field 'description' must be a non-empty string")
        return v.strip()

    @field_validator(
        "tags",
        "related",
        "depends_on",
        "implements",
        "supersedes",
        "links",
        mode="before",
    )
    @classmethod
    def validate_list_fields(cls, v: Any, info: Any) -> list[str]:
        field_name = info.field_name if hasattr(info, "field_name") else "Field"
        if v is None:
            return []
        if isinstance(v, str):
            raise ValueError(
                f"Field '{field_name}' must be a sequence/list of strings, "
                f"not a scalar string"
            )
        if not isinstance(v, (list, tuple)):
            raise ValueError(f"Field '{field_name}' must be a list of strings")
        return [
            str(item).strip() for item in v if item is not None and str(item).strip()
        ]

    @field_validator("covers", mode="before")
    @classmethod
    def validate_covers(cls, v: Any) -> list[str]:
        if v is None:
            return []
        if isinstance(v, str) or not isinstance(v, (list, tuple)):
            raise ValueError("Field 'covers' must be a list of strings")
        if any(not isinstance(item, str) or not item.strip() for item in v):
            raise ValueError("Field 'covers' entries must be non-empty strings")
        return [item.strip() for item in v]

    @field_validator("sources", mode="before")
    @classmethod
    def validate_sources(cls, v: Any) -> list[Any]:
        if v is None:
            return []
        if isinstance(v, str) or not isinstance(v, (list, tuple)):
            raise ValueError("Field 'sources' must be a list")
        return list(v)

    @field_validator("verified", mode="before")
    @classmethod
    def normalize_verified(cls, v: Any) -> list[Any] | None:
        if v is None:
            return None
        if isinstance(v, dict):
            return [v]
        if not isinstance(v, (list, tuple)):
            raise ValueError("Field 'verified' must be a mapping or list of mappings")
        return list(v)

    @field_validator("status", mode="before")
    @classmethod
    def validate_status_value(cls, v: Any) -> Any:
        if v is None:
            return OKFStatus.STABLE.value
        if isinstance(v, OKFStatus):
            return v.value
        if isinstance(v, str):
            val_lower = v.strip().lower()
            if not val_lower:
                raise ValueError("Field 'status' must be a non-empty string")
            return val_lower
        return v


class MarkdownHeading(BaseModel):
    """Extracted Markdown heading with level, text, slug, and line offset."""

    model_config = ConfigDict(frozen=True)

    level: int = Field(
        ..., ge=1, le=6, description="Heading depth (1 for H1, 2 for H2, etc.)"
    )
    text: str = Field(..., description="Heading text content")
    slug: str = Field(..., description="GitHub-compatible anchor slug")
    line: int = Field(..., ge=1, description="1-based line number in original file")


class InlineLink(BaseModel):
    """Extracted Markdown link with target path, anchor, text, and line offset."""

    model_config = ConfigDict(frozen=True)

    text: str = Field(..., description="Link anchor text")
    raw_target: str = Field(..., description="Raw target as written in markdown href")
    target_path: str | None = Field(
        None, description="Resolved relative/absolute file path"
    )
    target_anchor: str | None = Field(
        default=None, description="Anchor portion after #"
    )
    is_external: bool = Field(
        False, description="True if link targets http/https/mailto"
    )
    line: int = Field(..., ge=1, description="1-based line number in original file")

    @property
    def destination(self) -> str:
        """Alias for raw_target."""
        return self.raw_target

    @property
    def line_number(self) -> int:
        """Alias for line."""
        return self.line


class OKFIndexDocument(BaseModel):
    """Parsed reserved index.md document."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    path: Path
    body: str
    okf_version: str | None = None
    headings: list[MarkdownHeading] = Field(default_factory=list)
    inline_links: list[InlineLink] = Field(default_factory=list)


class OKFLogDocument(BaseModel):
    """Parsed reserved log.md document."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    path: Path
    body: str
    entry_dates: list[str] = Field(default_factory=list)
    headings: list[MarkdownHeading] = Field(default_factory=list)
    inline_links: list[InlineLink] = Field(default_factory=list)


class OKFDocument(BaseModel):
    """Parsed in-memory representation of an OKF concept file."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    path: Path = Field(..., description="Path to the document file")
    relative_path: str = Field(
        ...,
        description="Repository-relative path string, e.g. 'okf/architectures/task.md'",
    )
    frontmatter: OKFFrontmatter = Field(
        ..., description="Parsed and validated frontmatter model"
    )
    body: str = Field(..., description="Markdown body text excluding frontmatter")
    raw_frontmatter: str = Field(..., description="Raw YAML frontmatter text string")
    headings: list[MarkdownHeading] = Field(
        default_factory=list, description="Extracted document headings"
    )
    inline_links: list[InlineLink] = Field(
        default_factory=list, description="Extracted inline markdown links"
    )
    line_count: int = Field(default=0, ge=0, description="Total lines in document")
    frontmatter_line_count: int = Field(
        default=0, ge=0, description="Lines occupied by frontmatter header"
    )
    sha256: str | None = Field(
        default=None, description="SHA-256 hex digest of the file content"
    )

    @property
    def file_path(self) -> Path:
        """Alias for path."""
        return self.path


class ValidationErrorItem(BaseModel):
    """Structured validation finding."""

    rule_id: str = Field(..., description="Rule identifier, e.g. 'VAL-S01', 'LNK-002'")
    message: str = Field(
        ..., description="Human-readable explanation of error or warning"
    )
    file_path: str = Field(..., description="Repository-relative file path")
    line: int | None = Field(
        default=None, description="1-based line number if localized"
    )
    severity: ValidationSeverity = Field(
        default=ValidationSeverity.ERROR, description="ERROR, WARNING, or INFO"
    )
    context: str | None = Field(default=None, description="Snippet or context string")

    @property
    def line_number(self) -> int | None:
        """Alias for line."""
        return self.line


class ValidationReport(BaseModel):
    """Comprehensive validation run report."""

    model_config = ConfigDict(extra="forbid")

    file_count: int = Field(default=0, ge=0, description="Number of files scanned")
    errors: list[ValidationErrorItem] = Field(
        default_factory=list, description="List of schema or link errors"
    )
    warnings: list[ValidationErrorItem] = Field(
        default_factory=list, description="List of validation warnings"
    )
    checked_files: list[str] = Field(
        default_factory=list, description="List of all scanned file paths"
    )

    @computed_field  # type: ignore[prop-decorator]
    @property
    def valid(self) -> bool:
        return not self.errors

    @property
    def is_valid(self) -> bool:
        """Alias for valid."""
        return self.valid

    @property
    def error_count(self) -> int:
        return len(self.errors)

    @property
    def warning_count(self) -> int:
        return len(self.warnings)


class GraphNode(BaseModel):
    """A node in the OKF structural knowledge graph."""

    model_config = ConfigDict(extra="ignore")

    id: str = Field(
        ..., description="Canonical ID (relative path, e.g. 'okf/adrs/0001.md')"
    )
    label: str = Field(..., description="Display label (concept title)")
    concept_type: str = Field(..., description="Domain/type, e.g. 'Architecture'")
    file_type: NodeType = Field(
        default=NodeType.OKF_CONCEPT,
        description="Origin node type classification",
    )
    domain: str = Field(
        default="root",
        description="Domain taxonomy",
    )
    source_file: str = Field(..., description="Relative path on disk")
    status: str = Field(default="stable", description="Lifecycle status")
    tags: list[str] = Field(default_factory=list)
    description: str = ""
    resource: str | None = None
    timestamp: datetime | date | None = None
    stale_after: datetime | date | None = None
    is_stale: bool = Field(default=False)
    trust_tier: TrustTier | str = Field(default=TrustTier.UNVERIFIED)
    metadata: dict[str, Any] = Field(default_factory=dict)


class GraphEdge(BaseModel):
    """A directed edge in the OKF structural knowledge graph."""

    model_config = ConfigDict(extra="ignore")

    source: str = Field(..., description="Source node ID")
    target: str = Field(..., description="Target node ID")
    relation: RelationType = Field(
        RelationType.REFERENCES, description="Standard relation type"
    )
    confidence: ConfidenceLevel = Field(
        ConfidenceLevel.EXTRACTED, description="EXTRACTED, INFERRED, AMBIGUOUS"
    )
    confidence_score: float = Field(default=1.0, ge=0.0, le=1.0)
    provenance: str | None = Field(
        None, description="Extraction source, e.g. 'frontmatter:depends_on'"
    )
    weight: float = Field(1.0)
    metadata: dict[str, Any] = Field(default_factory=dict)


class KnowledgeGraphMetadata(BaseModel):
    """Metadata describing graph extraction summary and metrics."""

    name: str = "general-environments-okf-graph"
    version: str = "0.2.0"
    extracted_at: str
    root_path: str = "okf"
    node_count: int = 0
    edge_count: int = 0
    density: float = 0.0
    is_dag: bool = True
    connected_components_count: int = 1
    domains: list[str] = Field(default_factory=list)


class KnowledgeGraph(BaseModel):
    """Complete structural knowledge graph."""

    model_config = ConfigDict(extra="ignore")

    graph: KnowledgeGraphMetadata
    nodes: list[GraphNode] = Field(default_factory=list)
    edges: list[GraphEdge] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)

    def domain_breakdown(self) -> dict[str, int]:
        """Count nodes per domain."""
        breakdown: dict[str, int] = {}
        for node in self.nodes:
            breakdown[node.domain] = breakdown.get(node.domain, 0) + 1
        return breakdown

    def domain_edge_count(self, domain: str) -> int:
        """Count edges originating from or pointing to nodes in domain."""
        domain_node_ids = {n.id for n in self.nodes if n.domain == domain}
        return sum(
            1
            for e in self.edges
            if e.source in domain_node_ids or e.target in domain_node_ids
        )

    def summary_dict(self) -> dict[str, Any]:
        """Dictionary summary of graph metrics."""
        return {
            "graph": self.graph.model_dump(),
            "node_count": len(self.nodes),
            "edge_count": len(self.edges),
            "domain_breakdown": self.domain_breakdown(),
        }


class StalenessItem(BaseModel):
    """A single detected freshness issue or staleness finding."""

    model_config = ConfigDict(extra="ignore")

    rule_id: str = Field(..., description="Rule ID, e.g. 'FRS-001'")
    concept_id: str = Field(
        ..., description="Canonical concept path, e.g. 'okf/adrs/0001.md'"
    )
    concept_title: str
    reason: StalenessReason
    severity: Literal["ERROR", "WARN", "INFO"] = "ERROR"
    message: str
    status: str = "STALE"
    stale_after: datetime | date | str | None = None
    days_remaining: int | None = None
    details: dict[str, Any] = Field(default_factory=dict)

    @property
    def file_path(self) -> str:
        """Alias for concept_id."""
        return self.concept_id

    @property
    def notes(self) -> str:
        """Alias for message."""
        return self.message


class DriftItem(BaseModel):
    """Source code drift record."""

    file_path: str
    source_code_path: str
    doc_timestamp: datetime | str
    code_mtime: datetime | str
    diff_seconds: float


class StaleItem(BaseModel):
    """Stale concept item."""

    file_path: str
    title: str
    stale_after: datetime | str
    days_overdue: int
    reason: str


class BrokenRefItem(BaseModel):
    """Broken cross-reference item."""

    source_file: str
    target_ref: str
    relation: str
    reason: str


class FreshnessReport(BaseModel):
    """Comprehensive graph freshness and drift report."""

    model_config = ConfigDict(extra="forbid")

    evaluated_at: datetime
    reference_time: str
    total_concepts_evaluated: int = 0
    items: list[StalenessItem] = Field(default_factory=list)
    strict: bool = Field(default=False, exclude=True)

    def _concept_count_for(self, reason: StalenessReason) -> int:
        return len({item.concept_id for item in self.items if item.reason == reason})

    @computed_field  # type: ignore[prop-decorator]
    @property
    def stale_count(self) -> int:
        return self._concept_count_for(StalenessReason.HARD_EXPIRED)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def expiring_soon_count(self) -> int:
        return self._concept_count_for(StalenessReason.EXPIRING_SOON)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def drift_count(self) -> int:
        return self._concept_count_for(StalenessReason.SOURCE_CODE_DRIFT_MTIME)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def degraded_count(self) -> int:
        return sum(item.severity == "WARN" for item in self.items)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def fresh_count(self) -> int:
        return max(
            0,
            self.total_concepts_evaluated - self.stale_count - self.expiring_soon_count,
        )

    @computed_field  # type: ignore[prop-decorator]
    @property
    def summary_by_reason(self) -> dict[str, int]:
        summary: dict[str, int] = {}
        for item in self.items:
            summary[item.reason.value] = summary.get(item.reason.value, 0) + 1
        return summary

    @computed_field  # type: ignore[prop-decorator]
    @property
    def summary_by_severity(self) -> dict[str, int]:
        return {
            "ERROR": sum(item.severity == "ERROR" for item in self.items),
            "WARN": sum(item.severity == "WARN" for item in self.items),
        }

    @computed_field  # type: ignore[prop-decorator]
    @property
    def overall_status(self) -> FreshnessStatus:
        if self.summary_by_severity["ERROR"]:
            return FreshnessStatus.STALE
        if self.summary_by_severity["WARN"]:
            if self.expiring_soon_count:
                return FreshnessStatus.EXPIRING_SOON
            return FreshnessStatus.DEGRADED
        return FreshnessStatus.FRESH

    @computed_field  # type: ignore[prop-decorator]
    @property
    def is_fresh(self) -> bool:
        return not self.summary_by_severity["ERROR"] and (
            not self.strict or not self.summary_by_severity["WARN"]
        )

    @computed_field  # type: ignore[prop-decorator]
    @property
    def exit_code(self) -> int:
        if self.summary_by_severity["ERROR"]:
            return 1
        if self.strict and self.summary_by_severity["WARN"]:
            return 2
        return 0
