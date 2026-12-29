"""Rank and page authorized Search v2 matches from one leased index pair."""

import hashlib
import hmac
import json
import math
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import asdict, dataclass
from fractions import Fraction
from typing import Any, Literal
from uuid import UUID

import sqlalchemy as sa
import tantivy
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.base import uuid_array
from ge_api.db.tables import Task
from ge_api.services.dataset_filters import (
    controlled_filter_keys,
    current_publication_ids,
)
from ge_api.services.run_visibility import account_run_keys, audience_keys
from ge_api.services.search_v2_projection import (
    SEARCH_V2_FIELD_REGISTRY,
    FieldRole,
    ParsedSearchQuery,
    SearchSurface,
    VisibilityScope,
    current_membership_snapshot_query,
    parse_assigned_taxonomy,
    parse_search_query,
    project_task_doc,
    task_snapshot_query,
)
from ge_api.services.search_v2_reader import SearchV2Holder, SearchV2RequestRevision
from ge_api.services.task_access import public_member, visible_to
from ge_api.services.task_run_times import RunTimes, task_run_times
from ge_core.ports.identity import Principal
from ge_core.task_taxonomy import TaxonomyAxis
from ge_core.thread_work import shielded_thread

type _TaskKey = tuple[UUID, str]
type _Members = dict[UUID, set[_TaskKey]]
type _Facets = dict[str, dict[str | float, int]]
type _Hit = BenchmarkHit | TaskHit

_TAXONOMY = {TaxonomyAxis.DOMAIN: "domains", TaxonomyAxis.CAPABILITY: "capabilities"}
_AXES = ("apps", "mcps", *_TAXONOMY.values(), "difficulty")
_TEXT = {
    surface: tuple(
        field
        for field in SEARCH_V2_FIELD_REGISTRY.for_surface(surface)
        if field.role is FieldRole.TEXT
    )
    for surface in SearchSurface
}
_TITLE_PHRASE_BOOST = 12.0
_ORDER = "relevance-v1"


@dataclass(frozen=True, slots=True)
class SearchV2Query:
    """Select a surface, optional publication and evidence required on one task."""

    surface: SearchSurface
    q: str = ""
    dataset_id: UUID | None = None
    apps: tuple[str, ...] = ()
    mcps: tuple[str, ...] = ()
    domains: tuple[str, ...] = ()
    capabilities: tuple[str, ...] = ()
    difficulty: tuple[str, ...] = ()
    min_runtime_sec: float | None = None
    max_runtime_sec: float | None = None


@dataclass(frozen=True, slots=True)
class MatchReason:
    """Identify the strongest evidence and the contributing search fields."""

    kind: Literal["exact", "prefix", "coverage", "direct", "member", "task", "filter"]
    fields: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class TaskHit:
    """An exact task version with its viewer's measured runtime."""

    task_id: UUID
    digest: str
    score: float
    reason: MatchReason
    runtime: RunTimes | None


@dataclass(frozen=True, slots=True)
class BenchmarkHit:
    """One current publication and the visible membership behind its rank."""

    dataset_id: UUID
    matching_task_count: int
    visible_member_count: int
    reason: MatchReason


@dataclass(frozen=True, slots=True)
class SearchV2Page:
    """A ranked slice with full-result counts and the request revision."""

    items: tuple[_Hit, ...]
    total: int
    facets: _Facets
    revision: SearchV2RequestRevision
    next_cursor: str | None


class InvalidSearchCursor(ValueError):
    """Restart pagination when the search or its authorized order changes."""


def _selections(query: SearchV2Query) -> dict[str, tuple[str, ...]]:
    """Convert controlled labels to keys without folding case on literal facets."""
    selected = {name: getattr(query, name) for name in _AXES if getattr(query, name)}
    for axis, name in _TAXONOMY.items():
        if name in selected:
            selected[name] = controlled_filter_keys(axis, selected[name])
    return selected


