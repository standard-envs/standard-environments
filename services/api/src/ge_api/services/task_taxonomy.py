"""Deterministic extraction and open-vocabulary task taxonomy resolution."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from difflib import SequenceMatcher
from typing import Any, Literal, cast

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.base import in_arrays, text_array
from ge_api.db.tables import (
    TaskTaxonomyAlias,
    TaskTaxonomySuggestion,
    TaskTaxonomyTerm,
)

TaxonomyKind = Literal["domain", "category"]

_KINDS: tuple[TaxonomyKind, ...] = ("domain", "category")
_SEPARATORS = re.compile(r"[-_\s]+")
_MARKED_TAG = re.compile(r"^(domain|category)\s*[:/]\s*(.+)$", re.IGNORECASE)
_README_HEADING = re.compile(
    r"^\s{0,3}(?:#{1,6}\s*)?(domain|category)\s*:\s*(.+?)\s*#*\s*$",
    re.IGNORECASE,
)
_MAX_TAXONOMY_LABEL_LENGTH = 100
_MAX_DESCRIPTION_SUBJECT_LENGTH = 64
_DATASET_DOMAIN_METADATA: dict[str, tuple[str, str]] = {
    "google/deepsearchqa": (
        "problem_category",
        "task.metadata.problem_category:deepsearchqa-domain",
    ),
    "openai/frontierscience": (
        "subject",
        "task.metadata.subject:frontierscience-domain",
    ),
    "scaleai/visualtoolbench": (
        "prompt_category",
        "task.metadata.prompt_category:visualtoolbench-domain",
    ),
}


@dataclass(frozen=True, slots=True)
class TaxonomyCandidate:
    raw_value: str
    source: str


@dataclass(frozen=True, slots=True)
class ExtractedTaxonomy:
    domain: TaxonomyCandidate | None
    category: TaxonomyCandidate | None


@dataclass(frozen=True, slots=True)
class TaxonomySuggestionDecision:
    kind: TaxonomyKind
    raw_value: str
    normalized_value: str
    proposed_key: str
    proposed_label: str
    reason: str
    source: str


@dataclass(frozen=True, slots=True)
class ResolvedTaxonomy:
    domain: str | None
    category: str | None
    suggestions: tuple[TaxonomySuggestionDecision, ...]


def normalize_taxonomy_key(value: str) -> str:
    """Collapse cosmetic spelling variants into one lookup key."""
    normalized = unicodedata.normalize("NFKC", value).casefold().strip()
    return _SEPARATORS.sub(" ", normalized)


def extract_taxonomy(
    task: dict[str, object],
    dataset: dict[str, object] | None,
    readmes: Mapping[str, str],
    dataset_id: str | None,
) -> ExtractedTaxonomy:
    """Select only explicitly marked domain and category evidence."""
    task_table = _mapping(task.get("task"))
    metadata = _mapping(task.get("metadata"))
    profile = _mapping(task.get("ge"))
    dataset_values = _dataset_values(dataset)
    tags = _marked_tags(metadata, task_table, profile)
    readme_values = _readme_taxonomy(readmes)
    readme_domain = readme_values.get("domain")
    readme_category = readme_values.get("category")
    normalized_dataset_id = (dataset_id or "").casefold()
    is_agencybench = normalized_dataset_id == "gair/agencybench"
    dataset_domain_field, dataset_domain_source = _DATASET_DOMAIN_METADATA.get(
        normalized_dataset_id,
        ("", "task.metadata.dataset-specific-domain"),
    )

    domain = _first_candidate(
        (metadata.get("domain"), "task.metadata.domain"),
        (profile.get("domain"), "task.ge.domain"),
        (metadata.get("sector"), "task.metadata.sector:domain"),
        *(
            ()
            if is_agencybench
            else ((metadata.get("upstream_domain"), "task.metadata.upstream_domain"),)
        ),
        *(
            ((metadata.get(dataset_domain_field), dataset_domain_source),)
            if dataset_domain_field
            else ()
        ),
        (_description_domain(task_table), "task.task.description:domain-prefix"),
        (dataset_values.get("domain"), "dataset.domain"),
        (tags.get("domain"), "task.tags.domain"),
        (
            readme_domain.raw_value if readme_domain is not None else None,
            readme_domain.source
            if readme_domain is not None
            else "readme.heading.domain",
        ),
    )
    category_candidates: list[tuple[object, str]] = [
        (metadata.get("category"), "task.metadata.category"),
        (profile.get("category"), "task.ge.category"),
        (metadata.get("occupation"), "task.metadata.occupation:category"),
        (metadata.get("upstream_category"), "task.metadata.upstream_category"),
    ]
    if is_agencybench:
        category_candidates.append(
            (
                metadata.get("upstream_domain"),
                "task.metadata.upstream_domain:agencybench-category",
            )
        )
    category_candidates.extend(
        [
            (dataset_values.get("category"), "dataset.category"),
            (tags.get("category"), "task.tags.category"),
            (
                readme_category.raw_value if readme_category is not None else None,
                readme_category.source
                if readme_category is not None
                else "readme.heading.category",
            ),
        ]
    )
    return ExtractedTaxonomy(
        domain=domain,
        category=_first_candidate(*category_candidates),
    )


async def resolve_taxonomy(
    session: AsyncSession,
    extracted: ExtractedTaxonomy,
    *,
    catalog_dataset_id: str | None,
    source_task_id: str | None,
    persist: bool,
) -> ResolvedTaxonomy:
    """Resolve exact terms and aliases while keeping near matches separate."""
    values: dict[TaxonomyKind, str | None] = {"domain": None, "category": None}
    suggestions: list[TaxonomySuggestionDecision] = []

    for kind in _KINDS:
        candidate = cast(TaxonomyCandidate | None, getattr(extracted, kind))
        if candidate is None:
            continue
        normalized = normalize_taxonomy_key(candidate.raw_value)
        if not normalized:
            continue

        terms = list(
            await session.scalars(
                sa.select(TaskTaxonomyTerm)
                .where(TaskTaxonomyTerm.kind == kind)
                .order_by(TaskTaxonomyTerm.normalized_key)
            )
        )
        by_key = {term.normalized_key: term for term in terms}
        exact = by_key.get(normalized)
        if exact is not None:
            values[kind] = exact.canonical_label
            continue

        alias = await session.scalar(
            sa.select(TaskTaxonomyAlias).where(
                TaskTaxonomyAlias.kind == kind,
                TaskTaxonomyAlias.normalized_alias == normalized,
            )
        )
        if alias is not None:
            target = by_key.get(alias.canonical_key)
            if target is None:  # pragma: no cover -- protected by the composite FK
                target = await session.get(
                    TaskTaxonomyTerm, (kind, alias.canonical_key)
                )
            if target is not None:
                values[kind] = target.canonical_label
                continue

        canonical_label = _canonical_label(candidate.raw_value)
        values[kind] = canonical_label
        close_terms = _close_terms(normalized, terms)

        if persist:
            session.add(
                TaskTaxonomyTerm(
                    kind=kind,
                    normalized_key=normalized,
                    canonical_label=canonical_label,
                )
            )
            await session.flush()

        for ratio, term in close_terms:
            decision = _suggestion(kind, candidate, normalized, ratio, term)
            suggestions.append(decision)
            if (
                persist
                and catalog_dataset_id is not None
                and source_task_id is not None
            ):
                await session.execute(
                    pg_insert(TaskTaxonomySuggestion)
                    .values(
                        kind=kind,
                        catalog_dataset_id=catalog_dataset_id,
                        source_task_id=source_task_id,
                        raw_value=candidate.raw_value,
                        normalized_value=normalized,
                        proposed_key=term.normalized_key,
                        reason=decision.reason,
                    )
                    .on_conflict_do_nothing(constraint="uq_taxonomy_suggestion")
                )

    if persist:
        await session.flush()
    return ResolvedTaxonomy(
        domain=values["domain"],
        category=values["category"],
        suggestions=tuple(suggestions),
    )


def _close_terms(
    normalized: str, terms: Iterable[TaskTaxonomyTerm]
) -> list[tuple[float, TaskTaxonomyTerm]]:
    """The terms at least 0.86 similar to *normalized*, closest first, then by key."""
    close: list[tuple[float, TaskTaxonomyTerm]] = []
    for term in terms:
        ratio = SequenceMatcher(None, normalized, term.normalized_key).ratio()
        if ratio >= 0.86:
            close.append((ratio, term))
    close.sort(key=lambda item: (-item[0], item[1].normalized_key))
    return close


def _suggestion(
    kind: TaxonomyKind,
    candidate: TaxonomyCandidate,
    normalized: str,
    ratio: float,
    term: TaskTaxonomyTerm,
) -> TaxonomySuggestionDecision:
    """The near-match decision proposing *term* for *candidate*'s raw value."""
    return TaxonomySuggestionDecision(
        kind=kind,
        raw_value=candidate.raw_value,
        normalized_value=normalized,
        proposed_key=term.normalized_key,
        proposed_label=term.canonical_label,
        reason=f"sequence_similarity:{ratio:.2f}",
        source=candidate.source,
    )


