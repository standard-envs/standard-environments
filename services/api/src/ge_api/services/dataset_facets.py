"""Benchmark facet counts from stored per-publication domain and capability pairs;
catalog writes mark the publications they change, and the site counts pass rebuilds."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace
from datetime import datetime
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import ARRAY, aggregate_order_by
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from ge_api.db.tables import BenchmarkFacetCount as Count
from ge_api.db.tables import BenchmarkFacetCountStale as CountStale
from ge_api.db.tables import BenchmarkFacetPair as Pair
from ge_api.db.tables import BenchmarkFacetStale as Stale
from ge_api.db.tables import BenchmarkFacetSummary as Summary
from ge_api.db.tables import BenchmarkFacetSummaryStale as SummaryStale
from ge_api.db.tables import BenchmarkFacetViewerOnlyCount as ViewerOnlyCount
from ge_api.db.tables import BenchmarkFacetViewerOnlyStale as ViewerOnlyStale
from ge_api.db.tables import CanonicalDatasetPublication as Publication
from ge_api.db.tables import CanonicalDatasetTask as Membership
from ge_api.db.tables import (
    Dataset,
    SiteCounts,
    Task,
    TaskKey,
    TaskTaxonomyAssignment,
    TaskTaxonomyRegistryTerm,
)
from ge_api.schemas import DatasetFacets, DatasetFacetValue
from ge_api.services.dataset_filters import (
    LEGACY_COLUMNS,
    PublicationFilters,
    controlled_filter_keys,
    matching_members,
    member_task_join,
    publication_conditions,
    with_text_task_ids,
)
from ge_api.services.visibility import visible_to
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Principal
from ge_core.task_taxonomy import TAXONOMY_REGISTRY, TaxonomyAxis

AXES = (TaxonomyAxis.DOMAIN, TaxonomyAxis.CAPABILITY)
#: Every visibility but the one the stored pairs hold, as an index-friendly list.
NOT_STORED = tuple(
    value for value in TaskVisibility if value is not TaskVisibility.BENCHMARK
)
#: Serializes rebuilds across API processes; two overlap during a release.
REBUILD_LOCK = "ge.benchmark_facets"
#: The `axis` of the rows a stored count returns for the marks its snapshot holds.
MARKED = "marked"
#: The `axis` of the row a stored count returns for the stamp its snapshot holds.
STAMPED = "stamped"


def _members(*conditions: sa.ColumnElement[bool]) -> sa.Subquery:
    """Member tasks with their ordinals and legacy labels, one row per membership."""
    return (
        sa.select(
            Membership.dataset_id,
            Membership.ordinal,
            Task.task_id,
            Task.domain,
            Task.category,
        )
        .join(Task, member_task_join())
        .where(*conditions)
        .subquery("members")
    )


def _resolved_member_facets(
    members: sa.Subquery,
) -> tuple[sa.FromClause, list[sa.ColumnElement[str | None]]]:
    """Join *members* to current taxonomy assignments and legacy fallback labels."""
    joined: sa.FromClause = members
    columns: list[sa.ColumnElement[str | None]] = []
    for axis in AXES:
        assignment = aliased(TaskTaxonomyAssignment)
        term = aliased(TaskTaxonomyRegistryTerm)
        joined = joined.outerjoin(
            assignment,
            sa.and_(
                assignment.task_id == members.c.task_id,
                assignment.taxonomy_version == TAXONOMY_REGISTRY.version,
                assignment.axis == axis.value,
            ),
        ).outerjoin(
            term,
            sa.and_(
                term.taxonomy_version == assignment.taxonomy_version,
                term.axis == assignment.axis,
                term.term_key == assignment.term_key,
            ),
        )
        legacy = members.c[LEGACY_COLUMNS[axis].key]
        known = [
            (sa.or_(legacy == item.key, legacy == item.label), item)
            for item in TAXONOMY_REGISTRY.terms_for(axis)
        ]
        raw = sa.cast(legacy, sa.String)
        legacy_key = sa.case(*((match, item.key) for match, item in known), else_=raw)
        legacy_label = sa.case(
            *((match, item.label) for match, item in known), else_=raw
        )
        assigned = assignment.task_id.is_not(None)
        labelled = sa.func.btrim(legacy) != ""
        columns += [
            sa.case((assigned, term.term_key), (labelled, legacy_key)).label(
                f"{axis.value}_key"
            ),
            sa.case((assigned, term.label), (labelled, legacy_label)).label(
                f"{axis.value}_label"
            ),
        ]
    return joined, columns


def facet_pairs(
    members: sa.Subquery,
) -> sa.Select[tuple[UUID, str | None, str | None, str | None, str | None]]:
    """Each member's distinct (domain, capability) pairs: an axis's assignments win;
    a task with none falls back to its non-blank legacy label, or the term it names."""
    joined, columns = _resolved_member_facets(members)
    return sa.select(members.c.dataset_id, *columns).select_from(joined).distinct()


def facet_counts(
    members: sa.Subquery,
) -> sa.CompoundSelect[tuple[UUID, str | None, str | None, int]]:
    """Distinct member counts per publication for single domain, single capability,
    and (domain, capability) pairs; multi-label tasks count once per matched filter."""
    joined, columns = _resolved_member_facets(members)
    domain_key, _domain_label, capability_key, _capability_label = columns
    resolved = (
        sa.select(
            members.c.dataset_id,
            members.c.ordinal,
            domain_key,
            capability_key,
        )
        .select_from(joined)
        .cte("member_facet_keys")
    )
    distinct_members = sa.func.count(sa.distinct(resolved.c.ordinal)).label(
        "task_count"
    )
    null_text = sa.cast(sa.null(), sa.Text)
    by_domain = (
        sa.select(
            resolved.c.dataset_id,
            resolved.c.domain_key,
            null_text.label("capability_key"),
            distinct_members,
        )
        .where(resolved.c.domain_key.is_not(None))
        .group_by(resolved.c.dataset_id, resolved.c.domain_key)
    )
    by_capability = (
        sa.select(
            resolved.c.dataset_id,
            null_text.label("domain_key"),
            resolved.c.capability_key,
            distinct_members,
        )
        .where(resolved.c.capability_key.is_not(None))
        .group_by(resolved.c.dataset_id, resolved.c.capability_key)
    )
    by_both = (
        sa.select(
            resolved.c.dataset_id,
            resolved.c.domain_key,
            resolved.c.capability_key,
            distinct_members,
        )
        .where(
            resolved.c.domain_key.is_not(None),
            resolved.c.capability_key.is_not(None),
        )
        .group_by(
            resolved.c.dataset_id,
            resolved.c.domain_key,
            resolved.c.capability_key,
        )
    )
    return sa.union_all(by_domain, by_capability, by_both)


_STORED = (
    Pair.dataset_id,
    Pair.domain_key,
    Pair.domain_label,
    Pair.capability_key,
    Pair.capability_label,
)
_STORED_COUNTS = (
    Count.dataset_id,
    Count.domain_key,
    Count.capability_key,
    Count.task_count,
)
_STORED_VIEWER_ONLY = (
    ViewerOnlyCount.key,
    ViewerOnlyCount.dataset_id,
    ViewerOnlyCount.member_count,
)
_STORED_SUMMARIES = (
    Summary.dataset_id,
    Summary.pairs,
)


def facet_summaries(
    dataset_ids: Sequence[UUID] | set[UUID] | None = None,
) -> sa.Select[tuple[UUID, Any]]:
    """Aggregate each publication's stored pairs into one deterministic JSONB array."""
    pair_tuple = sa.func.jsonb_build_array(
        Pair.domain_key,
        Pair.domain_label,
        Pair.capability_key,
        Pair.capability_label,
    )
    ordered = aggregate_order_by(
        pair_tuple,
        Pair.domain_key.asc().nulls_last(),
        Pair.domain_label.asc().nulls_last(),
        Pair.capability_key.asc().nulls_last(),
        Pair.capability_label.asc().nulls_last(),
    )
    query = sa.select(
        Pair.dataset_id, sa.func.jsonb_agg(ordered).label("pairs")
    ).group_by(Pair.dataset_id)
    if dataset_ids is not None:
        ids = sa.bindparam("marked_summaries", list(dataset_ids), type_=ARRAY(sa.Uuid))
        query = query.where(Pair.dataset_id == sa.any_(ids))
    return query


