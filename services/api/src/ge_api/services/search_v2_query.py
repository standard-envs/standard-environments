"""Rank and page authorized Search v2 matches from one leased index pair."""

import hashlib
import hmac
import json
import math
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import asdict, dataclass, replace
from fractions import Fraction
from itertools import batched
from typing import Any, Literal
from uuid import UUID

import sqlalchemy as sa
import tantivy
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.base import uuid_array
from ge_api.db.tables import CanonicalDatasetPublication as Publication
from ge_api.db.tables import CanonicalDatasetTask as Membership
from ge_api.db.tables import Task
from ge_api.services.dataset_filters import (
    controlled_filter_keys,
    current_publication_ids,
    member_task_join,
)
from ge_api.services.search_metrics_rollup import (
    QUERY_TASK_BATCH_SIZE,
    audience_run_keys,
)
from ge_api.services.search_v2_projection import (
    SEARCH_V2_FIELD_REGISTRY,
    BenchmarkEmpiricalMetrics,
    FieldRole,
    ParsedSearchQuery,
    SearchSurface,
    TaskEmpiricalMetrics,
    VisibilityScope,
    current_membership_snapshot_query,
    empirical_metric_audience,
    load_benchmark_search_metrics_for_audience,
    load_task_search_metrics_for_audience,
    parse_assigned_taxonomy,
    parse_search_query,
    project_task_doc,
    task_ids_in_bands,
    task_snapshot_query,
)
from ge_api.services.search_v2_reader import SearchV2Holder, SearchV2RequestRevision
from ge_api.services.search_v2_revisions import read_search_v2_revisions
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
_INDEX_AXES = ("apps", "mcps", *_TAXONOMY.values(), "difficulty")
_AXES = (*_INDEX_AXES, "empirical_difficulty")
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
    empirical_difficulty: tuple[str, ...] = ()

    @property
    def requires_pins(self) -> bool:
        """Benchmark and scoped task searches include superseded pins."""
        return self.surface is SearchSurface.BENCHMARK or self.dataset_id is not None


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
    empirical_metrics: TaskEmpiricalMetrics | None = None
    name: str = ""
    title: str | None = None
    apps: tuple[str, ...] = ()
    mcps: tuple[str, ...] = ()
    declared_difficulty: str | None = None
    benchmark_id: UUID | None = None
    benchmark_name: str | None = None


@dataclass(frozen=True, slots=True)
class BenchmarkHit:
    """One current publication and the visible membership behind its rank."""

    dataset_id: UUID
    matching_task_count: int
    visible_member_count: int
    reason: MatchReason
    empirical_metrics: BenchmarkEmpiricalMetrics | None = None


@dataclass(frozen=True, slots=True)
class SearchV2Page:
    """A ranked slice with full-result counts and the request revision."""

    items: tuple[_Hit, ...]
    total: int
    facets: _Facets
    revision: SearchV2RequestRevision
    next_cursor: str | None


class InvalidSearchCursor(ValueError):
    """The supplied continuation could not be authenticated."""


class StaleSearchCursor(InvalidSearchCursor):
    """The authenticated continuation no longer matches this search or its order."""


def _selections(query: SearchV2Query) -> dict[str, tuple[str, ...]]:
    """Convert controlled labels to keys without folding case on literal facets."""
    selected = {name: getattr(query, name) for name in _AXES if getattr(query, name)}
    for axis, name in _TAXONOMY.items():
        if name in selected:
            selected[name] = controlled_filter_keys(axis, selected[name])
    return selected


def _index_matches(
    index: tantivy.Index,
    searcher: tantivy.Searcher,
    surface: SearchSurface,
    parsed: ParsedSearchQuery,
    selected: dict[str, tuple[str, ...]],
) -> Iterable[tuple[UUID, tantivy.DocAddress]]:
    """Collect addresses by fast ID without decoding or scoring the shared corpus."""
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
        yield UUID(key), address