def _index_matches(
    index: tantivy.Index,
    surface: SearchSurface,
    parsed: ParsedSearchQuery,
    selected: dict[str, tuple[str, ...]],
) -> Iterable[tuple[UUID, tantivy.Document]]:
    """Fetch complete candidates by fast ID without scoring the shared corpus."""
    searcher = index.searcher()
    if not searcher.num_docs:
        return
    schema = index.schema
    words = []
    for word in parsed.unique_tokens:
        fields = [
            (
                tantivy.Occur.Should,
                tantivy.Query.regex_query(schema, field.name, f".*{word}.*")
                if field.embedded_searchable
                else tantivy.Query.term_query(schema, field.name, word),
            )
            for field in _TEXT[surface]
        ]
        words.append((tantivy.Occur.Must, tantivy.Query.boolean_query(fields)))
    text = tantivy.Query.boolean_query(words) if words else tantivy.Query.all_query()
    if surface is SearchSurface.TASK and parsed.matched_taxonomy_terms:
        text = text.or_should_match(
            *(
                tantivy.Query.term_query(schema, _TAXONOMY[axis], key, "basic")
                for axis, key in parsed.matched_taxonomy_terms
            )
        )
    if selected:
        text = text.and_must_match(
            *(
                tantivy.Query.term_set_query(schema, axis, values)
                for axis, values in selected.items()
            )
        )
    identity = "task_id" if surface is SearchSurface.TASK else "dataset_id"
    hits = searcher.search(
        text, limit=searcher.num_docs, count=False, order_by_field=identity
    ).hits
    for key, address in hits:
        yield UUID(key), searcher.doc(address)


def _task_candidates(
    index: tantivy.Index,
    parsed: ParsedSearchQuery,
    selected: dict[str, tuple[str, ...]],
) -> set[_TaskKey]:
    """Keep the indexed digest alongside the ID for the subsequent live join."""
    return {
        (key, str(doc.get_first("digest")))
        for key, doc in _index_matches(index, SearchSurface.TASK, parsed, selected)
    }


def _direct_fields(
    index: tantivy.Index, parsed: ParsedSearchQuery, allowed: set[UUID]
) -> dict[UUID, dict[str, str]]:
    """Read normalized Benchmark fields for direct matches still current."""
    return {
        key: {
            field.name: str(doc.get_first(field.name) or "")
            for field in _TEXT[SearchSurface.BENCHMARK]
        }
        for key, doc in _index_matches(index, SearchSurface.BENCHMARK, parsed, {})
        if key in allowed
    }


async def _memberships(
    session: AsyncSession, principal: Principal | None, dataset_id: UUID | None
) -> _Members:
    """Include current publications with zero visible members for direct matches."""
    current = set(await session.scalars(current_publication_ids()))
    if dataset_id is not None:
        current.intersection_update((dataset_id,))
    members: _Members = {key: set() for key in current}
    if members:
        pins = await session.execute(
            current_membership_snapshot_query(
                principal=principal, dataset_ids=list(current)
            )
        )
        for row in pins.all():
            if row.dataset_id in members:
                members[row.dataset_id].add((row.task_id, row.task_digest))
    return members


async def _authorized_rows(
    session: AsyncSession,
    principal: Principal | None,
    candidates: set[_TaskKey],
    pins: set[_TaskKey] | None,
) -> Sequence[sa.Row[Any]]:
    """Load current evidence under visible_to, including viewer-only versions."""
    shared = Task.task_id == sa.any_(uuid_array(key for key, _ in candidates))
    # The shared writer excludes versions outside its anonymous and Community sets.
    if principal is not None:
        shared = sa.or_(shared, ~sa.or_(visible_to(None), public_member()))
    statement = task_snapshot_query(principal=principal).where(shared)
    if pins is not None:
        statement = statement.where(
            Task.task_id == sa.any_(uuid_array(key for key, _ in pins))
        )
    return (await session.execute(statement)).all()


@dataclass(frozen=True, slots=True)
class _Evidence:
    """Field lengths and term frequencies for one qualifying record."""

    lengths: dict[str, int]
    frequencies: dict[tuple[str, str], int]
    phrase: bool
    fields: tuple[str, ...]