def viewer_only_facet_counts(
    dataset_ids: Sequence[UUID] | set[UUID] | None = None,
) -> sa.Select[tuple[str, UUID, int]]:
    """Per-key non-benchmark current member counts by publication."""
    query = (
        sa.select(
            TaskKey.key,
            Membership.dataset_id,
            sa.func.count().label("member_count"),
        )
        .select_from(Task)
        .join(Membership, member_task_join())
        .join(
            Publication,
            sa.and_(
                Publication.dataset_id == Membership.dataset_id,
                Publication.is_current.is_(True),
            ),
        )
        .join(TaskKey, TaskKey.task_id == Task.task_id)
        .where(Task.visibility.in_(NOT_STORED))
        .group_by(TaskKey.key, Membership.dataset_id)
    )
    if dataset_ids is not None:
        ids = sa.bindparam(
            "marked_viewer_only", list(dataset_ids), type_=ARRAY(sa.Uuid)
        )
        query = query.where(Membership.dataset_id == sa.any_(ids))
    return query


def _registered(version: str) -> sa.ScalarSelect[datetime]:
    """When the migration that added *version* stored its registry terms."""
    term = TaskTaxonomyRegistryTerm
    return (
        sa.select(sa.func.max(term.created_at))
        .where(term.taxonomy_version == version)
        .scalar_subquery()
    )