@dataclass(frozen=True, slots=True)
class _Candidates:
    """Keep each address with the reader that produced it until live authorization."""

    searcher: tantivy.Searcher
    addresses: dict[UUID, tantivy.DocAddress]


def _task_candidates(
    index: tantivy.Index,
    parsed: ParsedSearchQuery,
    selected: dict[str, tuple[str, ...]],
    band_ids: set[UUID] | None,
) -> _Candidates:
    """Intersect current audience IDs with text and static axes before extraction."""
    searcher = index.searcher()
    indexed = {axis: selected[axis] for axis in _INDEX_AXES if axis in selected}
    if band_ids is not None:
        if not band_ids:
            return _Candidates(searcher, {})
        # Review #5244: splitting the ID set repeats the text search for each batch.
        # One term set kept the same hits and ran faster on the 410k-task replay.
        indexed["task_id"] = tuple(map(str, band_ids))
    return _Candidates(
        searcher,
        dict(_index_matches(index, searcher, SearchSurface.TASK, parsed, indexed)),
    )


def _stored_fields(surface: SearchSurface, doc: tantivy.Document) -> dict[str, str]:
    """Recover the normalized text for the authorized BM25 calculation."""
    return {
        field.name: str(doc.get_first(field.name) or "") for field in _TEXT[surface]
    }


def _direct_fields(
    index: tantivy.Index, parsed: ParsedSearchQuery, dataset_id: UUID | None
) -> dict[UUID, dict[str, str]]:
    """Read normalized Benchmark fields for direct candidates in scope."""
    searcher = index.searcher()
    return {
        key: _stored_fields(SearchSurface.BENCHMARK, searcher.doc(address))
        for key, address in _index_matches(
            index, searcher, SearchSurface.BENCHMARK, parsed, {}
        )
        if dataset_id is None or key == dataset_id
    }


async def _visible_counts(
    session: AsyncSession, principal: Principal | None, parents: set[UUID]
) -> dict[UUID, int]:
    """Count distinct visible versions including members that missed the query."""
    counts: dict[UUID, int] = {}
    for batch in batched(parents, QUERY_TASK_BATCH_SIZE):
        pins = (
            current_membership_snapshot_query(principal=principal, dataset_ids=batch)
            .order_by(None)
            .subquery()
        )
        statement = sa.select(
            pins.c.dataset_id,
            sa.func.count(pins.c.task_id.distinct()).label("visible_count"),
        ).group_by(pins.c.dataset_id)
        counts.update((await session.execute(statement)).tuples().all())
    return counts


def _candidate_scope(query: SearchV2Query) -> sa.ColumnElement[bool]:
    """Select each eligible task once even when several publications pin it."""
    if not query.requires_pins:
        return Task.superseded_by_task_id.is_(None)
    pins = (
        sa.select(1)
        .select_from(Membership)
        .where(member_task_join(), Membership.dataset_id.in_(current_publication_ids()))
        .correlate(Task)
    )
    if query.dataset_id is not None:
        pins = pins.where(Membership.dataset_id == query.dataset_id)
    return pins.exists()


