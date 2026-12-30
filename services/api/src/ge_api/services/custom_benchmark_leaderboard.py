"""Project proven private benchmark attempts onto selected exact task versions."""

from __future__ import annotations

import json
from collections import defaultdict
from collections.abc import Sequence
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from ge_api.db.base import uuid_array
from ge_api.db.tables import (
    BenchmarkMembershipSnapshot,
    CustomBenchmark,
    CustomBenchmarkTask,
    RunGroup,
    RunGroupTask,
    RunGroupTaskRevision,
    Task,
    Trial,
)
from ge_api.schemas import (
    BenchmarkLeaderboardPage,
    BenchmarkLeaderboardRevision,
)
from ge_api.services.benchmark_access import shared_group
from ge_api.services.custom_benchmark_run_scores import private_group_scope
from ge_api.services.dataset_leaderboard import (
    eligible_round_trials,
)
from ge_api.services.group_owners import benchmark_owner
from ge_api.services.leaderboard_facets import FacetFilter, filtered_rows
from ge_api.services.leaderboard_groups import (
    comparison_leaderboard,
    counted_private_group,
    saved_groups,
    visible_run_scope,
)
from ge_api.services.leaderboard_scoring import (
    BenchmarkRevisionNotFound,
    incomplete_rows,
    leaderboard_row,
    rank_rows,
    sample_roots,
    score_samples,
)
from ge_api.services.leaderboard_scoring import binary_pass_at_k as binary_pass_at_k
from ge_api.services.leaderboard_settings import selected_members
from ge_api.services.leaderboard_sort import SortKey, order_page
from ge_api.services.leaderboard_sources import (
    ANY_TASK_VERSION,
    comparison_members,
    fetch_rows,
    task_sources,
)
from ge_api.services.leaderboard_workflows import (
    load_task_workflow_flags,
    scored_workflows,
)
from ge_api.services.ordinary_reader import reader_stored_group_page
from ge_api.services.run_groups import (
    custom_benchmark_membership_digest,
)
from ge_api.services.run_groups import (
    snapshot_digest as snapshot_digest,
)
from ge_api.services.score_state import scores_state
from ge_api.services.stored_leaderboard import (
    benchmark_read_evidence,
    store_read,
    stored_leaderboard_page,
)
from ge_api.services.task_access import (
    benchmark_member_tasks_query,
    is_live_public,
    public_snapshot_members,
)
from ge_core.ports.identity import Principal


def _snapshot_visible(
    principal: Principal | None, *, public: bool = False
) -> sa.ColumnElement[bool]:
    """List a snapshot through a group the viewer's leaderboard counts; on a live
    published benchmark, an unpinned one also requires `public_task()` members."""
    if public:
        group_rule = shared_group(None)
    elif principal is None:
        group_rule = shared_group(
            None, benchmark_id=BenchmarkMembershipSnapshot.benchmark_id
        )
    else:
        group_rule = sa.and_(*counted_private_group(principal))
    referenced = (
        sa.exists()
        .where(
            RunGroup.custom_benchmark_id == BenchmarkMembershipSnapshot.benchmark_id,
            RunGroup.benchmark_snapshot_digest == BenchmarkMembershipSnapshot.digest,
        )
        .correlate(BenchmarkMembershipSnapshot)
    )
    visible = (
        sa.exists()
        .where(
            RunGroup.custom_benchmark_id == BenchmarkMembershipSnapshot.benchmark_id,
            RunGroup.benchmark_snapshot_digest == BenchmarkMembershipSnapshot.digest,
            group_rule,
        )
        .correlate(BenchmarkMembershipSnapshot)
    )
    source_ids = BenchmarkMembershipSnapshot.comparison_source_group_ids
    comparison_visible = (
        sa.exists()
        .where(
            RunGroup.group_id == sa.any_(source_ids),
            RunGroup.custom_benchmark_id == BenchmarkMembershipSnapshot.benchmark_id,
            group_rule,
        )
        .correlate(BenchmarkMembershipSnapshot)
    )
    owner_comparison = (
        sa.false()
        if public or principal is None
        else sa.and_(
            source_ids.is_not(None),
            sa.exists()
            .where(
                CustomBenchmark.benchmark_id
                == BenchmarkMembershipSnapshot.benchmark_id,
                CustomBenchmark.owner_id == principal.user_id,
            )
            .correlate(BenchmarkMembershipSnapshot),
        )
    )
    unpinned: sa.ColumnElement[bool] = sa.or_(
        BenchmarkMembershipSnapshot.independent_comparison.is_(True),
        sa.and_(~referenced, source_ids.is_(None)),
    )
    if public:
        unpinned = sa.and_(
            unpinned, public_snapshot_members(BenchmarkMembershipSnapshot.members)
        )
    return sa.or_(
        owner_comparison,
        unpinned,
        visible,
        comparison_visible,
    )