async def _has_newer_stamp(session: AsyncSession, *stamps: str | None) -> bool:
    """True when any stored stamp names a taxonomy version newer than this process."""
    for version in dict.fromkeys(stamps):
        if version is None or version == TAXONOMY_REGISTRY.version:
            continue
        if await session.scalar(
            sa.select(_registered(version) > _registered(TAXONOMY_REGISTRY.version))
        ):
            return True
    return False


async def rebuild_benchmark_facets(session: AsyncSession) -> None:
    """Rebuild marked publications' facet pairs, counts, summaries, and viewer-only
    counts, or all when a stamp lags; the caller commits marks and tables together."""
    await session.execute(
        sa.select(sa.func.pg_advisory_xact_lock(sa.func.hashtext(REBUILD_LOCK)))
    )
    stamp_row = (
        await session.execute(
            sa.select(
                SiteCounts.facets_taxonomy_version,
                SiteCounts.facet_counts_taxonomy_version,
                SiteCounts.facet_summaries_taxonomy_version,
                SiteCounts.viewer_only_facet_counts_ready,
            )
        )
    ).first()
    built, counts_built, summaries_built, viewer_only_ready = (
        (stamp_row[0], stamp_row[1], stamp_row[2], bool(stamp_row[3]))
        if stamp_row is not None
        else (None, None, None, False)
    )
    if await _has_newer_stamp(session, built, counts_built, summaries_built):
        # A release overlap: the newer release's process rebuilds these pairs and marks.
        return
    # Committed marks no open writer holds: a holder needs its mark until it commits.
    unheld = sa.select(Stale.mark_id).with_for_update(skip_locked=True)
    marked_pairs = set(
        (
            await session.scalars(
                sa.delete(Stale)
                .where(Stale.mark_id.in_(unheld))
                .returning(Stale.dataset_id)
            )
        ).all()
    )
    unheld_counts = sa.select(CountStale.mark_id).with_for_update(skip_locked=True)
    marked_counts = set(
        (
            await session.scalars(
                sa.delete(CountStale)
                .where(CountStale.mark_id.in_(unheld_counts))
                .returning(CountStale.dataset_id)
            )
        ).all()
    )
    unheld_summaries = sa.select(SummaryStale.mark_id).with_for_update(skip_locked=True)
    marked_summaries = set(
        (
            await session.scalars(
                sa.delete(SummaryStale)
                .where(SummaryStale.mark_id.in_(unheld_summaries))
                .returning(SummaryStale.dataset_id)
            )
        ).all()
    )
    unheld_viewer_only = sa.select(ViewerOnlyStale.mark_id).with_for_update(
        skip_locked=True
    )
    marked_viewer_only = set(
        (
            await session.scalars(
                sa.delete(ViewerOnlyStale)
                .where(ViewerOnlyStale.mark_id.in_(unheld_viewer_only))
                .returning(ViewerOnlyStale.dataset_id)
            )
        ).all()
    )
    benchmark = Task.visibility == TaskVisibility.BENCHMARK
    if built == TAXONOMY_REGISTRY.version and counts_built == TAXONOMY_REGISTRY.version:
        if marked_pairs:
            pair_ids = sa.bindparam(
                "marked_pairs", list(marked_pairs), type_=ARRAY(sa.Uuid)
            )
            await session.execute(
                sa.delete(Pair).where(Pair.dataset_id == sa.any_(pair_ids))
            )
            pair_members = _members(
                benchmark, Membership.dataset_id == sa.any_(pair_ids)
            )
            await session.execute(
                sa.insert(Pair).from_select(_STORED, facet_pairs(pair_members))
            )
        # Rebuild counts for pair-only marks too, bridging writers across cutover.
        counts_to_rebuild = marked_pairs | marked_counts
        if counts_to_rebuild:
            count_ids = sa.bindparam(
                "marked_counts", list(counts_to_rebuild), type_=ARRAY(sa.Uuid)
            )
            await session.execute(
                sa.delete(Count).where(Count.dataset_id == sa.any_(count_ids))
            )
            count_members = _members(
                benchmark, Membership.dataset_id == sa.any_(count_ids)
            )
            await session.execute(
                sa.insert(Count).from_select(
                    _STORED_COUNTS, facet_counts(count_members)
                )
            )
        stamp_updates: dict[str, Any] = {}
        if summaries_built != TAXONOMY_REGISTRY.version:
            await session.execute(sa.delete(Summary))
            await session.execute(
                sa.insert(Summary).from_select(_STORED_SUMMARIES, facet_summaries())
            )
            stamp_updates["facet_summaries_taxonomy_version"] = (
                TAXONOMY_REGISTRY.version
            )
        else:
            summaries_to_rebuild = marked_pairs | marked_summaries
            if summaries_to_rebuild:
                summary_ids = sa.bindparam(
                    "marked_summaries_delete",
                    list(summaries_to_rebuild),
                    type_=ARRAY(sa.Uuid),
                )
                await session.execute(
                    sa.delete(Summary).where(Summary.dataset_id == sa.any_(summary_ids))
                )
                await session.execute(
                    sa.insert(Summary).from_select(
                        _STORED_SUMMARIES, facet_summaries(summaries_to_rebuild)
                    )
                )
        if not viewer_only_ready:
            await session.execute(sa.delete(ViewerOnlyCount))
            await session.execute(
                sa.insert(ViewerOnlyCount).from_select(
                    _STORED_VIEWER_ONLY, viewer_only_facet_counts()
                )
            )
            stamp_updates["viewer_only_facet_counts_ready"] = True
        else:
            viewer_only_to_rebuild = (
                marked_pairs | marked_counts | marked_summaries | marked_viewer_only
            )
            if viewer_only_to_rebuild:
                vo_ids = sa.bindparam(
                    "marked_viewer_only_delete",
                    list(viewer_only_to_rebuild),
                    type_=ARRAY(sa.Uuid),
                )
                await session.execute(
                    sa.delete(ViewerOnlyCount).where(
                        ViewerOnlyCount.dataset_id == sa.any_(vo_ids)
                    )
                )
                await session.execute(
                    sa.insert(ViewerOnlyCount).from_select(
                        _STORED_VIEWER_ONLY,
                        viewer_only_facet_counts(viewer_only_to_rebuild),
                    )
                )
        if stamp_updates:
            await session.execute(sa.update(SiteCounts).values(**stamp_updates))
        return
    await session.execute(sa.delete(Pair))
    await session.execute(sa.delete(Count))
    await session.execute(sa.delete(Summary))
    await session.execute(sa.delete(ViewerOnlyCount))
    all_members = _members(benchmark)
    await session.execute(
        sa.insert(Pair).from_select(_STORED, facet_pairs(all_members))
    )
    await session.execute(
        sa.insert(Count).from_select(_STORED_COUNTS, facet_counts(all_members))
    )
    await session.execute(
        sa.insert(Summary).from_select(_STORED_SUMMARIES, facet_summaries())
    )
    await session.execute(
        sa.insert(ViewerOnlyCount).from_select(
            _STORED_VIEWER_ONLY, viewer_only_facet_counts()
        )
    )
    await session.execute(
        sa.update(SiteCounts).values(
            facets_taxonomy_version=TAXONOMY_REGISTRY.version,
            facet_counts_taxonomy_version=TAXONOMY_REGISTRY.version,
            facet_summaries_taxonomy_version=TAXONOMY_REGISTRY.version,
            viewer_only_facet_counts_ready=True,
        )
    )