def _evidence(
    surface: SearchSurface,
    parsed: ParsedSearchQuery,
    fields: dict[str, str],
    facets: dict[str, tuple[str, ...]],
) -> _Evidence | None:
    """Check the full conjunction or one controlled subject on this record."""
    lengths: dict[str, int] = {}
    frequencies: dict[tuple[str, str], int] = {}
    matched: dict[str, None] = {}
    for field in _TEXT[surface]:
        tokens = fields[field.name].split()
        lengths[field.name] = len(tokens)
        for word in parsed.unique_tokens:
            count = (
                sum(word in token for token in tokens)
                if field.embedded_searchable
                else tokens.count(word)
            )
            if count:
                frequencies[field.name, word] = count
                matched[field.name] = None
    subjects = [
        _TAXONOMY[axis]
        for axis, key in parsed.matched_taxonomy_terms
        if key in facets.get(_TAXONOMY[axis], ())
    ]
    if not subjects and len({word for _, word in frequencies}) != len(
        parsed.unique_tokens
    ):
        return None
    for name in subjects:
        matched[name] = None
    phrase = (
        len(parsed.tokens) > 1 and f" {parsed.normalized} " in f" {fields['title']} "
    )
    return _Evidence(lengths, frequencies, phrase, tuple(matched))


def _scores[K](surface: SearchSurface, matches: dict[K, _Evidence]) -> dict[K, float]:
    """Compute field-weighted BM25 using the authorized match pool's statistics."""
    lengths: Counter[str] = Counter()
    documents: Counter[tuple[str, str]] = Counter()
    for match in matches.values():
        lengths.update(match.lengths)
        documents.update(match.frequencies.keys())
    boosts = {spec.name: spec.boost for spec in _TEXT[surface]}
    size = len(matches)
    k1, b = 1.2, 0.75
    scores = {}
    for key, match in matches.items():
        score = _TITLE_PHRASE_BOOST if match.phrase else 0.0
        for (field, word), tf in match.frequencies.items():
            df = documents[field, word]
            idf = math.log1p((size - df + 0.5) / (df + 0.5))
            length_ratio = match.lengths[field] * size / lengths[field]
            weight = (k1 + 1) * tf / (tf + k1 * (1 - b + b * length_ratio))
            score += boosts[field] * idf * weight
        scores[key] = score
    return scores


@dataclass(frozen=True, slots=True)
class _Match:
    """Authorized task text evidence and exact facet values."""

    evidence: _Evidence
    values: dict[str, tuple[str, ...]]


def _matching_tasks(
    rows: Sequence[sa.Row[Any]],
    candidates: set[_TaskKey],
    pins: set[_TaskKey] | None,
    parsed: ParsedSearchQuery,
    selected: dict[str, tuple[str, ...]],
) -> dict[_TaskKey, _Match]:
    """Verify indexed versions and test viewer-only tasks on the same axes."""
    matches = {}
    for row in rows:
        key = (row.task_id, row.digest)
        if pins is not None:
            if key not in pins:
                continue
        elif row.superseded_by_task_id is not None:
            continue
        doc = project_task_doc(
            row,
            metadata_document=row.document,
            assigned_taxonomy=parse_assigned_taxonomy(row.assigned),
        )
        if (
            doc.visibility_scope
            in (VisibilityScope.PUBLIC_BENCHMARK, VisibilityScope.COMMUNITY_PUBLIC)
            and doc.key not in candidates
        ):
            continue
        values = doc.projected_facet_values()
        if any(set(terms).isdisjoint(values[axis]) for axis, terms in selected.items()):
            continue
        evidence = _evidence(
            SearchSurface.TASK, parsed, doc.projected_text_fields(), values
        )
        if evidence is not None:
            matches[doc.key] = _Match(evidence, values)
    return matches


def _in_range(query: SearchV2Query, runtime: RunTimes | None) -> bool:
    """Apply inclusive bounds only to measured medians."""
    low, high = query.min_runtime_sec, query.max_runtime_sec
    if low is None and high is None:
        return True
    if runtime is None or runtime.median_seconds is None:
        return False
    seconds = runtime.median_seconds
    return (low is None or low <= seconds) and (high is None or seconds <= high)