async def _authorized_rows(
    session: AsyncSession,
    principal: Principal | None,
    batch: tuple[UUID, ...],
    query: SearchV2Query,
    *,
    stored: bool,
) -> Sequence[sa.Row[Any]]:
    """Read a candidate batch with exact current pins for publication searches."""
    ids = uuid_array(batch)
    statement = (
        sa.select(Task.task_id, Task.digest).where(visible_to(principal))
        if stored
        else task_snapshot_query(principal=principal, assignment_task_ids=ids)
    )
    if query.requires_pins:
        # The pin join scopes tasks. A second ANY here made PostgreSQL's generic
        # plan compare 25 million pairs per 5,000 candidates on 2026-12-30.
        pins = (
            current_membership_snapshot_query(principal=principal)
            .order_by(None)
            .where(Membership.task_id == sa.any_(ids))
        )
        if query.dataset_id is not None:
            pins = pins.where(Membership.dataset_id == query.dataset_id)
        groups = (
            pins.with_only_columns(
                Membership.task_id,
                sa.func.array_agg(Membership.dataset_id.distinct()).label(
                    "dataset_ids"
                ),
            )
            .group_by(Membership.task_id)
            .subquery()
        )
        statement = statement.join(
            groups, groups.c.task_id == Task.task_id
        ).add_columns(groups.c.dataset_ids)
    else:
        statement = statement.where(
            Task.task_id == sa.any_(ids), Task.superseded_by_task_id.is_(None)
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
    metrics: TaskEmpiricalMetrics | None

    def seconds(self, runtime: RunTimes | None) -> float | None:
        """Prefer the audience's rolled-up duration, then its live GE median."""
        if self.metrics is not None and self.metrics.typical_runtime_sec is not None:
            return self.metrics.typical_runtime_sec
        return runtime.median_seconds if runtime is not None else None


def _matching_tasks(
    rows: Sequence[sa.Row[Any]],
    candidates: _Candidates,
    members: _Members | None,
    parsed: ParsedSearchQuery,
    selected: dict[str, tuple[str, ...]],
    metrics: dict[_TaskKey, TaskEmpiricalMetrics],
    matches: dict[_TaskKey, _Match],
    stored: bool,
) -> None:
    """Verify exact versions before combining indexed and viewer-only evidence."""
    for row in rows:
        key = (row.task_id, row.digest)
        empirical = metrics.get(key)
        if stored:
            doc = candidates.searcher.doc(candidates.addresses[row.task_id])
            if doc.get_first("digest") != row.digest:
                continue
            values = {axis: tuple(doc.get_all(axis)) for axis in _INDEX_AXES}
            fields = _stored_fields(SearchSurface.TASK, doc)
        else:
            live = project_task_doc(
                row,
                metadata_document=row.document,
                assigned_taxonomy=parse_assigned_taxonomy(row.assigned),
            )
            if live.visibility_scope in (
                VisibilityScope.PUBLIC_BENCHMARK,
                VisibilityScope.COMMUNITY_PUBLIC,
            ):
                address = candidates.addresses.get(row.task_id)
                if (
                    address is None
                    or candidates.searcher.doc(address).get_first("digest")
                    != row.digest
                ):
                    continue
            values = live.projected_facet_values()
            fields = live.projected_text_fields()
        band = empirical.difficulty_band if empirical else None
        values["empirical_difficulty"] = (band,) if band else ()
        if any(set(terms).isdisjoint(values[axis]) for axis, terms in selected.items()):
            continue
        evidence = _evidence(SearchSurface.TASK, parsed, fields, values)
        if evidence is not None:
            matches[key] = _Match(evidence, values, empirical)
            if members is not None:
                for parent in row.dataset_ids:
                    members.setdefault(parent, set()).add(key)


def _in_range(query: SearchV2Query, seconds: float | None) -> bool:
    """Apply inclusive bounds only to measured medians."""
    low, high = query.min_runtime_sec, query.max_runtime_sec
    if low is None and high is None:
        return True
    if seconds is None:
        return False
    return (low is None or low <= seconds) and (high is None or seconds <= high)


def _filter_runtime(
    query: SearchV2Query,
    matches: dict[_TaskKey, _Match],
    members: _Members,
    times: dict[UUID, RunTimes],
) -> None:
    """Drop out-of-range tasks and their empty groups before counting or scoring."""
    for key in list(matches):
        if not _in_range(query, matches[key].seconds(times.get(key[0]))):
            del matches[key]
    for parent, keys in list(members.items()):
        keys.intersection_update(matches)
        if not keys:
            del members[parent]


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
        seconds = matches[key].seconds(times.get(key[0]))
        if seconds is not None:
            values.add(("runtime", seconds))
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
    counts: dict[UUID, int],
    fields: dict[UUID, dict[str, str]],
    parsed: ParsedSearchQuery,
    matches: dict[_TaskKey, _Match],
    scores: dict[_TaskKey, float],
    times: dict[UUID, RunTimes],
    facets: _Facets,
) -> list[_Hit]:
    """Rank publications by their strongest evidence and visible matching share."""
    direct = {
        parent: evidence
        for parent, values in fields.items()
        if parent in members
        and (evidence := _evidence(SearchSurface.BENCHMARK, parsed, values, {}))
        is not None
    }
    direct_scores = _scores(SearchSurface.BENCHMARK, direct)
    ranks: dict[UUID, tuple[int, float, Fraction, float, UUID]] = {}
    hits: dict[UUID, BenchmarkHit] = {}
    for parent, keys in members.items():
        if parent in direct:
            tier, reason = _title_tier(fields[parent], parsed, direct[parent])
        elif keys:
            tier, reason = 4, MatchReason("member")
        else:
            continue
        total = counts.get(parent, 0)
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
    counts: dict[UUID, int],
    fields: dict[UUID, dict[str, str]],
    matches: dict[_TaskKey, _Match],
    times: dict[UUID, RunTimes],
) -> tuple[list[_Hit], _Facets]:
    """Reduce the same qualifying task set into either result surface."""
    scores = _scores(
        SearchSurface.TASK, {key: m.evidence for key, m in matches.items()}
    )
    facets: _Facets = {axis: {} for axis in (*_AXES, "runtime")}
    if query.surface is SearchSurface.BENCHMARK:
        return _benchmarks(
            members, counts, fields, parsed, matches, scores, times, facets
        ), facets

    hits: list[_Hit] = []
    for key in sorted(scores, key=lambda item: (-scores[item], item)):
        _count_facets(facets, (key,), matches, times)
        reason = MatchReason(
            "filter" if parsed.is_empty else "task", matches[key].evidence.fields
        )
        hits.append(TaskHit(*key, scores[key], reason, times.get(key[0])))
    return hits, facets