def _stored_pairs(principal: Principal | None, marked: list[UUID]) -> sa.CompoundSelect:
    """Unmarked publications' stored pairs, the *marked* ones' benchmark members read
    live, and the members only this viewer may see."""
    stored = sa.select(*_STORED)
    viewer_only = facet_pairs(
        _members(Task.visibility.in_(NOT_STORED), visible_to(principal))
    )
    if not marked:
        return sa.union_all(stored, viewer_only)
    ids = sa.bindparam("marked", marked, type_=ARRAY(sa.Uuid))
    waiting = _members(
        Task.visibility == TaskVisibility.BENCHMARK,
        Membership.dataset_id == sa.any_(ids),
    )
    return sa.union_all(
        stored.where(Pair.dataset_id != sa.all_(ids)),
        facet_pairs(waiting),
        viewer_only,
    )


def _text_members(
    principal: Principal | None, filters: PublicationFilters
) -> sa.Subquery | None:
    """The text match's own member tasks, or None when this call resolved no match;
    its ids drive the scan in task-id order, so a per-id plan walks each index."""
    # Review: gating this on `q and search_tasks` too was weighed and rejected:
    # `text_task_ids` is set only by `with_text_task_ids`, which requires both.
    if filters.text_task_ids is None:
        return None
    found = sa.bindparam(
        "text_task_ids", filters.text_task_ids, type_=ARRAY(sa.Uuid), unique=True
    )
    task_ids = sa.func.unnest(found).column_valued("task_id")
    matched = sa.select(task_ids).order_by(task_ids).subquery("matched")
    return (
        sa.select(Membership.dataset_id, Task.task_id, Task.domain, Task.category)
        .select_from(matched)
        .join(Task, Task.task_id == matched.c.task_id)
        .join(Membership, member_task_join())
        .where(visible_to(principal))
        .subquery("members")
    )