def _count_facets(
    counts: _Facets,
    tasks: Iterable[_TaskKey],
    matches: dict[_TaskKey, _Match],
    times: dict[UUID, RunTimes],
) -> None:
    """Count one task or one publication at most once per value."""
    values: set[tuple[str, str | float]] = set()
    for key in tasks:
        for axis in _AXES:
            values.update((axis, value) for value in matches[key].values[axis])
        runtime = times.get(key[0])
        if runtime is not None and runtime.median_seconds is not None:
            values.add(("runtime", runtime.median_seconds))
    for axis, value in values:
        counts[axis][value] = counts[axis].get(value, 0) + 1


def _title_tier(
    fields: dict[str, str], parsed: ParsedSearchQuery, evidence: _Evidence
) -> tuple[int, MatchReason]:
    """Prefer an exact title or basename, then prefix and full word coverage."""
    if parsed.is_empty:
        return 3, MatchReason("filter")
    titles = (fields["title"], fields["basename"])
    if parsed.normalized in titles:
        return 0, MatchReason("exact", evidence.fields)
    if any(title.startswith(parsed.normalized) for title in titles):
        return 1, MatchReason("prefix", evidence.fields)
    if any(set(parsed.unique_tokens).issubset(title.split()) for title in titles):
        return 2, MatchReason("coverage", evidence.fields)
    return 3, MatchReason("direct", evidence.fields)


def _benchmarks(
    members: _Members,
    fields: dict[UUID, dict[str, str]],
    parsed: ParsedSearchQuery,
    filtered: bool,
    matches: dict[_TaskKey, _Match],
    scores: dict[_TaskKey, float],
    times: dict[UUID, RunTimes],
    facets: _Facets,
) -> list[_Hit]:
    """Rank publications by their strongest evidence and visible matching share."""
    groups = {parent: keys.intersection(matches) for parent, keys in members.items()}
    direct = {
        parent: evidence
        for parent, values in fields.items()
        if (not filtered or groups[parent])
        and (evidence := _evidence(SearchSurface.BENCHMARK, parsed, values, {}))
        is not None
    }
    direct_scores = _scores(SearchSurface.BENCHMARK, direct)
    ranks: dict[UUID, tuple[int, float, Fraction, float, UUID]] = {}
    hits: dict[UUID, BenchmarkHit] = {}
    for parent, keys in groups.items():
        if parent in direct:
            tier, reason = _title_tier(fields[parent], parsed, direct[parent])
        elif keys:
            tier, reason = 4, MatchReason("member")
        else:
            continue
        total = len(members[parent])
        share = Fraction(len(keys), total) if total else Fraction(0)
        best = max((scores[key] for key in keys), default=0.0)
        ranks[parent] = (tier, -direct_scores.get(parent, 0.0), -share, -best, parent)
        hits[parent] = BenchmarkHit(parent, len(keys), total, reason)
        _count_facets(facets, keys, matches, times)
    return [hits[parent] for parent in sorted(ranks, key=ranks.__getitem__)]


def _rank(
    query: SearchV2Query,
    parsed: ParsedSearchQuery,
    members: _Members,
    fields: dict[UUID, dict[str, str]],
    candidates: dict[_TaskKey, _Match],
    times: dict[UUID, RunTimes],
) -> tuple[list[_Hit], _Facets]:
    """Reduce the same qualifying task set into either result surface."""
    matches = {
        key: match
        for key, match in candidates.items()
        if _in_range(query, times.get(key[0]))
    }
    scores = _scores(
        SearchSurface.TASK, {key: m.evidence for key, m in matches.items()}
    )
    facets: _Facets = {axis: {} for axis in (*_AXES, "runtime")}
    if query.surface is SearchSurface.BENCHMARK:
        filtered = bool(_selections(query)) or not _in_range(query, None)
        return _benchmarks(
            members, fields, parsed, filtered, matches, scores, times, facets
        ), facets

    hits: list[_Hit] = []
    for key in sorted(scores, key=lambda item: (-scores[item], item)):
        _count_facets(facets, (key,), matches, times)
        reason = MatchReason(
            "filter" if parsed.is_empty else "task", matches[key].evidence.fields
        )
        hits.append(TaskHit(*key, scores[key], reason, times.get(key[0])))
    return hits, facets