async def resolve_taxonomies(
    session: AsyncSession,
    requests: Sequence[tuple[ExtractedTaxonomy, str | None, str | None]],
    *,
    persist: bool,
) -> list[ResolvedTaxonomy]:
    """`resolve_taxonomy` for each `(extracted, catalog_dataset_id, source_task_id)` in
    order, reading the terms and the asked aliases once for the list."""
    asked = {
        (kind, key): None
        for extracted, _, _ in requests
        for kind in _KINDS
        if (candidate := cast(TaxonomyCandidate | None, getattr(extracted, kind)))
        and (key := normalize_taxonomy_key(candidate.raw_value))
    }
    by_key: dict[str, dict[str, TaskTaxonomyTerm]] = {kind: {} for kind in _KINDS}
    if asked:
        for term in await session.scalars(
            sa.select(TaskTaxonomyTerm)
            .where(TaskTaxonomyTerm.kind == sa.any_(text_array({k for k, _ in asked})))
            .order_by(TaskTaxonomyTerm.kind, TaskTaxonomyTerm.normalized_key)
        ):
            by_key[term.kind][term.normalized_key] = term
    missing = [(kind, key) for kind, key in asked if key not in by_key[kind]]
    aliases = (
        {
            (alias.kind, alias.normalized_alias): alias
            for alias in await session.scalars(
                sa.select(TaskTaxonomyAlias).where(
                    in_arrays(
                        (TaskTaxonomyAlias.kind, TaskTaxonomyAlias.normalized_alias),
                        text_array(kind for kind, _ in missing),
                        text_array(key for _, key in missing),
                    )
                )
            )
        }
        if missing
        else {}
    )
    rows: list[dict[str, str]] = []
    results: list[ResolvedTaxonomy] = []
    for extracted, catalog_dataset_id, source_task_id in requests:
        values: dict[TaxonomyKind, str | None] = {"domain": None, "category": None}
        suggestions: list[TaxonomySuggestionDecision] = []
        for kind in _KINDS:
            candidate = cast(TaxonomyCandidate | None, getattr(extracted, kind))
            normalized = (
                normalize_taxonomy_key(candidate.raw_value) if candidate else ""
            )
            if candidate is None or not normalized:
                continue
            terms = by_key[kind]
            if (exact := terms.get(normalized)) is not None:
                values[kind] = exact.canonical_label
                continue
            alias = aliases.get((kind, normalized))
            if alias is not None:
                target = terms.get(alias.canonical_key)
                if target is None:  # pragma: no cover -- protected by the composite FK
                    target = await session.get(
                        TaskTaxonomyTerm, (kind, alias.canonical_key)
                    )
                if target is not None:
                    values[kind] = target.canonical_label
                    continue
            canonical_label = _canonical_label(candidate.raw_value)
            close_terms = _close_terms(normalized, terms.values())
            if persist:
                term = TaskTaxonomyTerm(
                    kind=kind,
                    normalized_key=normalized,
                    canonical_label=canonical_label,
                )
                kept = await session.scalar(
                    pg_insert(TaskTaxonomyTerm)
                    .values(
                        kind=kind,
                        normalized_key=normalized,
                        canonical_label=canonical_label,
                    )
                    # The conflict target is the key alone: a label clash still raises.
                    .on_conflict_do_nothing(index_elements=["kind", "normalized_key"])
                    .returning(TaskTaxonomyTerm.canonical_label)
                )
                if kept is None:
                    # Another publish committed this term after the read, so it counts
                    # as found exact, as the per-pair read would have found it.
                    found = await session.get(
                        TaskTaxonomyTerm, (kind, normalized), populate_existing=True
                    )
                    assert found is not None
                    terms[normalized] = term = found
                    values[kind] = term.canonical_label
                    continue
                terms[normalized] = term
            values[kind] = canonical_label
            for ratio, near in close_terms:
                decision = _suggestion(kind, candidate, normalized, ratio, near)
                suggestions.append(decision)
                if (
                    persist
                    and catalog_dataset_id is not None
                    and source_task_id is not None
                ):
                    rows.append(
                        {
                            "kind": kind,
                            "catalog_dataset_id": catalog_dataset_id,
                            "source_task_id": source_task_id,
                            "raw_value": candidate.raw_value,
                            "normalized_value": normalized,
                            "proposed_key": near.normalized_key,
                            "reason": decision.reason,
                        }
                    )
        results.append(
            ResolvedTaxonomy(values["domain"], values["category"], tuple(suggestions))
        )
    if rows:
        # Bind one array per column, as `_supersede` does; a VALUES row per
        # suggestion would pass asyncpg's 32,767 binds at 4,682 suggestions.
        columns = list(rows[0])
        await session.execute(
            pg_insert(TaskTaxonomySuggestion)
            .from_select(
                columns,
                sa.select(
                    *(
                        sa.func.unnest(text_array(row[column] for row in rows))
                        for column in columns
                    )
                ),
            )
            .on_conflict_do_nothing(constraint="uq_taxonomy_suggestion")
        )
    if persist:
        await session.flush()
    return results