def _live_pairs(
    principal: Principal | None, filters: PublicationFilters
) -> sa.Select[tuple[UUID, str | None, str | None, str | None, str | None]]:
    """Pairs from every member the viewer sees, narrowed to the text match's tasks."""
    matched = _text_members(principal, filters)
    if matched is not None:
        return facet_pairs(matched)
    text_only = replace(filters, domains=(), capabilities=())
    members = (
        matching_members(principal, text_only)
        .add_columns(Task.domain, Task.category)
        .subquery("members")
    )
    return facet_pairs(members)


def _selected(filters: PublicationFilters) -> dict[TaxonomyAxis, tuple[str, ...]]:
    """Each axis's selected terms."""
    return {
        TaxonomyAxis.DOMAIN: filters.domains,
        TaxonomyAxis.CAPABILITY: filters.capabilities,
    }


def _counts(
    principal: Principal | None,
    filters: PublicationFilters,
    source: sa.Select[tuple[UUID, str | None, str | None, str | None, str | None]]
    | sa.CompoundSelect,
    *,
    marks: bool,
) -> sa.CompoundSelect:
    """Distinct current publications per term; each axis applies the other's selection.
    With *marks*, `MARKED` and `STAMPED` rows carry its snapshot's marks and stamp."""
    pairs = source.cte("facet_pairs")
    # The pairs already carry the text match; current names and metadata remain.
    conditions = publication_conditions(principal, filters, membership_joined=True)
    selected = _selected(filters)
    queries = []
    for axis, other in zip(AXES, reversed(AXES), strict=True):
        key = pairs.c[f"{axis.value}_key"]
        label = pairs.c[f"{axis.value}_label"]
        query = (
            sa.select(
                sa.literal(axis.value).label("axis"),
                key.label("term_key"),
                label.label("label"),
                sa.func.count(sa.distinct(pairs.c.dataset_id)).label("benchmark_count"),
            )
            .select_from(pairs)
            .join(Publication, Publication.dataset_id == pairs.c.dataset_id)
            .join(Dataset, Dataset.dataset_id == Publication.dataset_id)
            .where(key.is_not(None), *conditions)
            .group_by(key, label)
        )
        if selected[other]:
            wanted = controlled_filter_keys(other, selected[other])
            query = query.where(pairs.c[f"{other.value}_key"].in_(wanted))
        queries.append(query)
    if marks:
        queries.append(
            sa.select(
                sa.literal(MARKED),
                sa.cast(Stale.dataset_id, sa.String),
                sa.null(),
                sa.literal(0),
            )
        )
        queries.append(
            sa.select(
                sa.literal(STAMPED),
                SiteCounts.facets_taxonomy_version,
                sa.null(),
                sa.literal(0),
            )
        )
    return sa.union_all(*queries).order_by("axis", sa.desc("benchmark_count"), "label")