def _cursor_context(
    normalized: dict[str, Any],
    principal: Principal | None,
    revision: SearchV2RequestRevision,
    signing_key: bytes,
) -> hmac.HMAC:
    """Sign request semantics without putting viewer or query text in the token."""
    viewer = (principal.user_id, principal.role) if principal else None
    context = (_ORDER, normalized, viewer, asdict(revision.binding))
    return hmac.new(
        signing_key, json.dumps(context, default=str, sort_keys=True).encode(), "sha256"
    )


def _resume(cursor: str | None, context: hmac.HMAC) -> tuple[int, str | None]:
    """Reject a stale binding or altered position before requesting any hits."""
    if cursor is None:
        return 0, None
    data, _, signature = cursor.rpartition(".")
    position, _, order = data.partition(".")
    context = context.copy()
    context.update(data.encode())
    if not hmac.compare_digest(context.hexdigest().encode(), signature.encode()):
        raise InvalidSearchCursor("Restart this search.")
    return int(position), order


def _page(
    hits: list[_Hit],
    facets: _Facets,
    revision: SearchV2RequestRevision,
    limit: int,
    context: hmac.HMAC,
    resume: tuple[int, str | None],
) -> SearchV2Page:
    """Bind continuation to the ordered IDs even when live rows change mid-build."""
    start, expected = resume
    stop = start + limit
    cursor = None
    if expected is not None or stop < len(hits):
        digest = hashlib.sha256()
        for hit in hits:
            if isinstance(hit, BenchmarkHit):
                digest.update(hit.dataset_id.bytes)
            else:
                digest.update(hit.task_id.bytes)
                digest.update(hit.digest.encode())
        order = digest.hexdigest()
        if expected is not None and order != expected:
            raise InvalidSearchCursor("Restart this search.")
        if stop < len(hits):
            data = f"{stop}.{order}"
            context.update(data.encode())
            cursor = f"{data}.{context.hexdigest()}"
    return SearchV2Page(tuple(hits[start:stop]), len(hits), facets, revision, cursor)


async def query_search_v2(
    holder: SearchV2Holder,
    sessions: async_sessionmaker[AsyncSession],
    query: SearchV2Query,
    *,
    principal: Principal | None,
    limit: int,
    signing_key: bytes,
    cursor: str | None = None,
) -> SearchV2Page:
    """Return a ranked page from one leased pair and live access snapshot."""
    if limit <= 0 or not signing_key:
        raise ValueError("Search requires a positive page size and signing key")
    parsed = parse_search_query(query.q)
    selected = _selections(query)
    normalized = asdict(query)
    normalized["q"] = parsed.normalized
    normalized.update({name: sorted(set(terms)) for name, terms in selected.items()})
    async with holder.acquire() as pair:
        async with sessions() as session, session.begin():
            await session.execute(
                sa.text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            )
            revision = await pair.read_revision(session)
            context = _cursor_context(normalized, principal, revision, signing_key)
            resume = _resume(cursor, context)
            members: _Members = {}
            pins: set[_TaskKey] | None = None
            if query.surface is SearchSurface.BENCHMARK or query.dataset_id is not None:
                members = await _memberships(session, principal, query.dataset_id)
                pins = {key for group in members.values() for key in group}
            candidates = await shielded_thread(
                _task_candidates, pair.task, parsed, selected
            )
            rows = await _authorized_rows(session, principal, candidates, pins)
            matches = await shielded_thread(
                _matching_tasks, rows, candidates, pins, parsed, selected
            )
            times = await task_run_times(
                session,
                [key[0] for key in matches],
                run_keys=audience_keys(None)
                if principal is None
                else account_run_keys(),
            )
        fields = (
            await shielded_thread(_direct_fields, pair.benchmark, parsed, set(members))
            if query.surface is SearchSurface.BENCHMARK
            else {}
        )
        hits, facets = await shielded_thread(
            _rank, query, parsed, members, fields, matches, times
        )
        return await shielded_thread(
            _page, hits, facets, revision, limit, context, resume
        )