async def _snapshot_evidence(
    session: AsyncSession,
    benchmark_id: UUID,
    groups: Sequence[RunGroup],
    revision: str | None,
    principal: Principal | None,
    *,
    public: bool = False,
) -> tuple[
    dict[str, dict[str, str]],
    dict[UUID, dict[str, str]],
    dict[str, list[dict[str, str]]],
]:
    """Load proven legacy membership, executed overrides and retained snapshots."""
    known: dict[str, dict[str, str]] = {}
    slots: dict[UUID, list[RunGroupTask]] = defaultdict(list)
    overrides: dict[UUID, dict[str, str]] = defaultdict(dict)
    if groups:
        # Review finding (PR 1140, over 32,767 run groups exceeds one IN bind) is edge:
        # no benchmark here comes near that many groups, so `.in_` stays.
        ids = [g.group_id for g in groups]
        for record in await fetch_rows(
            session,
            sa.select(RunGroupTask)
            .where(RunGroupTask.group_id.in_(ids))
            .order_by(RunGroupTask.ordinal),
        ):
            slot: RunGroupTask = record[0]
            slots[slot.group_id].append(slot)
        for record in await fetch_rows(
            session,
            sa.select(RunGroupTaskRevision).where(
                RunGroupTaskRevision.group_id.in_(ids)
            ),
        ):
            slot_revision: RunGroupTaskRevision = record[0]
            overrides[slot_revision.group_id][str(slot_revision.task_id)] = (
                slot_revision.revision_digest
            )
    for group in groups:
        selected = slots[group.group_id]
        base = {str(s.task_id): s.task_digest for s in selected}
        proof = custom_benchmark_membership_digest(
            benchmark_id,
            [(s.ordinal, str(s.task_id), s.task_digest) for s in selected],
        )
        if proof == group.dataset_manifest_digest:
            known[proof] = base
    retained: dict[str, list[dict[str, str]]] = {
        record[0].digest: record[0].members
        for record in await fetch_rows(
            session,
            sa.select(BenchmarkMembershipSnapshot).where(
                BenchmarkMembershipSnapshot.benchmark_id == benchmark_id,
                _snapshot_visible(principal, public=public),
                BenchmarkMembershipSnapshot.digest.in_(
                    {revision} | {g.benchmark_snapshot_digest for g in groups}
                ),
            ),
        )
    }
    return known, overrides, retained