async def set_taxonomy_alias(
    session: AsyncSession,
    *,
    kind: TaxonomyKind,
    alias: str,
    canonical_label: str,
    created_by: str,
) -> TaskTaxonomyAlias:
    """Confirm one field-scoped alias for an existing canonical term."""
    canonical_key = normalize_taxonomy_key(canonical_label)
    term = await session.get(TaskTaxonomyTerm, (kind, canonical_key))
    if term is None:
        term = await session.scalar(
            sa.select(TaskTaxonomyTerm).where(
                TaskTaxonomyTerm.kind == kind,
                TaskTaxonomyTerm.canonical_label == canonical_label,
            )
        )
    if term is None:
        raise ValueError(f"unknown {kind} canonical label: {canonical_label}")
    normalized_alias = normalize_taxonomy_key(alias)
    existing = await session.get(TaskTaxonomyAlias, (kind, normalized_alias))
    if existing is not None:
        existing.canonical_key = term.normalized_key
        existing.created_by = created_by
        await session.flush()
        return existing
    row = TaskTaxonomyAlias(
        kind=kind,
        normalized_alias=normalized_alias,
        canonical_key=term.normalized_key,
        created_by=created_by,
    )
    session.add(row)
    await session.flush()
    return row


def _mapping(value: object) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _dataset_values(dataset: dict[str, object] | None) -> Mapping[str, Any]:
    if dataset is None:
        return {}
    table = _mapping(dataset.get("dataset"))
    metadata = _mapping(dataset.get("metadata"))
    return {
        kind: _first_taxonomy_label(
            dataset.get(kind), table.get(kind), metadata.get(kind)
        )
        for kind in _KINDS
    }