@dataclass(frozen=True, slots=True, repr=False)
class _CursorContext:
    """Keep the binding opaque and authenticate it together with the position."""

    binding: str
    key: bytes

    def signature(self, data: str) -> str:
        """Verify authenticity independently of the current viewer and revision."""
        return hmac.new(self.key, b"page\0" + data.encode(), "sha256").hexdigest()


def _cursor_context(
    normalized: dict[str, Any],
    principal: Principal | None,
    revision: SearchV2RequestRevision,
    signing_key: bytes,
) -> _CursorContext:
    """Sign request semantics without putting viewer or query text in the token."""
    viewer = (principal.user_id, principal.role) if principal else None
    context = (_ORDER, normalized, viewer, asdict(revision.binding))
    data = json.dumps(context, default=str, sort_keys=True).encode()
    binding = hmac.new(signing_key, b"binding\0" + data, "sha256").hexdigest()
    return _CursorContext(binding, signing_key)


def _resume(cursor: str | None, context: _CursorContext) -> tuple[int, str | None]:
    """Reject a stale binding or altered position before requesting any hits."""
    if cursor is None:
        return 0, None
    data, _, signature = cursor.rpartition(".")
    if not hmac.compare_digest(context.signature(data).encode(), signature.encode()):
        raise InvalidSearchCursor("Invalid search cursor.")
    position, order, binding = data.split(".")
    if not hmac.compare_digest(context.binding, binding):
        raise StaleSearchCursor("Restart this search.")
    return int(position), order