async def leaderboard_snapshots(
    session: AsyncSession,
    benchmark: CustomBenchmark,
    revision: str | None,
    principal: Principal | None,
) -> tuple[str, dict[str, dict[str, str]], dict[str, str], list[UUID], bool]:
    """Resolve full membership using snapshots or matching historical digests."""
    members: list[CustomBenchmarkTask] = [
        record[0]
        for record in await fetch_rows(
            session,
            benchmark_member_tasks_query(
                benchmark.benchmark_id, public=is_live_public(benchmark)
            ),
        )
    ]
    full_current = {str(m.task_id): m.task_digest for m in members}
    source_unavailable = False
    selected_source = full_current
    if benchmark.leaderboard_source_group_id:
        sources = await task_sources(
            session, benchmark, principal, benchmark.leaderboard_source_group_id
        )
        source_unavailable = not sources
        selected_source = {
            str(t.task_id): t.task_digest for g in sources for t in g.tasks
        }
    current = await comparison_members(
        session,
        selected_members(selected_source, benchmark.leaderboard_task_ids),
        benchmark.leaderboard_ignore_task_versions,
    )
    current_id = snapshot_digest(current)
    snapshots = {current_id: current}
    source = custom_benchmark_membership_digest(
        benchmark.benchmark_id,
        [(m.ordinal, str(m.task_id), m.task_digest) for m in members],
    )
    known = {source: full_current}
    groups: list[RunGroup] = [
        record[0]
        for record in await fetch_rows(
            session,
            sa.select(RunGroup)
            .where(*visible_run_scope(benchmark, principal))
            .order_by(RunGroup.created_at, RunGroup.group_id),
        )
    ]
    proven, overrides, retained = await _snapshot_evidence(
        session,
        benchmark.benchmark_id,
        groups,
        revision,
        principal,
        public=is_live_public(benchmark),
    )
    snapshots.update(
        {
            key: {m["task_id"]: m["task_digest"] for m in value}
            for key, value in retained.items()
        }
    )
    known.update(proven)
    pools: dict[str, str] = {}
    unresolved = []
    explicit_comparison = bool(
        benchmark.leaderboard_source_group_id
        or benchmark.leaderboard_ignore_task_versions
        or benchmark.leaderboard_task_ids is not None
        or revision in retained
    )
    for group in groups:
        if group.benchmark_snapshot_digest in retained:
            full = {
                m["task_id"]: m["task_digest"]
                for m in retained[group.benchmark_snapshot_digest]
            }
        elif group.dataset_manifest_digest in known:
            full = {**known[group.dataset_manifest_digest], **overrides[group.group_id]}
        else:
            if explicit_comparison:
                pools[str(group.group_id)] = current_id
                continue
            unresolved.append(group.group_id)
            continue
        identity = snapshot_digest(full)
        snapshots[identity] = full
        pools[str(group.group_id)] = identity
    return current_id, snapshots, pools, unresolved, source_unavailable


async def _matching_samples(
    session: AsyncSession,
    benchmark: CustomBenchmark,
    principal: Principal | None,
    members: dict[str, str],
    pools: dict[str, str],
    evidence: sa.CTE | None = None,
) -> sa.CTE | None:
    """Match selected task rules to *evidence* (stored eligible trials when None) as the
    scorer's samples; None when no pool or member could match."""
    selected_pools = list(pools)
    if not selected_pools or not members:
        return None
    if evidence is None:
        # Review (PR 4132, -O): the reader builder skips a missing fold before
        # scoring, so the live path here has a principal even without assertions.
        assert principal is not None
        evidence = _live_evidence(benchmark, principal)
    eligible = evidence
    exact = {
        key: value
        for key, value in members.items()
        if not value.startswith(ANY_TASK_VERSION)
    }
    families = {
        key: json.loads(value[1:])
        for key, value in members.items()
        if value.startswith("*[")
    }
    legacy = [UUID(key) for key, value in members.items() if value == ANY_TASK_VERSION]
    if legacy:
        for task_id, org, name in await session.execute(
            sa.select(Task.task_id, Task.org, Task.name).where(
                Task.task_id == sa.any_(uuid_array(legacy))
            )
        ):
            families[str(task_id)] = [org, name]
    # The private scope numbers every version as one, so a folded row's executed version
    # stays out, as live evidence has none and the scorer would report it.
    base = sa.select(
        *(column for column in eligible.c if column.name != "executed_version"),
        eligible.c.config_digest.label("config_key"),
        eligible.c.task_id.label("executed_task_id"),
    ).where(eligible.c.round_pool.in_(selected_pools))
    statements = []
    if exact:
        selected = sa.func.jsonb_each_text(sa.literal(exact, type_=JSONB)).table_valued(
            "key", "value"
        )
        statements.append(
            base.add_columns(
                selected.c.key.label("task_key"), sa.literal(0).label("match_order")
            ).join(
                selected,
                sa.and_(
                    eligible.c.ran_task_id == sa.cast(selected.c.key, sa.Uuid),
                    eligible.c.task_digest == selected.c.value,
                ),
            )
        )
    if families:
        selected = sa.func.jsonb_each(sa.literal(families, type_=JSONB)).table_valued(
            "key", sa.column("value", JSONB)
        )
        executed_task = aliased(Task)
        statements.append(
            base.add_columns(
                selected.c.key.label("task_key"), sa.literal(1).label("match_order")
            )
            .join(executed_task, executed_task.task_id == eligible.c.ran_task_id)
            .join(
                selected,
                sa.and_(
                    executed_task.org == selected.c.value[0].astext,
                    executed_task.name == selected.c.value[1].astext,
                ),
            )
        )
    if not statements:
        # Only legacy `*` members whose tasks were deleted: nothing can match.
        return None
    return sa.union_all(*statements).cte("leaderboard_samples")


