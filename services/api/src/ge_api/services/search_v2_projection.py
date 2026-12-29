"""Typed Search v2 field projection, normalization, and read-only snapshot loaders."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any, cast
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.tables import (
    CanonicalDatasetPublication as Publication,
)
from ge_api.db.tables import (
    CanonicalDatasetTask as Membership,
)
from ge_api.db.tables import (
    Dataset,
    Task,
    TaskMetadataDocument,
    TaskTaxonomyAssignment,
)
from ge_api.services.dataset_filters import (
    controlled_filter_keys,
    current_publication_ids,
    member_task_join,
)
from ge_api.services.dataset_source_metadata import (
    SOURCE_PUBLISHED_AT_KINDS,
    SourcePublishedAtKind,
)
from ge_api.services.run_visibility import account_run_keys, audience_keys
from ge_api.services.task_access import public_member, returned_fork, visible_to
from ge_api.services.task_run_times import RunTimes, task_run_times
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Principal
from ge_core.task_taxonomy import TAXONOMY_REGISTRY, TaxonomyAxis

#: Split alphanumeric word runs across whitespace, underscores, punctuation, and NUL.
_TOKEN_PATTERN = re.compile(r"[^\W_]+", re.UNICODE)
#: Taxonomy axes exposed as Benchmark and Task search filters in Search v2.
_FILTER_TAXONOMY_AXES: tuple[TaxonomyAxis, ...] = (
    TaxonomyAxis.DOMAIN,
    TaxonomyAxis.CAPABILITY,
)


class SearchSurface(StrEnum):
    """Search v2 index surface."""

    BENCHMARK = "benchmark"
    TASK = "task"


class FieldRole(StrEnum):
    """Semantic role of a projected Search v2 field."""

    TEXT = "text"
    EXACT_KEY = "exact_key"
    FACET = "facet"
    NUMERIC = "numeric"
    METADATA = "metadata"


class FieldProvenance(StrEnum):
    """Origin class of a projected Search v2 field."""

    SUPPLIED = "supplied"
    GENERATED = "generated"
    CONTROLLED = "controlled"
    OBSERVED = "observed"
    DERIVED = "derived"


class VisibilityScope(StrEnum):
    """Visibility boundary carried by projected Search v2 records."""

    PUBLIC_BENCHMARK = "public_benchmark"
    PUBLIC_LISTED = "public_listed"
    PUBLIC_FORK = "public_fork"
    COMMUNITY_PUBLIC = "community_public"
    SCOPED_PRIVATE = "scoped_private"


class AppSlugSource(StrEnum):
    """Recorded provenance for exact task app slugs."""

    TASKS_APP_SLUGS = "tasks.app_slugs"
    TASK_TOML_APP_SLUGS = "task_toml.ge.app_slugs"
    TASK_TOML_MCP_SERVERS = "task_toml.environment.mcp_servers"


@dataclass(frozen=True, slots=True)
class AppFacetEntry:
    """One exact app facet slug paired with its provenance."""

    slug: str
    source: AppSlugSource = AppSlugSource.TASKS_APP_SLUGS


@dataclass(frozen=True, slots=True)
class SearchFieldSpec:
    """Declarative specification for one Search v2 field."""

    name: str
    surface: SearchSurface
    role: FieldRole
    provenance: FieldProvenance
    source: str
    positional: bool = False
    normalized: bool = False
    embedded_searchable: bool = False
    boost: float = 0.0


@dataclass(frozen=True, slots=True)
class SearchFieldRegistry:
    """Single registry of Search v2 fields across Benchmark and Task surfaces."""

    fields: tuple[SearchFieldSpec, ...]

    def for_surface(self, surface: SearchSurface) -> tuple[SearchFieldSpec, ...]:
        """Return fields declared for *surface* in registry order."""
        return tuple(spec for spec in self.fields if spec.surface is surface)

    def by_name(self, surface: SearchSurface, name: str) -> SearchFieldSpec | None:
        """Look up one field specification by *surface* and *name*."""
        for spec in self.fields:
            if spec.surface is surface and spec.name == name:
                return spec
        return None

    def names_for(
        self, surface: SearchSurface, *, role: FieldRole | None = None
    ) -> tuple[str, ...]:
        """Return field names for *surface*, optionally restricted to *role*."""
        return tuple(
            spec.name
            for spec in self.fields
            if spec.surface is surface and (role is None or spec.role is role)
        )

    def validate(self) -> None:
        """Check uniqueness, facet/text separation, and provenance separation."""
        seen: set[tuple[SearchSurface, str]] = set()
        for spec in self.fields:
            identity = (spec.surface, spec.name)
            if identity in seen:
                raise ValueError(f"duplicate search field: {identity}")
            seen.add(identity)
            if spec.role is FieldRole.FACET and (spec.normalized or spec.positional):
                raise ValueError(
                    f"facet field must not be normalized or positional: {spec.name}"
                )
            if spec.role is FieldRole.TEXT and not spec.normalized:
                raise ValueError(f"text field must be normalized: {spec.name}")
        _validate_task_separations(self)


def _validate_task_separations(registry: SearchFieldRegistry) -> None:
    """Verify required Search v2 task field separations when declared."""
    summary = registry.by_name(SearchSurface.TASK, "summary")
    generated = registry.by_name(SearchSurface.TASK, "generated_summary")
    if summary and generated and summary.provenance is generated.provenance:
        raise ValueError("supplied summary and generated_summary must stay distinct")
    apps = registry.by_name(SearchSurface.TASK, "apps")
    software = registry.by_name(SearchSurface.TASK, "software")
    if apps and software and software.role is FieldRole.FACET:
        raise ValueError("inferred software must stay text-only, never a facet")
    mcps = registry.by_name(SearchSurface.TASK, "mcps")
    mcp_count = registry.by_name(SearchSurface.TASK, "declared_mcp_server_count")
    if mcps and mcp_count and mcp_count.role is not FieldRole.NUMERIC:
        raise ValueError("declared_mcp_server_count must remain numeric")
    runtime = registry.by_name(SearchSurface.TASK, "observed_runtime_seconds")
    timeout = registry.by_name(SearchSurface.TASK, "declared_agent_timeout_sec")
    if runtime and timeout and runtime.provenance is timeout.provenance:
        raise ValueError("observed runtime and declared timeout must stay distinct")


def _field(
    surface: SearchSurface,
    name: str,
    role: FieldRole,
    provenance: FieldProvenance,
    source: str,
) -> SearchFieldSpec:
    """Build a non-text `SearchFieldSpec` entry."""
    return SearchFieldSpec(name, surface, role, provenance, source)


def _text(
    surface: SearchSurface,
    name: str,
    provenance: FieldProvenance,
    source: str,
    *,
    boost: float,
    embedded: bool = False,
) -> SearchFieldSpec:
    """Build a normalized positional text `SearchFieldSpec` entry."""
    return SearchFieldSpec(
        name,
        surface,
        FieldRole.TEXT,
        provenance,
        source,
        positional=True,
        normalized=True,
        embedded_searchable=embedded,
        boost=boost,
    )


_B = SearchSurface.BENCHMARK
_T = SearchSurface.TASK
_SUP = FieldProvenance.SUPPLIED
_GEN = FieldProvenance.GENERATED
_CTL = FieldProvenance.CONTROLLED
_OBS = FieldProvenance.OBSERVED
_DRV = FieldProvenance.DERIVED

SEARCH_V2_FIELD_REGISTRY = SearchFieldRegistry(
    fields=(
        # Benchmark surface
        _field(
            _B,
            "dataset_id",
            FieldRole.EXACT_KEY,
            _SUP,
            "canonical_dataset_publications.dataset_id",
        ),
        _text(
            _B,
            "name",
            _SUP,
            "canonical_dataset_publications.name",
            boost=8.0,
            embedded=True,
        ),
        _text(
            _B,
            "basename",
            _DRV,
            "extract_benchmark_basename(name, organization)",
            boost=8.0,
            embedded=True,
        ),
        _text(_B, "title", _DRV, "title or basename", boost=8.0, embedded=True),
        _text(_B, "organization", _SUP, "datasets.org", boost=3.0, embedded=True),
        _text(_B, "description", _SUP, "datasets.description", boost=1.0),
        _field(
            _B,
            "source_published_at",
            FieldRole.METADATA,
            _SUP,
            "canonical_dataset_publications.source_published_at",
        ),
        _field(
            _B,
            "source_published_at_kind",
            FieldRole.METADATA,
            _SUP,
            "canonical_dataset_publications.source_published_at_kind",
        ),
        _field(
            _B,
            "source_published_at_source",
            FieldRole.METADATA,
            _SUP,
            "canonical_dataset_publications.source_published_at_source",
        ),
        _field(
            _B,
            "signed_in_scored_run_count",
            FieldRole.NUMERIC,
            _OBS,
            "canonical_dataset_publications.signed_in_scored_run_count",
        ),
        _field(
            _B,
            "public_scored_run_count",
            FieldRole.NUMERIC,
            _OBS,
            "canonical_dataset_publications.public_scored_run_count",
        ),
        _field(_B, "visibility_scope", FieldRole.FACET, _DRV, "visibility_scope"),
        # Task surface
        _field(_T, "task_id", FieldRole.EXACT_KEY, _SUP, "tasks.task_id"),
        _field(_T, "digest", FieldRole.EXACT_KEY, _SUP, "tasks.digest"),
        _field(_T, "organization", FieldRole.EXACT_KEY, _SUP, "tasks.org"),
        _text(_T, "name", _SUP, "tasks.name", boost=8.0, embedded=True),
        _text(_T, "title", _SUP, "tasks.title", boost=8.0, embedded=True),
        _field(
            _T,
            "is_superseded",
            FieldRole.FACET,
            _DRV,
            "tasks.superseded_by_task_id IS NOT NULL",
        ),
        _field(
            _T,
            "visibility_scope",
            FieldRole.FACET,
            _DRV,
            "tasks.visibility / task_access.public_member",
        ),
        _field(_T, "apps", FieldRole.FACET, _SUP, "tasks.app_slugs"),
        _text(_T, "apps_text", _SUP, "tasks.app_slugs", boost=3.0, embedded=True),
        _field(
            _T,
            "mcps",
            FieldRole.FACET,
            _GEN,
            "task_metadata_documents.document:$.mcp.servers[*].name",
        ),
        _text(
            _T,
            "mcps_text",
            _GEN,
            "task_metadata_documents.document:$.mcp.servers[*].name",
            boost=3.0,
            embedded=True,
        ),
        _field(
            _T,
            "declared_mcp_server_count",
            FieldRole.NUMERIC,
            _SUP,
            "tasks.declared_mcp_servers",
        ),
        _text(
            _T,
            "keywords",
            _GEN,
            "task_metadata_documents.document:$.judgment.keywords",
            boost=3.0,
            embedded=True,
        ),
        _text(
            _T,
            "tags",
            _SUP,
            "tasks.tags + task_metadata_documents.document:$.declared.tags",
            boost=3.0,
            embedded=True,
        ),
        _text(
            _T,
            "software",
            _GEN,
            "task_metadata_documents.document:$.judgment.software",
            boost=3.0,
            embedded=True,
        ),
        _text(_T, "summary", _SUP, "tasks.summary", boost=1.0),
        _text(
            _T,
            "generated_summary",
            _GEN,
            "task_metadata_documents.document:$.judgment.summary",
            boost=1.0,
        ),
        _text(
            _T,
            "skills",
            _GEN,
            "task_metadata_documents.document:$.judgment.skills",
            boost=1.0,
            embedded=True,
        ),
        _text(
            _T,
            "mcp_hints",
            _GEN,
            "task_metadata_documents.document:$.mcp.hints",
            boost=1.0,
            embedded=True,
        ),
        _text(
            _T,
            "metadata_text",
            _GEN,
            "document:skills,deliverable,mcp.hints,declared.description",
            boost=1.0,
            embedded=True,
        ),
        _field(
            _T,
            "domains",
            FieldRole.FACET,
            _CTL,
            "task_taxonomy_assignments(domain) -> tasks.domain",
        ),
        _field(
            _T,
            "capabilities",
            FieldRole.FACET,
            _CTL,
            "task_taxonomy_assignments(capability) -> tasks.category",
        ),
        _text(
            _T,
            "taxonomy_text",
            _CTL,
            "TAXONOMY_REGISTRY labels / legacy fallback",
            boost=3.0,
        ),
        _field(_T, "difficulty", FieldRole.FACET, _SUP, "tasks.difficulty"),
        _field(
            _T,
            "observed_runtime_seconds",
            FieldRole.NUMERIC,
            _OBS,
            "task_run_times.RunTimes.median_seconds",
        ),
        _field(
            _T,
            "observed_runtime_timing",
            FieldRole.METADATA,
            _OBS,
            "task_run_times.RunTimes.timing",
        ),
        _field(
            _T,
            "observed_runtime_lineage",
            FieldRole.METADATA,
            _OBS,
            "task_run_times.RunTimes.lineage",
        ),
        _field(
            _T,
            "declared_agent_timeout_sec",
            FieldRole.NUMERIC,
            _SUP,
            "tasks.declared_agent_timeout_sec",
        ),
    )
)
SEARCH_V2_FIELD_REGISTRY.validate()


def tokenize_search_text(text: str) -> tuple[str, ...]:
    """Lowercase and split *text* into alphanumeric tokens across separators."""
    return tuple(_TOKEN_PATTERN.findall(text.lower()))


def normalize_search_text(text: str) -> str:
    """Normalize *text* identically for index projection and query parsing."""
    return " ".join(tokenize_search_text(text))


def _normalize_values(values: Iterable[str | None]) -> str:
    """Normalize a sequence of optional strings into one space-separated string."""
    tokens = [
        token for value in values if value for token in tokenize_search_text(value)
    ]
    return " ".join(tokens)


def extract_benchmark_basename(name: str, organization: str | None = None) -> str:
    """Strip any leading organization prefix from benchmark *name*."""
    cleaned = name.strip()
    if not cleaned:
        return ""
    org = organization.strip() if organization else ""
    if org and cleaned.casefold().startswith(f"{org.casefold()}/"):
        remainder = cleaned[len(org) + 1 :].strip()
        if remainder:
            return remainder
    if "/" in cleaned:
        remainder = cleaned.rsplit("/", 1)[-1].strip()
        if remainder:
            return remainder
    return cleaned


def matches_embedded_term(tokens: Sequence[str], term: str) -> bool:
    """Return whether normalized *term* matches or embeds inside *tokens*."""
    parts = tokenize_search_text(term)
    if not parts:
        return False
    return all(any(part in token for token in tokens) for part in parts)


def _build_subject_taxonomy_index() -> dict[str, tuple[tuple[TaxonomyAxis, str], ...]]:
    """Derive normalized subject phrases directly from `TAXONOMY_REGISTRY`."""
    index: dict[str, list[tuple[TaxonomyAxis, str]]] = {}
    for axis in _FILTER_TAXONOMY_AXES:
        for term in TAXONOMY_REGISTRY.terms_for(axis):
            candidates = [term.key, term.label, *term.label.split("&")]
            pair = (axis, term.key)
            for phrase in candidates:
                normalized = normalize_search_text(phrase)
                if not normalized:
                    continue
                bucket = index.setdefault(normalized, [])
                if pair not in bucket:
                    bucket.append(pair)
    return {phrase: tuple(pairs) for phrase, pairs in index.items()}


_SUBJECT_TAXONOMY_INDEX = _build_subject_taxonomy_index()


def resolve_subject_taxonomy_terms(
    normalized_query: str,
) -> tuple[tuple[TaxonomyAxis, str], ...]:
    """Return controlled taxonomy terms matching *normalized_query*."""
    return _SUBJECT_TAXONOMY_INDEX.get(normalized_query, ())


@dataclass(frozen=True, slots=True)
class ParsedSearchQuery:
    """Shared query parse output aligned with Search v2 field normalization."""

    raw: str
    normalized: str
    tokens: tuple[str, ...]
    unique_tokens: tuple[str, ...]
    matched_taxonomy_terms: tuple[tuple[TaxonomyAxis, str], ...] = ()

    @property
    def is_empty(self) -> bool:
        """Whether the parsed query contains no searchable word tokens."""
        return not self.tokens


def parse_search_query(raw_query: str) -> ParsedSearchQuery:
    """Parse *raw_query* with the same normalizer used for index projection."""
    tokens = tokenize_search_text(raw_query)
    normalized = " ".join(tokens)
    return ParsedSearchQuery(
        raw=raw_query,
        normalized=normalized,
        tokens=tokens,
        unique_tokens=tuple(dict.fromkeys(tokens)),
        matched_taxonomy_terms=resolve_subject_taxonomy_terms(normalized),
    )


@dataclass(frozen=True, slots=True)
class BenchmarkSearchDoc:
    """Typed Search v2 projection for one current canonical benchmark."""

    dataset_id: UUID
    name: str
    organization: str
    basename: str
    title: str
    description: str | None
    source_published_at: datetime | None
    source_published_at_kind: SourcePublishedAtKind | None
    source_published_at_source: str | None
    signed_in_scored_run_count: int | None
    visibility_scope: VisibilityScope
    public_scored_run_count: int = 0

    def normalized_basename(self) -> str:
        """Return normalized basename for exact and prefix title precedence."""
        return normalize_search_text(self.basename)

    def normalized_title(self) -> str:
        """Return normalized title for exact and prefix title precedence."""
        return normalize_search_text(self.title)

    def projected_text_fields(self) -> dict[str, str]:
        """Return normalized text values keyed by benchmark text field name."""
        return {
            "name": normalize_search_text(self.name),
            "basename": self.normalized_basename(),
            "title": self.normalized_title(),
            "organization": normalize_search_text(self.organization),
            "description": normalize_search_text(self.description or ""),
        }

    def broad_search_tokens(self) -> tuple[str, ...]:
        """Return normalized tokens across all benchmark text fields."""
        return tuple(
            token
            for value in self.projected_text_fields().values()
            if value
            for token in value.split()
        )


@dataclass(frozen=True, slots=True)
class TaskSearchDoc:
    """Typed Search v2 projection for one exact task version `(task_id, digest)`."""

    task_id: UUID
    digest: str
    name: str
    title: str
    is_superseded: bool
    visibility_scope: VisibilityScope
    apps: tuple[str, ...] = ()
    app_sources: tuple[AppFacetEntry, ...] = ()
    mcps: tuple[str, ...] = ()
    declared_mcp_server_count: int | None = None
    keywords: tuple[str, ...] = ()
    tags: tuple[str, ...] = ()
    software: tuple[str, ...] = ()
    summary: str | None = None
    generated_summary: str | None = None
    domains: tuple[str, ...] = ()
    capabilities: tuple[str, ...] = ()
    taxonomy_labels: tuple[str, ...] = ()
    difficulty: str | None = None
    observed_runtime_seconds: float | None = None
    observed_runtime_timing: str | None = None
    observed_runtime_lineage: str | None = None
    observed_runtime_runs: int = 0
    declared_agent_timeout_sec: float | None = None
    skills: tuple[str, ...] = ()
    deliverable: str | None = None
    mcp_hints: tuple[str, ...] = ()
    declared_description: str | None = None
    organization: str = ""

    @property
    def key(self) -> tuple[UUID, str]:
        """Exact task version identity `(task_id, digest)`."""
        return (self.task_id, self.digest)

    def projected_text_fields(self) -> dict[str, str]:
        """Return normalized positional text keyed by task text field name."""
        return {
            "name": normalize_search_text(self.name),
            "title": normalize_search_text(self.title),
            "apps_text": _normalize_values(self.apps),
            "mcps_text": _normalize_values(self.mcps),
            "keywords": _normalize_values(self.keywords),
            "tags": _normalize_values(self.tags),
            "software": _normalize_values(self.software),
            "summary": normalize_search_text(self.summary or ""),
            "generated_summary": normalize_search_text(self.generated_summary or ""),
            "skills": _normalize_values(self.skills),
            "mcp_hints": _normalize_values(self.mcp_hints),
            "metadata_text": _normalize_values(
                (
                    *self.skills,
                    self.deliverable,
                    *self.mcp_hints,
                    self.declared_description,
                )
            ),
            "taxonomy_text": _normalize_values(self.taxonomy_labels),
        }

    def projected_facet_values(self) -> dict[str, tuple[str, ...]]:
        """Return exact structured facet values kept separate from broad text."""
        return {
            "apps": self.apps,
            "mcps": self.mcps,
            "domains": self.domains,
            "capabilities": self.capabilities,
            "difficulty": (self.difficulty,) if self.difficulty else (),
            "visibility_scope": (self.visibility_scope.value,),
            "is_superseded": ("true" if self.is_superseded else "false",),
        }

    def broad_search_tokens(self) -> tuple[str, ...]:
        """Return normalized tokens across all task searchable text fields."""
        return tuple(
            token
            for value in self.projected_text_fields().values()
            if value
            for token in value.split()
        )


@dataclass(frozen=True, slots=True)
class BenchmarkMembershipEdge:
    """Exact publication membership edge `(dataset_id, task_id, digest)`."""

    dataset_id: UUID
    task_id: UUID
    digest: str
    ordinal: int | None = None

    @property
    def task_key(self) -> tuple[UUID, str]:
        """Exact task version identity `(task_id, digest)`."""
        return (self.task_id, self.digest)


@dataclass(frozen=True, slots=True)
class SearchV2Snapshot:
    """Consistent read-only Search v2 projection snapshot."""

    benchmarks: tuple[BenchmarkSearchDoc, ...]
    tasks: tuple[TaskSearchDoc, ...]
    memberships: tuple[BenchmarkMembershipEdge, ...]


def _clean_optional(value: object) -> str | None:
    """Return stripped non-empty string for *value*, else `None`."""
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    return cleaned or None


def _dedupe_strings(values: object) -> tuple[str, ...]:
    """Return deduplicated stripped non-empty strings from non-mapping iterables."""
    if not isinstance(values, Iterable) or isinstance(values, (str, bytes, Mapping)):
        return ()
    seen: dict[str, None] = {}
    for item in values:
        cleaned = _clean_optional(item)
        if cleaned is not None:
            seen.setdefault(cleaned, None)
    return tuple(seen)


def _mapping(parent: Mapping[str, Any] | None, key: str) -> Mapping[str, Any]:
    """Return a nested mapping at *key*, or an empty mapping if absent."""
    if not isinstance(parent, Mapping):
        return {}
    nested = parent.get(key)
    return nested if isinstance(nested, Mapping) else {}


def extract_named_mcps(document: Mapping[str, Any] | None) -> tuple[str, ...]:
    """Extract exact named servers from `$.mcp.servers[*].name` only."""
    servers = _mapping(document, "mcp").get("servers")
    if not isinstance(servers, Sequence) or isinstance(servers, (str, bytes)):
        return ()
    return _dedupe_strings(
        entry.get("name") for entry in servers if isinstance(entry, Mapping)
    )


def resolve_task_taxonomy(
    assigned: Mapping[TaxonomyAxis, Sequence[str]] | None,
    *,
    legacy_domain: str | None = None,
    legacy_category: str | None = None,
) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
    """Resolve active controlled assignments with unassigned-only legacy fallback."""
    legacy_by_axis = {
        TaxonomyAxis.DOMAIN: _clean_optional(legacy_domain),
        TaxonomyAxis.CAPABILITY: _clean_optional(legacy_category),
    }
    resolved: dict[TaxonomyAxis, tuple[str, ...]] = {}
    labels: list[str] = []
    for axis in _FILTER_TAXONOMY_AXES:
        raw_assigned = assigned.get(axis, ()) if assigned else ()
        keys = _dedupe_strings(raw_assigned)
        if not keys and (fallback := legacy_by_axis[axis]) is not None:
            keys = controlled_filter_keys(axis, (fallback,))
        resolved[axis] = keys
        for key in keys:
            term = TAXONOMY_REGISTRY.term(axis, key)
            labels.append(term.label if term is not None else key)
    if assigned:
        for key in _dedupe_strings(assigned.get(TaxonomyAxis.ENVIRONMENT, ())):
            term = TAXONOMY_REGISTRY.term(TaxonomyAxis.ENVIRONMENT, key)
            labels.append(term.label if term is not None else key)
    return (
        resolved[TaxonomyAxis.DOMAIN],
        resolved[TaxonomyAxis.CAPABILITY],
        tuple(dict.fromkeys(labels)),
    )


def parse_assigned_taxonomy(
    pairs: Sequence[str] | None,
) -> dict[TaxonomyAxis, tuple[str, ...]]:
    """Parse SQL-aggregated `axis:term_key` pairs into typed axis mappings."""
    grouped: dict[TaxonomyAxis, list[str]] = {}
    for pair in pairs or ():
        axis_raw, sep, key_raw = pair.partition(":")
        if not sep:
            continue
        try:
            axis = TaxonomyAxis(axis_raw)
        except ValueError:
            continue
        key = key_raw.strip()
        if key:
            grouped.setdefault(axis, []).append(key)
    return {axis: tuple(dict.fromkeys(keys)) for axis, keys in grouped.items()}


def project_benchmark_doc(
    publication: Any,
    dataset: Any | None = None,
    *,
    visibility_scope: VisibilityScope = VisibilityScope.PUBLIC_BENCHMARK,
    title: str | None = None,
) -> BenchmarkSearchDoc:
    """Project a current canonical publication into a `BenchmarkSearchDoc`."""
    meta = dataset if dataset is not None else publication
    name = str(publication.name)
    organization = str(getattr(meta, "org", getattr(meta, "organization", "")))
    basename = extract_benchmark_basename(name, organization)
    resolved_title = _clean_optional(title) or basename
    published_at: datetime | None = publication.source_published_at
    raw_kind = _clean_optional(getattr(publication, "source_published_at_kind", None))
    if raw_kind is not None and raw_kind not in SOURCE_PUBLISHED_AT_KINDS:
        raise ValueError(f"unknown source_published_at_kind: {raw_kind!r}")
    published_kind: SourcePublishedAtKind | None = (
        cast(SourcePublishedAtKind, raw_kind)
        if published_at is not None and raw_kind is not None
        else None
    )
    published_source = (
        _clean_optional(getattr(publication, "source_published_at_source", None))
        if published_at is not None
        else None
    )
    raw_signed_in = getattr(publication, "signed_in_scored_run_count", None)
    return BenchmarkSearchDoc(
        dataset_id=publication.dataset_id,
        name=name,
        organization=organization,
        basename=basename,
        title=resolved_title,
        description=_clean_optional(getattr(meta, "description", None)),
        source_published_at=published_at,
        source_published_at_kind=published_kind,
        source_published_at_source=published_source,
        signed_in_scored_run_count=(
            int(raw_signed_in) if raw_signed_in is not None else None
        ),
        public_scored_run_count=int(getattr(publication, "public_scored_run_count", 0)),
        visibility_scope=visibility_scope,
    )


def project_task_doc(
    task: Any,
    *,
    metadata_document: Mapping[str, Any] | None = None,
    assigned_taxonomy: Mapping[TaxonomyAxis, Sequence[str]] | None = None,
    run_times: RunTimes | None = None,
    visibility_scope: VisibilityScope | None = None,
    app_source: AppSlugSource = AppSlugSource.TASKS_APP_SLUGS,
) -> TaskSearchDoc:
    """Project one exact task version and metadata into a `TaskSearchDoc`."""
    scope = (
        visibility_scope
        if visibility_scope is not None
        else classify_task_visibility_scope(task)
    )
    apps = _dedupe_strings(getattr(task, "app_slugs", ()))
    app_sources = tuple(AppFacetEntry(slug=slug, source=app_source) for slug in apps)
    judgment = _mapping(metadata_document, "judgment")
    declared = _mapping(metadata_document, "declared")
    mcp = _mapping(metadata_document, "mcp")
    domains, capabilities, taxonomy_labels = resolve_task_taxonomy(
        assigned_taxonomy,
        legacy_domain=getattr(task, "domain", None),
        legacy_category=getattr(task, "category", None),
    )
    active_rt = (
        run_times
        if run_times is not None
        and run_times.runs > 0
        and run_times.median_seconds is not None
        else None
    )
    raw_timeout = getattr(task, "declared_agent_timeout_sec", None)
    raw_mcp_count = getattr(task, "declared_mcp_servers", None)
    return TaskSearchDoc(
        task_id=task.task_id,
        digest=str(task.digest),
        organization=task.org,
        name=str(task.name),
        title=str(task.title),
        is_superseded=getattr(task, "superseded_by_task_id", None) is not None,
        visibility_scope=scope,
        apps=apps,
        app_sources=app_sources,
        mcps=extract_named_mcps(metadata_document),
        declared_mcp_server_count=(
            int(raw_mcp_count) if raw_mcp_count is not None else None
        ),
        keywords=_dedupe_strings(judgment.get("keywords")),
        tags=_dedupe_strings(
            (
                *_dedupe_strings(getattr(task, "tags", ())),
                *_dedupe_strings(declared.get("tags")),
            )
        ),
        software=_dedupe_strings(judgment.get("software")),
        summary=_clean_optional(getattr(task, "summary", None)),
        generated_summary=_clean_optional(judgment.get("summary")),
        domains=domains,
        capabilities=capabilities,
        taxonomy_labels=taxonomy_labels,
        difficulty=_clean_optional(getattr(task, "difficulty", None)),
        observed_runtime_seconds=(
            float(active_rt.median_seconds)
            if active_rt is not None and active_rt.median_seconds is not None
            else None
        ),
        observed_runtime_timing=active_rt.timing if active_rt is not None else None,
        observed_runtime_lineage=active_rt.lineage if active_rt is not None else None,
        observed_runtime_runs=int(active_rt.runs) if active_rt is not None else 0,
        declared_agent_timeout_sec=(
            float(raw_timeout) if raw_timeout is not None else None
        ),
        skills=_dedupe_strings(judgment.get("skills")),
        deliverable=_clean_optional(judgment.get("deliverable")),
        mcp_hints=_dedupe_strings(mcp.get("hints")),
        declared_description=_clean_optional(declared.get("description")),
    )


def project_membership_edge(
    dataset_id: UUID,
    task_id: UUID,
    digest: str,
    *,
    ordinal: int | None = None,
) -> BenchmarkMembershipEdge:
    """Project one exact `(dataset_id, task_id, digest)` membership edge."""
    return BenchmarkMembershipEdge(
        dataset_id=dataset_id,
        task_id=task_id,
        digest=digest,
        ordinal=ordinal,
    )


def _active_task_assignments() -> sa.Subquery:
    """Active controlled taxonomy assignments grouped by `task_id`."""
    return (
        sa.select(
            TaskTaxonomyAssignment.task_id,
            sa.func.array_agg(
                sa.func.concat(
                    TaskTaxonomyAssignment.axis, ":", TaskTaxonomyAssignment.term_key
                )
            ).label("assigned"),
        )
        .where(TaskTaxonomyAssignment.taxonomy_version == TAXONOMY_REGISTRY.version)
        .group_by(TaskTaxonomyAssignment.task_id)
        .subquery("search_v2_assignments")
    )


def current_benchmark_snapshot_query(
    *, principal: Principal | None = None
) -> sa.Select[Any]:
    """Read-only SQL query for current canonical benchmark projection rows."""
    return _benchmark_query(include_signed_in_count=principal is not None)


def _benchmark_query(*, include_signed_in_count: bool) -> sa.Select[Any]:
    """Select current publications with the requested count columns."""
    signed_in_count: Any = (
        Publication.signed_in_scored_run_count
        if include_signed_in_count
        else sa.cast(sa.null(), sa.BigInteger).label("signed_in_scored_run_count")
    )
    return (
        sa.select(
            Publication.dataset_id,
            Publication.name,
            Dataset.org,
            Dataset.description,
            Publication.source_published_at,
            Publication.source_published_at_kind,
            Publication.source_published_at_source,
            signed_in_count,
            Publication.public_scored_run_count,
        )
        .join(Dataset, Dataset.dataset_id == Publication.dataset_id)
        .where(Publication.dataset_id.in_(current_publication_ids()))
        .order_by(Publication.name.asc(), Publication.dataset_id.asc())
    )


def current_membership_snapshot_query(
    *,
    principal: Principal | None = None,
    dataset_ids: Sequence[UUID] | None = None,
) -> sa.Select[Any]:
    """Read-only SQL query for current pinned membership edges, superseded included."""
    dataset_clause: sa.ColumnElement[bool]
    if dataset_ids is None:
        dataset_clause = Membership.dataset_id.in_(current_publication_ids())
    elif dataset_ids:
        dataset_clause = Membership.dataset_id.in_(list(dataset_ids))
    else:
        dataset_clause = sa.false()
    return (
        sa.select(
            Membership.dataset_id,
            Membership.task_id,
            Membership.task_digest,
            Membership.ordinal,
        )
        .select_from(Membership)
        .join(Task, member_task_join())
        .where(dataset_clause, visible_to(principal))
        .order_by(Membership.dataset_id.asc(), Membership.ordinal.asc())
    )


def task_snapshot_query(*, principal: Principal | None = None) -> sa.Select[Any]:
    """Read-only SQL query for visible task versions and matching metadata."""
    return _task_query(
        visible_to(principal),
        community=public_member() if principal is not None else sa.literal(False),
        fork=returned_fork() if principal is not None else sa.literal(False),
    )


def _task_query(
    visibility: sa.ColumnElement[bool],
    *,
    community: sa.ColumnElement[bool],
    fork: sa.ColumnElement[bool],
) -> sa.Select[Any]:
    """Join task versions to metadata and taxonomy under the supplied access rules."""
    assignments = _active_task_assignments()
    return (
        sa.select(
            Task.task_id,
            Task.digest,
            Task.org,
            Task.name,
            Task.title,
            Task.summary,
            Task.domain,
            Task.category,
            Task.difficulty,
            Task.tags,
            Task.app_slugs,
            Task.declared_agent_timeout_sec,
            Task.declared_mcp_servers,
            Task.visibility,
            Task.state,
            Task.superseded_by_task_id,
            TaskMetadataDocument.document,
            assignments.c.assigned,
            community.label("is_community_member"),
            fork.label("is_returned_fork"),
        )
        .outerjoin(
            TaskMetadataDocument,
            sa.and_(
                TaskMetadataDocument.task_id == Task.task_id,
                TaskMetadataDocument.digest == Task.digest,
            ),
        )
        .outerjoin(assignments, assignments.c.task_id == Task.task_id)
        .where(visibility)
        .order_by(Task.task_id.asc())
    )


def classify_task_visibility_scope(row: Any) -> VisibilityScope:
    """Classify one task row into its Search v2 visibility scope."""
    visibility = getattr(row, "visibility", None)
    if visibility == TaskVisibility.BENCHMARK:
        return VisibilityScope.PUBLIC_BENCHMARK
    if getattr(row, "is_community_member", False):
        return VisibilityScope.COMMUNITY_PUBLIC
    if (
        visibility == TaskVisibility.LISTED
        and getattr(row, "state", None) == ReviewState.ACCEPTED
    ):
        return VisibilityScope.PUBLIC_LISTED
    if visibility == TaskVisibility.PUBLIC_FORK or getattr(
        row, "is_returned_fork", False
    ):
        return VisibilityScope.PUBLIC_FORK
    return VisibilityScope.SCOPED_PRIVATE


async def read_search_v2_snapshot(
    session: AsyncSession,
    *,
    principal: Principal | None = None,
    include_run_times: bool = True,
) -> SearchV2Snapshot:
    """Read benchmarks, tasks, memberships, and run times on a caller session."""
    return await _read_snapshot(
        session,
        current_benchmark_snapshot_query(principal=principal),
        task_snapshot_query(principal=principal),
        principal=principal,
        include_run_times=include_run_times,
    )


async def read_search_v2_build_snapshot(session: AsyncSession) -> SearchV2Snapshot:
    """Include both publication counts and published Community tasks for indexing."""
    community = public_member()
    return await _read_snapshot(
        session,
        _benchmark_query(include_signed_in_count=True),
        _task_query(
            sa.or_(visible_to(None), community),
            community=community,
            fork=sa.literal(False),
        ),
        principal=None,
        include_run_times=True,
    )


async def _read_snapshot(
    session: AsyncSession,
    benchmarks_query: sa.Select[Any],
    tasks_query: sa.Select[Any],
    *,
    principal: Principal | None,
    include_run_times: bool,
) -> SearchV2Snapshot:
    """Project the selected rows with memberships and runtimes for the audience."""
    benchmark_rows = (await session.execute(benchmarks_query)).all()
    task_rows = (await session.execute(tasks_query)).all()
    dataset_ids = [row.dataset_id for row in benchmark_rows]
    membership_rows = (
        (
            await session.execute(
                current_membership_snapshot_query(
                    principal=principal, dataset_ids=dataset_ids
                )
            )
        ).all()
        if dataset_ids
        else []
    )
    runtime_keys = audience_keys(None) if principal is None else account_run_keys()
    runtimes: Mapping[UUID, RunTimes] = (
        await task_run_times(
            session, [row.task_id for row in task_rows], run_keys=runtime_keys
        )
        if include_run_times and task_rows
        else {}
    )
    benchmarks = tuple(project_benchmark_doc(row) for row in benchmark_rows)
    tasks = tuple(
        project_task_doc(
            row,
            metadata_document=row.document,
            assigned_taxonomy=parse_assigned_taxonomy(row.assigned),
            run_times=runtimes.get(row.task_id),
            visibility_scope=classify_task_visibility_scope(row),
        )
        for row in task_rows
    )
    memberships = tuple(
        project_membership_edge(
            row.dataset_id, row.task_id, row.task_digest, ordinal=row.ordinal
        )
        for row in membership_rows
    )
    return SearchV2Snapshot(benchmarks=benchmarks, tasks=tasks, memberships=memberships)


async def load_search_v2_snapshot(
    sessionmaker: async_sessionmaker[AsyncSession],
    *,
    principal: Principal | None = None,
    include_run_times: bool = True,
) -> SearchV2Snapshot:
    """Open one fresh `REPEATABLE READ READ ONLY` transaction and read a snapshot."""
    async with sessionmaker() as session, session.begin():
        await session.execute(
            sa.text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        )
        return await read_search_v2_snapshot(
            session,
            principal=principal,
            include_run_times=include_run_times,
        )
