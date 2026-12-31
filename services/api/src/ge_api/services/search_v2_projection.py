"""Typed Search v2 field projection, normalization, and read-only snapshot loaders."""

from __future__ import annotations

import math
import re
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any, Literal, cast
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.base import text_array, uuid_array
from ge_api.db.tables import (
    BenchmarkSearchMetric,
    Dataset,
    Task,
    TaskMetadataDocument,
    TaskSearchMcp,
    TaskSearchMetric,
    TaskTaxonomyAssignment,
)
from ge_api.db.tables import (
    CanonicalDatasetPublication as Publication,
)
from ge_api.db.tables import (
    CanonicalDatasetTask as Membership,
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
from ge_core.harbor.attempt_outcome import EXCEPTION_MESSAGE_WHITESPACE
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Principal
from ge_core.task_taxonomy import TAXONOMY_REGISTRY, TaxonomyAxis
from ge_core.thread_work import shielded_thread

#: Split alphanumeric word runs across whitespace, underscores, punctuation, and NUL.
_TOKEN_PATTERN = re.compile(r"[^\W_]+", re.UNICODE)
#: Max UUIDs per metric lookup batch (2026-12-29 QA-REL-5109: 410k-task build).
_METRIC_LOOKUP_CHUNK_SIZE = 5_000
#: Taxonomy axes exposed as Benchmark and Task search filters in Search v2.
_FILTER_TAXONOMY_AXES: tuple[TaxonomyAxis, ...] = (
    TaxonomyAxis.DOMAIN,
    TaxonomyAxis.CAPABILITY,
)

EmpiricalMetricAudience = Literal["public", "signed_in"]
EmpiricalMetricSource = Literal["internal_ge", "public_leaderboard", "blended"]

#: Audiences stored in `task_search_metrics` and `benchmark_search_metrics`.
EMPIRICAL_METRIC_AUDIENCES: tuple[EmpiricalMetricAudience, ...] = (
    "public",
    "signed_in",
)
#: Allowed provenance labels for persisted empirical search metric rows.
EMPIRICAL_METRIC_SOURCES: frozenset[str] = frozenset(
    {"internal_ge", "public_leaderboard", "blended"}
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
    emp_runtime = registry.by_name(SearchSurface.TASK, "empirical_typical_runtime_sec")
    if emp_runtime and timeout and emp_runtime.provenance is timeout.provenance:
        raise ValueError(
            "empirical typical runtime and declared timeout must stay distinct"
        )
    declared_diff = registry.by_name(SearchSurface.TASK, "difficulty")
    emp_diff = registry.by_name(SearchSurface.TASK, "empirical_difficulty_band")
    if declared_diff and emp_diff and declared_diff.provenance is emp_diff.provenance:
        raise ValueError(
            "declared difficulty and empirical difficulty band must stay distinct"
        )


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
        _field(
            _B,
            "empirical_source",
            FieldRole.METADATA,
            _OBS,
            "benchmark_search_metrics.source",
        ),
        _field(
            _B,
            "empirical_model_count",
            FieldRole.NUMERIC,
            _OBS,
            "benchmark_search_metrics.model_count",
        ),
        _field(
            _B,
            "empirical_strongest_score",
            FieldRole.NUMERIC,
            _OBS,
            "benchmark_search_metrics.strongest_score",
        ),
        _field(
            _B,
            "empirical_weakest_score",
            FieldRole.NUMERIC,
            _OBS,
            "benchmark_search_metrics.weakest_score",
        ),
        _field(
            _B,
            "empirical_mean_score",
            FieldRole.NUMERIC,
            _OBS,
            "benchmark_search_metrics.mean_score",
        ),
        _field(
            _B,
            "empirical_difficulty_band",
            FieldRole.FACET,
            _OBS,
            "benchmark_search_metrics.difficulty_band",
        ),
        _field(
            _B,
            "empirical_typical_runtime_sec",
            FieldRole.NUMERIC,
            _OBS,
            "benchmark_search_metrics.typical_runtime_sec",
        ),
        _field(
            _B,
            "empirical_scored_task_count",
            FieldRole.NUMERIC,
            _OBS,
            "benchmark_search_metrics.scored_task_count",
        ),
        _field(
            _B,
            "empirical_total_task_count",
            FieldRole.NUMERIC,
            _OBS,
            "benchmark_search_metrics.total_task_count",
        ),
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
        _field(
            _T,
            "empirical_source",
            FieldRole.METADATA,
            _OBS,
            "task_search_metrics.source",
        ),
        _field(
            _T,
            "empirical_model_count",
            FieldRole.NUMERIC,
            _OBS,
            "task_search_metrics.model_count",
        ),
        _field(
            _T,
            "empirical_strongest_score",
            FieldRole.NUMERIC,
            _OBS,
            "task_search_metrics.strongest_score",
        ),
        _field(
            _T,
            "empirical_weakest_score",
            FieldRole.NUMERIC,
            _OBS,
            "task_search_metrics.weakest_score",
        ),
        _field(
            _T,
            "empirical_mean_score",
            FieldRole.NUMERIC,
            _OBS,
            "task_search_metrics.mean_score",
        ),
        _field(
            _T,
            "empirical_difficulty_band",
            FieldRole.FACET,
            _OBS,
            "task_search_metrics.difficulty_band",
        ),
        _field(
            _T,
            "empirical_typical_runtime_sec",
            FieldRole.NUMERIC,
            _OBS,
            "task_search_metrics.typical_runtime_sec",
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
class TaskEmpiricalMetrics:
    """Audience-scoped empirical scores and runtime for one exact task version."""

    source: EmpiricalMetricSource
    model_count: int
    strongest_score: float | None = None
    weakest_score: float | None = None
    mean_score: float | None = None
    difficulty_band: str | None = None
    typical_runtime_sec: float | None = None


@dataclass(frozen=True, slots=True)
class BenchmarkEmpiricalMetrics:
    """Audience-scoped empirical metrics and coverage for one canonical publication."""

    source: EmpiricalMetricSource
    model_count: int
    strongest_score: float | None = None
    weakest_score: float | None = None
    mean_score: float | None = None
    difficulty_band: str | None = None
    typical_runtime_sec: float | None = None
    scored_task_count: int = 0
    total_task_count: int = 0


def empirical_metric_audience(
    principal: Principal | None,
) -> EmpiricalMetricAudience:
    """Map viewer identity to `public` (anonymous) or `signed_in` metrics."""
    return "public" if principal is None else "signed_in"


def _require_empirical_audience(audience: str) -> EmpiricalMetricAudience:
    """Validate an empirical metrics audience name against stored CHECK values."""
    if audience not in EMPIRICAL_METRIC_AUDIENCES:
        raise ValueError(f"unknown empirical metric audience: {audience!r}")
    return cast(EmpiricalMetricAudience, audience)


def _require_empirical_source(source: object) -> EmpiricalMetricSource:
    """Validate an empirical metrics source label against stored CHECK values."""
    cleaned = _clean_optional(source)
    if cleaned is None or cleaned not in EMPIRICAL_METRIC_SOURCES:
        raise ValueError(f"unknown empirical metric source: {source!r}")
    return cast(EmpiricalMetricSource, cleaned)


def _optional_finite_score(value: object, name: str) -> float | None:
    """Coerce an optional score in `[0, 1]` to `float` or reject invalid values."""
    if value is None:
        return None
    score = float(cast(float | int, value))
    if not math.isfinite(score) or score < 0.0 or score > 1.0:
        raise ValueError(f"invalid {name}: {value!r}")
    return score


def _optional_positive_runtime(value: object) -> float | None:
    """Coerce an optional measured runtime to a positive finite `float`."""
    if value is None:
        return None
    seconds = float(cast(float | int, value))
    if not math.isfinite(seconds) or seconds <= 0.0:
        raise ValueError(f"invalid empirical typical_runtime_sec: {value!r}")
    return seconds


def _validate_empirical_core(
    metrics: Any,
) -> tuple[
    EmpiricalMetricSource,
    int,
    float | None,
    float | None,
    float | None,
    str | None,
    float | None,
]:
    """Validate shared empirical metric columns against the storage CHECK contract."""
    source = _require_empirical_source(metrics.source)
    model_count = int(metrics.model_count)
    strongest = _optional_finite_score(
        metrics.strongest_score, "empirical_strongest_score"
    )
    weakest = _optional_finite_score(metrics.weakest_score, "empirical_weakest_score")
    mean = _optional_finite_score(metrics.mean_score, "empirical_mean_score")
    band = _clean_optional(metrics.difficulty_band)
    runtime = _optional_positive_runtime(metrics.typical_runtime_sec)
    if model_count == 0:
        if any(v is not None for v in (strongest, weakest, mean, band)) or (
            runtime is None
        ):
            raise ValueError(
                "runtime-only empirical metrics require null scores/band and runtime"
            )
    elif model_count >= 1:
        if (
            strongest is None
            or weakest is None
            or mean is None
            or not (weakest <= mean <= strongest)
        ):
            raise ValueError(
                "scored empirical metrics require ordered weakest <= mean <= strongest"
            )
    else:
        raise ValueError(f"invalid empirical model_count: {model_count!r}")
    return source, model_count, strongest, weakest, mean, band, runtime


def _coerce_task_empirical_metrics(
    metrics: TaskEmpiricalMetrics | Any,
) -> TaskEmpiricalMetrics:
    """Validate and normalize one task empirical metrics object or SQL row."""
    source, model_count, strongest, weakest, mean, band, runtime = (
        _validate_empirical_core(metrics)
    )
    return TaskEmpiricalMetrics(
        source=source,
        model_count=model_count,
        strongest_score=strongest,
        weakest_score=weakest,
        mean_score=mean,
        difficulty_band=band,
        typical_runtime_sec=runtime,
    )


def _coerce_benchmark_empirical_metrics(
    metrics: BenchmarkEmpiricalMetrics | Any,
) -> BenchmarkEmpiricalMetrics:
    """Validate and normalize one benchmark empirical metrics object or SQL row."""
    source, model_count, strongest, weakest, mean, band, runtime = (
        _validate_empirical_core(metrics)
    )
    scored = int(metrics.scored_task_count)
    total = int(metrics.total_task_count)
    if scored < 0 or scored > total:
        raise ValueError(f"invalid empirical task coverage: {scored!r} of {total!r}")
    return BenchmarkEmpiricalMetrics(
        source=source,
        model_count=model_count,
        strongest_score=strongest,
        weakest_score=weakest,
        mean_score=mean,
        difficulty_band=band,
        typical_runtime_sec=runtime,
        scored_task_count=scored,
        total_task_count=total,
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
    empirical_source: EmpiricalMetricSource | None = None
    empirical_model_count: int | None = None
    empirical_strongest_score: float | None = None
    empirical_weakest_score: float | None = None
    empirical_mean_score: float | None = None
    empirical_difficulty_band: str | None = None
    empirical_typical_runtime_sec: float | None = None
    empirical_scored_task_count: int | None = None
    empirical_total_task_count: int | None = None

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
    empirical_source: EmpiricalMetricSource | None = None
    empirical_model_count: int | None = None
    empirical_strongest_score: float | None = None
    empirical_weakest_score: float | None = None
    empirical_mean_score: float | None = None
    empirical_difficulty_band: str | None = None
    empirical_typical_runtime_sec: float | None = None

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
            "empirical_difficulty_band": (
                (self.empirical_difficulty_band,)
                if self.empirical_difficulty_band
                else ()
            ),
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
    empirical_metrics: BenchmarkEmpiricalMetrics | None = None,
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
    empirical = (
        _coerce_benchmark_empirical_metrics(empirical_metrics)
        if empirical_metrics is not None
        else None
    )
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
        empirical_source=empirical.source if empirical is not None else None,
        empirical_model_count=empirical.model_count if empirical is not None else None,
        empirical_strongest_score=(
            empirical.strongest_score if empirical is not None else None
        ),
        empirical_weakest_score=(
            empirical.weakest_score if empirical is not None else None
        ),
        empirical_mean_score=empirical.mean_score if empirical is not None else None,
        empirical_difficulty_band=(
            empirical.difficulty_band if empirical is not None else None
        ),
        empirical_typical_runtime_sec=(
            empirical.typical_runtime_sec if empirical is not None else None
        ),
        empirical_scored_task_count=(
            empirical.scored_task_count if empirical is not None else None
        ),
        empirical_total_task_count=(
            empirical.total_task_count if empirical is not None else None
        ),
    )


def project_task_doc(
    task: Any,
    *,
    metadata_document: Mapping[str, Any] | None = None,
    assigned_taxonomy: Mapping[TaxonomyAxis, Sequence[str]] | None = None,
    run_times: RunTimes | None = None,
    empirical_metrics: TaskEmpiricalMetrics | None = None,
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
    empirical = (
        _coerce_task_empirical_metrics(empirical_metrics)
        if empirical_metrics is not None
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
        empirical_source=empirical.source if empirical is not None else None,
        empirical_model_count=empirical.model_count if empirical is not None else None,
        empirical_strongest_score=(
            empirical.strongest_score if empirical is not None else None
        ),
        empirical_weakest_score=(
            empirical.weakest_score if empirical is not None else None
        ),
        empirical_mean_score=empirical.mean_score if empirical is not None else None,
        empirical_difficulty_band=(
            empirical.difficulty_band if empirical is not None else None
        ),
        empirical_typical_runtime_sec=(
            empirical.typical_runtime_sec if empirical is not None else None
        ),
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


def _active_task_assignments(
    task_ids: sa.BindParameter[list[UUID]] | None,
) -> sa.Subquery:
    """Active controlled taxonomy assignments grouped by `task_id`."""
    statement = (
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
    )
    if task_ids is not None:
        statement = statement.where(TaskTaxonomyAssignment.task_id == sa.any_(task_ids))
    return statement.subquery("search_v2_assignments")


def current_benchmark_snapshot_query(
    *, principal: Principal | None = None
) -> sa.Select[Any]:
    """Read-only SQL query for current canonical benchmark projection rows."""
    return _benchmark_query(include_signed_in_count=principal is not None)


def build_benchmark_snapshot_query() -> sa.Select[Any]:
    """Read-only SQL query for shared Search v2 benchmark index builds."""
    return _benchmark_query(include_signed_in_count=True)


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


def task_snapshot_query(
    *,
    principal: Principal | None = None,
    assignment_task_ids: sa.BindParameter[list[UUID]] | None = None,
) -> sa.Select[Any]:
    """Read-only SQL query for visible task versions and matching metadata."""
    return _task_query(
        visible_to(principal),
        assignment_task_ids=assignment_task_ids,
        community=public_member() if principal is not None else sa.literal(False),
        fork=returned_fork() if principal is not None else sa.literal(False),
    )


def build_task_snapshot_query() -> sa.Select[Any]:
    """Read-only SQL query for shared Search v2 task index builds."""
    community = public_member()
    return _task_query(
        sa.or_(visible_to(None), community),
        community=community,
        fork=sa.literal(False),
    )


def zero_task_snapshot_query(task_ids: Collection[UUID]) -> sa.Select[Any]:
    """Read a writer-selected batch of pinned or key-protected task versions."""
    ids = uuid_array(task_ids)
    return (
        _task_query(
            Task.task_id == sa.any_(ids),
            community=sa.literal(False),
            fork=sa.literal(False),
            assignment_task_ids=ids,
        )
        .add_columns(TaskSearchMcp.names)
        .outerjoin_from(
            Task,
            TaskSearchMcp,
            sa.and_(
                TaskSearchMcp.task_id == Task.task_id,
                TaskSearchMcp.digest == Task.digest,
            ),
        )
    )


def _task_query(
    visibility: sa.ColumnElement[bool],
    *,
    community: sa.ColumnElement[bool],
    fork: sa.ColumnElement[bool],
    assignment_task_ids: sa.BindParameter[list[UUID]] | None = None,
) -> sa.Select[Any]:
    """Join task versions to metadata and taxonomy under the supplied access rules."""
    assignments = _active_task_assignments(assignment_task_ids)
    document = TaskMetadataDocument.document
    # Ranked batches need only the sections consumed by project_task_doc.
    metadata = (
        sa.func.jsonb_build_object(
            "judgment",
            document["judgment"],
            "declared",
            document["declared"],
            "mcp",
            document["mcp"],
        ).label("document")
        if assignment_task_ids is not None
        else document
    )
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
            metadata,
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


async def load_benchmark_search_metrics_for_audience(
    session: AsyncSession,
    dataset_ids: Collection[UUID],
    *,
    audience: EmpiricalMetricAudience,
) -> dict[UUID, BenchmarkEmpiricalMetrics]:
    """Batch-load persisted benchmark empirical metrics for one audience."""
    resolved_audience = _require_empirical_audience(audience)
    expected_ids = set(dataset_ids)
    if not expected_ids:
        return {}
    unique_ids = sorted(expected_ids)
    found: dict[UUID, BenchmarkEmpiricalMetrics] = {}
    for start in range(0, len(unique_ids), _METRIC_LOOKUP_CHUNK_SIZE):
        chunk = unique_ids[start : start + _METRIC_LOOKUP_CHUNK_SIZE]
        statement = sa.select(
            BenchmarkSearchMetric.dataset_id,
            BenchmarkSearchMetric.source,
            BenchmarkSearchMetric.model_count,
            BenchmarkSearchMetric.strongest_score,
            BenchmarkSearchMetric.weakest_score,
            BenchmarkSearchMetric.mean_score,
            BenchmarkSearchMetric.difficulty_band,
            BenchmarkSearchMetric.typical_runtime_sec,
            BenchmarkSearchMetric.scored_task_count,
            BenchmarkSearchMetric.total_task_count,
        ).where(
            BenchmarkSearchMetric.audience == resolved_audience,
            BenchmarkSearchMetric.dataset_id == sa.any_(uuid_array(chunk)),
        )
        rows = (await session.execute(statement)).all()
        for row in rows:
            if row.dataset_id not in expected_ids:
                continue
            found[row.dataset_id] = _coerce_benchmark_empirical_metrics(row)
    return found


async def task_ids_in_bands(
    session: AsyncSession,
    principal: Principal | None,
    bands: tuple[str, ...],
    *,
    scope: sa.ColumnElement[bool] | None = None,
) -> set[UUID]:
    """Narrow candidates to visible versions with a current viewer-specific band."""
    metric = TaskSearchMetric
    # _clean_optional drops empty bands and PostgreSQL text cannot contain NUL.
    selected = text_array(band for band in bands if band and "\x00" not in band)
    trimmed = sa.func.btrim(metric.difficulty_band, EXCEPTION_MESSAGE_WHITESPACE)
    statement = (
        sa.select(metric.task_id)
        .join(
            Task, sa.and_(Task.task_id == metric.task_id, Task.digest == metric.digest)
        )
        .where(
            metric.audience == empirical_metric_audience(principal),
            trimmed == sa.any_(selected),
            visible_to(principal),
        )
    )
    if scope is not None:
        statement = statement.where(scope)
    result = await session.execute(statement)
    return await shielded_thread(set, result.scalars())


async def load_task_search_metrics_for_audience(
    session: AsyncSession,
    task_keys: Collection[tuple[UUID, str]],
    *,
    audience: EmpiricalMetricAudience,
) -> dict[tuple[UUID, str], TaskEmpiricalMetrics]:
    """Batch-load task empirical metrics matching exact `(task_id, digest)` pairs."""
    resolved_audience = _require_empirical_audience(audience)
    if not task_keys:
        return {}

    def lookup_keys() -> tuple[set[tuple[UUID, str]], list[UUID]]:
        """Deduplicate and order version keys off the request loop."""
        keys = {(task_id, str(digest)) for task_id, digest in task_keys}
        return keys, sorted({task_id for task_id, _ in keys})

    expected_keys, unique_ids = await shielded_thread(lookup_keys)
    found: dict[tuple[UUID, str], TaskEmpiricalMetrics] = {}

    def collect(rows: Sequence[sa.Row[Any]]) -> None:
        """Validate and index this batch without retaining other versions."""
        for row in rows:
            key = (row.task_id, str(row.digest))
            if key in expected_keys:
                found[key] = _coerce_task_empirical_metrics(row)

    for start in range(0, len(unique_ids), _METRIC_LOOKUP_CHUNK_SIZE):
        chunk = unique_ids[start : start + _METRIC_LOOKUP_CHUNK_SIZE]
        statement = sa.select(
            TaskSearchMetric.task_id,
            TaskSearchMetric.digest,
            TaskSearchMetric.source,
            TaskSearchMetric.model_count,
            TaskSearchMetric.strongest_score,
            TaskSearchMetric.weakest_score,
            TaskSearchMetric.mean_score,
            TaskSearchMetric.difficulty_band,
            TaskSearchMetric.typical_runtime_sec,
        ).where(
            TaskSearchMetric.audience == resolved_audience,
            TaskSearchMetric.task_id == sa.any_(uuid_array(chunk)),
        )
        await shielded_thread(collect, (await session.execute(statement)).all())
    return found


async def read_search_v2_snapshot(
    session: AsyncSession,
    *,
    principal: Principal | None = None,
    include_run_times: bool = True,
) -> SearchV2Snapshot:
    """Read benchmarks, tasks, memberships, runtimes, and viewer metrics."""
    return await _read_snapshot(
        session,
        current_benchmark_snapshot_query(principal=principal),
        task_snapshot_query(principal=principal),
        principal=principal,
        metric_audience=empirical_metric_audience(principal),
        include_run_times=include_run_times,
    )


async def read_search_v2_build_snapshot(session: AsyncSession) -> SearchV2Snapshot:
    """Index public rollups and both publication counts. Read raw timings live."""
    return await _read_snapshot(
        session,
        build_benchmark_snapshot_query(),
        build_task_snapshot_query(),
        principal=None,
        metric_audience="public",
        include_run_times=False,
    )


def _project_snapshot(
    benchmark_rows: Sequence[Any],
    task_rows: Sequence[Any],
    membership_rows: Sequence[Any],
    benchmark_metrics: Mapping[UUID, BenchmarkEmpiricalMetrics],
    task_metrics: Mapping[tuple[UUID, str], TaskEmpiricalMetrics],
    runtimes: Mapping[UUID, RunTimes],
) -> SearchV2Snapshot:
    """Project loaded SQL rows into an immutable `SearchV2Snapshot` off-loop."""
    benchmarks = tuple(
        project_benchmark_doc(
            row, empirical_metrics=benchmark_metrics.get(row.dataset_id)
        )
        for row in benchmark_rows
    )
    tasks = tuple(
        project_task_doc(
            row,
            metadata_document=row.document,
            assigned_taxonomy=parse_assigned_taxonomy(row.assigned),
            run_times=runtimes.get(row.task_id),
            empirical_metrics=task_metrics.get((row.task_id, str(row.digest))),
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


async def _read_snapshot(
    session: AsyncSession,
    benchmarks_query: sa.Select[Any],
    tasks_query: sa.Select[Any],
    *,
    principal: Principal | None,
    metric_audience: EmpiricalMetricAudience,
    include_run_times: bool,
) -> SearchV2Snapshot:
    """Project selected rows with memberships, runtimes, and audience metrics."""
    resolved_audience = _require_empirical_audience(metric_audience)
    if principal is None and resolved_audience != "public":
        raise ValueError("anonymous snapshots may read only public empirical metrics")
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
    benchmark_metrics = await load_benchmark_search_metrics_for_audience(
        session, dataset_ids, audience=resolved_audience
    )
    task_keys = [(row.task_id, str(row.digest)) for row in task_rows]
    task_metrics = await load_task_search_metrics_for_audience(
        session, task_keys, audience=resolved_audience
    )
    runtime_keys = audience_keys(None) if principal is None else account_run_keys()
    runtimes: Mapping[UUID, RunTimes] = (
        await task_run_times(
            session, [row.task_id for row in task_rows], run_keys=runtime_keys
        )
        if include_run_times and task_rows
        else {}
    )
    return await shielded_thread(
        _project_snapshot,
        benchmark_rows,
        task_rows,
        membership_rows,
        benchmark_metrics,
        task_metrics,
        runtimes,
    )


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