def _live_evidence(benchmark: CustomBenchmark, principal: Principal) -> sa.CTE:
    """The benchmark's eligible trials as *principal* reads them, with the columns of a
    folded totals row the matcher reads (`leaderboard_totals.stored_evidence`)."""
    eligible = eligible_round_trials(
        private_group_scope(benchmark.benchmark_id, benchmark.owner_id, principal),
        rank_samples=True,
        include_run_metrics=False,
    )
    return (
        sa.select(
            eligible,
            Trial.task_digest,
            Trial.job_id,
            Trial.task_name,
            Trial.task_id.label("ran_task_id"),
        )
        .join(Trial, Trial.trial_id == eligible.c.trial_id)
        .cte("leaderboard_eligible")
    )


async def read_leaderboard(
    session: AsyncSession,
    benchmark: CustomBenchmark,
    principal: Principal,
    *,
    revision: str | None,
    limit: int,
    offset: int,
    group_id: UUID | None = None,
    partition_id: str | None = None,
    include_usage: bool = True,
    sort: Sequence[SortKey] = (),
    filters: FacetFilter | None = None,
) -> BenchmarkLeaderboardPage:
    """Serve an authorized stored page or score the viewer's current evidence."""
    if (
        group_id is not None
        and revision is None
        and principal.user_id != benchmark.owner_id
        and (
            reader_page := await reader_stored_group_page(
                session,
                principal,
                benchmark.benchmark_id,
                group_id,
                partition_id,
                sort=sort,
                offset=offset,
                limit=limit,
                filters=filters,
            )
        )
        is not None
    ):
        store_read(("benchmark", benchmark.benchmark_id), "readers")
        return reader_page
    if stored := await stored_leaderboard_page(
        session,
        benchmark,
        principal,
        revision=revision,
        group_id=group_id,
        partition_id=partition_id,
        sort=sort,
        offset=offset,
        limit=limit,
        filters=filters,
    ):
        return stored
    # Review finding (nothing bounds concurrent live reads) stands as decided: Code
    # rule 12 takes no cap without an incident, and production queued none of 38
    # leaderboard reads, 2026-12-04 to 12-08.
    return await benchmark_leaderboard(
        session,
        benchmark,
        principal,
        revision=revision,
        group_id=group_id,
        partition_id=partition_id,
        limit=limit,
        offset=offset,
        include_usage=include_usage,
        sort=sort,
        evidence=await benchmark_read_evidence(session, benchmark, principal),
        filters=filters,
    )