def _page(
    hits: list[_Hit],
    facets: _Facets,
    revision: SearchV2RequestRevision,
    limit: int,
    context: _CursorContext,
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
            raise StaleSearchCursor("Restart this search.")
        if stop < len(hits):
            data = f"{stop}.{order}.{context.binding}"
            cursor = f"{data}.{context.signature(data)}"
    return SearchV2Page(tuple(hits[start:stop]), len(hits), facets, revision, cursor)


async def _page_details(
    session: AsyncSession,
    principal: Principal | None,
    dataset_id: UUID | None,
    page: SearchV2Page,
    matches: dict[_TaskKey, _Match],
    *,
    omit_display_metrics: bool,
) -> SearchV2Page:
    """Load summaries or current publication labels for the returned slice."""
    if not page.items:
        return page
    if isinstance(page.items[0], BenchmarkHit):
        if omit_display_metrics and principal is not None:
            return page
        benchmarks = [hit for hit in page.items if isinstance(hit, BenchmarkHit)]
        metrics = await load_benchmark_search_metrics_for_audience(
            session,
            [hit.dataset_id for hit in benchmarks],
            audience=empirical_metric_audience(principal),
        )
        return replace(
            page,
            items=tuple(
                replace(hit, empirical_metrics=metrics.get(hit.dataset_id))
                for hit in benchmarks
            ),
        )

    tasks = [hit for hit in page.items if isinstance(hit, TaskHit)]
    # A stored median qualifies for facets, but the hit also reports live lineage.
    measured = [
        hit.task_id
        for hit in tasks
        if matches[hit.task_id, hit.digest].seconds(None) is not None
    ]
    times = await _live_times(session, principal, measured)
    ids = uuid_array(hit.task_id for hit in tasks)
    pins = (
        current_membership_snapshot_query(principal=principal)
        .join(Publication, Publication.dataset_id == Membership.dataset_id)
        .add_columns(Publication.name.label("benchmark_name"))
        .where(Membership.task_id == sa.any_(ids))
    )
    if dataset_id is not None:
        pins = pins.where(Membership.dataset_id == dataset_id)
    parents = pins.order_by(None).subquery()
    labels = (
        sa.select(
            Task.task_id,
            Task.digest.label("task_digest"),
            Task.name,
            Task.title,
            parents.c.dataset_id,
            parents.c.benchmark_name,
        )
        .outerjoin(
            parents,
            sa.and_(
                parents.c.task_id == Task.task_id, parents.c.task_digest == Task.digest
            ),
        )
        .where(Task.task_id == sa.any_(ids), visible_to(principal))
        .order_by(parents.c.dataset_id)
    )
    details: dict[_TaskKey, sa.Row[Any]] = {}
    for row in (await session.execute(labels)).all():
        details.setdefault((row.task_id, row.task_digest), row)

    items = []
    for hit in tasks:
        key = (hit.task_id, hit.digest)
        match = matches[key]
        detail = details[key]
        difficulty = match.values["difficulty"]
        items.append(
            replace(
                hit,
                runtime=times.get(hit.task_id, hit.runtime),
                empirical_metrics=match.metrics,
                name=detail.name,
                title=detail.title,
                apps=match.values["apps"],
                mcps=match.values["mcps"],
                declared_difficulty=difficulty[0] if difficulty else None,
                benchmark_id=detail.dataset_id,
                benchmark_name=detail.benchmark_name,
            )
        )
    return replace(page, items=tuple(items))


async def _live_times(
    session: AsyncSession, principal: Principal | None, task_ids: Iterable[UUID]
) -> dict[UUID, RunTimes]:
    """Resolve raw timings in the request snapshot for this viewer's audience."""
    run_keys = audience_run_keys(empirical_metric_audience(principal))
    times: dict[UUID, RunTimes] = {}
    for batch in batched(task_ids, QUERY_TASK_BATCH_SIZE):
        times.update(await task_run_times(session, batch, run_keys=run_keys))
    return times


def _missing_times(matches: dict[_TaskKey, _Match]) -> list[UUID]:
    """Only tasks without a stored duration need live timing before ranking."""
    return [key[0] for key, match in matches.items() if match.seconds(None) is None]


def _version_keys(rows: Sequence[sa.Row[Any]]) -> list[_TaskKey]:
    """Extract authorized version keys off the event loop."""
    return [(row.task_id, row.digest) for row in rows]


async def query_search_v2(
    holder: SearchV2Holder,
    sessions: async_sessionmaker[AsyncSession],
    query: SearchV2Query,
    *,
    principal: Principal | None,
    limit: int,
    signing_key: bytes,
    cursor: str | None = None,
    omit_display_metrics: bool = False,
) -> SearchV2Page:
    """Return a ranked page from one leased pair and live access snapshot."""
    if limit <= 0 or not signing_key:
        raise ValueError("Search requires a positive page size and signing key")
    parsed = parse_search_query(query.q)
    selected = _selections(query)
    normalized = asdict(query)
    normalized["q"] = parsed.normalized
    normalized.update({name: sorted(set(terms)) for name, terms in selected.items()})
    # Close the implicit read transaction without invoking the writer commit hooks.
    async with holder.acquire() as pair, sessions() as session:
        await session.execute(
            sa.text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        )
        live = await read_search_v2_revisions(session)
        revision = pair.bind_revision(live)
        context = _cursor_context(normalized, principal, revision, signing_key)
        resume = _resume(cursor, context)
        scope = _candidate_scope(query)
        band_ids = (
            await task_ids_in_bands(
                session, principal, query.empirical_difficulty, scope=scope
            )
            if query.empirical_difficulty
            else None
        )
        candidates = await shielded_thread(
            _task_candidates, pair.task, parsed, selected, band_ids
        )
        extra: set[UUID] = set()
        if principal is not None and (band_ids is None or band_ids):
            # Read the complement of the shared writer's scope once per request.
            private = sa.select(Task.task_id).where(
                visible_to(principal), ~sa.or_(visible_to(None), public_member()), scope
            )
            if band_ids is not None:
                private = private.where(Task.task_id == sa.any_(uuid_array(band_ids)))
            extra = set(await session.scalars(private))
            extra.difference_update(candidates.addresses)
        members: _Members = {}
        matches: dict[_TaskKey, _Match] = {}
        benchmarks = query.surface is SearchSurface.BENCHMARK
        audience = empirical_metric_audience(principal)
        current_content = live.content_generation == revision.binding.content_generation
        for task_ids, stored in (
            (candidates.addresses.keys(), current_content),
            (extra, False),
        ):
            for batch in batched(task_ids, QUERY_TASK_BATCH_SIZE):
                rows = await _authorized_rows(
                    session, principal, batch, query, stored=stored
                )
                metrics = await load_task_search_metrics_for_audience(
                    session,
                    await shielded_thread(_version_keys, rows),
                    audience=audience,
                )
                await shielded_thread(
                    _matching_tasks,
                    rows,
                    candidates,
                    members if benchmarks else None,
                    parsed,
                    selected,
                    metrics,
                    matches,
                    stored,
                )
        times = await _live_times(
            session, principal, await shielded_thread(_missing_times, matches)
        )
        runtime_filter = not _in_range(query, None)
        if runtime_filter:
            await shielded_thread(_filter_runtime, query, matches, members, times)
        fields: dict[UUID, dict[str, str]] = {}
        counts: dict[UUID, int] = {}
        if benchmarks:
            fields = await shielded_thread(
                _direct_fields, pair.benchmark, parsed, query.dataset_id
            )
            if not selected and not runtime_filter:
                # Select the newest release per name before filtering IDs.
                current = current_publication_ids().subquery()
                for batch in batched(
                    fields.keys() - members.keys(), QUERY_TASK_BATCH_SIZE
                ):
                    direct = sa.select(current.c.dataset_id).where(
                        current.c.dataset_id == sa.any_(uuid_array(batch))
                    )
                    for parent in await session.scalars(direct):
                        members[parent] = set()
            counts = await _visible_counts(session, principal, set(members))
        hits, facets = await shielded_thread(
            _rank, query, parsed, members, counts, fields, matches, times
        )
        page = await shielded_thread(
            _page, hits, facets, revision, limit, context, resume
        )
        return await _page_details(
            session,
            principal,
            query.dataset_id,
            page,
            matches,
            omit_display_metrics=omit_display_metrics,
        )