def _marked_tags(
    metadata: Mapping[str, Any],
    task_table: Mapping[str, Any],
    profile: Mapping[str, Any],
) -> dict[TaxonomyKind, str]:
    found: dict[TaxonomyKind, str] = {}
    for value in (
        *_string_list(metadata.get("tags")),
        *_string_list(task_table.get("keywords")),
        *_string_list(profile.get("tags")),
    ):
        match = _MARKED_TAG.fullmatch(value.strip())
        if match is None:
            continue
        kind = cast(TaxonomyKind, match.group(1).casefold())
        raw_value = _taxonomy_label(match.group(2))
        if raw_value is not None:
            found.setdefault(kind, raw_value)
    return found


def _readme_taxonomy(
    readmes: Mapping[str, str],
) -> dict[TaxonomyKind, TaxonomyCandidate]:
    found: dict[TaxonomyKind, TaxonomyCandidate] = {}
    for path in sorted(readmes):
        for line in readmes[path].splitlines():
            heading = _README_HEADING.fullmatch(line)
            if heading is not None:
                kind = cast(TaxonomyKind, heading.group(1).casefold())
                raw_value = _taxonomy_label(heading.group(2))
                if raw_value is not None:
                    found.setdefault(
                        kind,
                        TaxonomyCandidate(raw_value, f"readme.heading.{kind}:{path}"),
                    )
                continue
            cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
            if len(cells) != 2 or cells[0].casefold() not in _KINDS or not cells[1]:
                continue
            kind = cast(TaxonomyKind, cells[0].casefold())
            raw_value = _taxonomy_label(cells[1])
            if raw_value is None:
                continue
            found.setdefault(
                kind,
                TaxonomyCandidate(raw_value, f"readme.table.{kind}:{path}"),
            )
    return found


def _description_domain(task_table: Mapping[str, Any]) -> str | None:
    description = _first_string(task_table.get("description"))
    if description is None:
        return None
    domain, separator, remainder = description.partition(" / ")
    subject, subject_separator, _detail = remainder.partition(":")
    if (
        not separator
        or not subject_separator
        or len(subject.strip()) > _MAX_DESCRIPTION_SUBJECT_LENGTH
    ):
        return None
    return _taxonomy_label(domain)


def _first_candidate(*candidates: tuple[object, str]) -> TaxonomyCandidate | None:
    for value, source in candidates:
        raw_value = _taxonomy_label(value)
        if raw_value is not None:
            return TaxonomyCandidate(raw_value, source)
    return None


def _first_string(*values: object) -> str | None:
    for value in values:
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _first_taxonomy_label(*values: object) -> str | None:
    for value in values:
        label = _taxonomy_label(value)
        if label is not None:
            return label
    return None


def _taxonomy_label(value: object) -> str | None:
    label = _first_string(value)
    if label is None or len(label) > _MAX_TAXONOMY_LABEL_LENGTH:
        return None
    if "\n" in label or "\r" in label:
        return None
    return label


def _string_list(value: object) -> list[str]:
    if not isinstance(value, list):
        return []
    return [item.strip() for item in value if isinstance(item, str) and item.strip()]


def _canonical_label(value: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", value).strip().split())