async def benchmark_leaderboard(
    session: AsyncSession,
    benchmark: CustomBenchmark,
    principal: Principal | None,
    *,
    revision: str | None,
    limit: int,
    offset: int,
    group_id: UUID | None = None,
    partition_id: str | None = None,
    include_usage: bool = True,
    sort: Sequence[SortKey] = (),
    evidence: sa.CTE | None = None,
    filters: FacetFilter | None = None,
) -> BenchmarkLeaderboardPage:
    """Rank complete rounds within a saved group or legacy benchmark revision over
    *evidence*, else live; `read_leaderboard` answers from a stored page first."""
    if group_id is not None:
        stored = await benchmark_owner(benchmark).definitions(session)
        group = next((g for g in saved_groups(stored) if g.group_id == group_id), None)
        if group is None:
            raise BenchmarkRevisionNotFound("unknown leaderboard group")
        if not group.legacy:
            return await comparison_leaderboard(
                session,
                benchmark,
                principal,
                group,
                partition_id,
                limit,
                offset,
                include_usage=include_usage,
                sort=sort,
                evidence=evidence,
                filters=filters,
            )
    (
        current,
        snapshots,
        pools,
        unresolved,
        source_unavailable,
    ) = await leaderboard_snapshots(session, benchmark, revision, principal)
    counts = {key: len(value) for key, value in snapshots.items()}
    for snapshot_record in await fetch_rows(
        session,
        sa.select(
            BenchmarkMembershipSnapshot.digest,
            sa.func.jsonb_array_length(BenchmarkMembershipSnapshot.members),
        ).where(
            BenchmarkMembershipSnapshot.benchmark_id == benchmark.benchmark_id,
            _snapshot_visible(principal, public=is_live_public(benchmark)),
        ),
    ):
        counts[snapshot_record[0]] = snapshot_record[1]
    chosen = current if revision is None else revision
    if chosen not in snapshots:
        raise BenchmarkRevisionNotFound("unknown benchmark revision")
    members = snapshots[chosen]
    updating, stale = await scores_state(session, [UUID(key) for key in members])
    samples = await _matching_samples(
        session, benchmark, principal, members, pools, evidence
    )
    scored = (
        await score_samples(session, samples, list(members))
        if samples is not None
        else {}
    )
    rows = [
        leaderboard_row(key, configuration, list(members))
        for key, configuration in scored.items()
    ]
    ranked = rank_rows(rows)
    progress = incomplete_rows(rows)
    task_ids = [UUID(label) for label in members]
    flags = await load_task_workflow_flags(session, benchmark, principal, task_ids)
    roots = sample_roots(scored)
    workflows = await scored_workflows(session, flags, [*ranked, *progress], roots)
    ranked = filtered_rows(ranked, filters)
    progress = filtered_rows(progress, filters)
    page = await order_page(
        session,
        ranked,
        roots,
        sort,
        offset=offset,
        limit=limit,
        include_usage=include_usage,
        incomplete=progress,
    )
    # Review (`pools` holds other revisions' runs) does not hold: `_matching_samples`
    # counts from every one of `pools` too, by its members, so both admit the same runs.
    return BenchmarkLeaderboardPage(
        workflows=workflows,
        items=page,
        total=len(ranked),
        limit=limit,
        offset=offset,
        benchmark_id=benchmark.benchmark_id,
        revision=chosen,
        revisions=[
            BenchmarkLeaderboardRevision(
                digest=key, task_count=count, current=key == current
            )
            for key, count in counts.items()
        ],
        incomplete=progress,
        unresolved_group_ids=unresolved,
        ignore_task_versions=bool(members)
        and all(value.startswith(ANY_TASK_VERSION) for value in members.values()),
        source_unavailable=source_unavailable and revision is None,
        scores_updating=updating,
        scores_stale=stale,
    ).with_scored([*ranked, *progress], list(members), pools)