async def benchmark_facets(
    principal: Principal | None,
    session: AsyncSession,
    filters: PublicationFilters,
) -> DatasetFacets:
    """Counts from stored pairs, or live for a task-text search or pairs not yet built.
    A stored count reruns for a mark it read stored, and live when its stamp moved."""
    source: (
        sa.Select[tuple[UUID, str | None, str | None, str | None, str | None]]
        | sa.CompoundSelect
        | None
    ) = None
    marked: list[UUID] = []
    if filters.q and filters.search_tasks:
        filters = await with_text_task_ids(filters)
        source = _live_pairs(principal, filters)
    else:
        # Review: folding this read into the facet query was weighed and rejected:
        # planned without the marked ids, its marked branch seq-scanned tasks,
        # memberships and assignments (measured 2026-11-14). The count returns its own
        # snapshot's marks, so one committed after this read is still read live.
        marks = sa.select(sa.func.array_agg(sa.distinct(Stale.dataset_id)))
        built, read = (
            await session.execute(
                sa.select(SiteCounts.facets_taxonomy_version, marks.scalar_subquery())
            )
        ).one()
        marked = read or []
        if built != TAXONOMY_REGISTRY.version:
            source = _live_pairs(principal, filters)
    # Review: "no retry bound" was shown invalid: a rerun needs a mark not yet in
    # `marked`, which only grows, so passes are at most one per publication plus one;
    # once live, `_counts` returns no mark or stamp rows and the next pass breaks.
    # No cap: no measured incident needs one (Code rule 12).
    while True:
        statement = _counts(
            principal,
            filters,
            source if source is not None else _stored_pairs(principal, marked),
            marks=source is None,
        )
        rows = (await session.execute(statement)).all()
        stamps = [row[1] for row in rows if row[0] == STAMPED]
        unread = {UUID(row[1]) for row in rows if row[0] == MARKED}.difference(marked)
        if stamps and stamps[0] != TAXONOMY_REGISTRY.version:
            source = _live_pairs(principal, filters)
        elif unread:
            marked = [*marked, *unread]
        else:
            break
    return _facets_from_rows(rows, filters)


def _facets_from_rows(
    rows: Sequence[sa.Row[tuple[str, str, str | None, int]]],
    filters: PublicationFilters,
) -> DatasetFacets:
    """The response from a count's term rows, skipping its mark and stamp rows; each
    selected registry term the rows lack is listed with a count of zero."""
    selected = _selected(filters)
    values: dict[str, list[DatasetFacetValue]] = {axis.value: [] for axis in AXES}
    for axis_value, key_value, label_value, total in rows:
        if axis_value in (MARKED, STAMPED):
            continue
        values[axis_value].append(
            DatasetFacetValue(
                key=key_value,
                label=label_value,
                value=label_value,
                benchmark_count=total,
            )
        )
    for axis in AXES:
        present = {item.key for item in values[axis.value]}
        for wanted_key in controlled_filter_keys(axis, selected[axis]):
            known = TAXONOMY_REGISTRY.term(axis, wanted_key)
            if known is not None and wanted_key not in present:
                values[axis.value].append(
                    DatasetFacetValue(
                        key=wanted_key,
                        label=known.label,
                        value=known.label,
                        benchmark_count=0,
                    )
                )
                present.add(wanted_key)
    return DatasetFacets(
        domains=values["domain"],
        capabilities=values["capability"],
        categories=values["capability"],
    )
