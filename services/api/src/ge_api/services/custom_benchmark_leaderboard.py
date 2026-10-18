"""Project proven private benchmark attempts onto selected exact task versions."""

from __future__ import annotations

import json
from collections import defaultdict
from collections.abc import Sequence
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from ge_api import leaderboard_budget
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
from ge_api.leaderboard_budget import ReadBudget, capacity_error
from ge_api.schemas import (
    BenchmarkLeaderboardPage,
    BenchmarkLeaderboardRevision,
)
from ge_api.services.benchmark_access import benchmark_evaluation_access
from ge_api.services.custom_benchmark_run_scores import private_group_scope
from ge_api.services.dataset_leaderboard import (
    eligible_round_trials,
)
from ge_api.services.leaderboard_groups import comparison_leaderboard, saved_groups
from ge_api.services.leaderboard_scoring import (
    BenchmarkRevisionNotFound,
    aggregate_configuration,
    rank_rows,
)
from ge_api.services.leaderboard_scoring import binary_pass_at_k as binary_pass_at_k
from ge_api.services.leaderboard_settings import selected_members
from ge_api.services.leaderboard_sources import (
    ANY_TASK_VERSION,
    comparison_members,
    task_sources,
)
from ge_api.services.leaderboard_usage import populate_usage
from ge_api.services.run_groups import (
    custom_benchmark_membership_digest,
)
from ge_api.services.run_groups import (
    snapshot_digest as snapshot_digest,
)
from ge_api.services.visibility import run_group_evidence_allowed
from ge_core.ports.identity import Principal


def _snapshot_visible(principal: Principal) -> sa.ColumnElement[bool]:
    """Hide snapshots referenced exclusively by another principal's private groups."""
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
            run_group_evidence_allowed(principal),
        )
        .correlate(BenchmarkMembershipSnapshot)
    )
    source_ids = BenchmarkMembershipSnapshot.comparison_source_group_ids
    comparison_visible = (
        sa.exists()
        .where(
            RunGroup.group_id == sa.any_(source_ids),
            RunGroup.custom_benchmark_id == BenchmarkMembershipSnapshot.benchmark_id,
            run_group_evidence_allowed(principal),
        )
        .correlate(BenchmarkMembershipSnapshot)
    )
    owner_comparison = sa.and_(
        source_ids.is_not(None),
        sa.exists()
        .where(
            CustomBenchmark.benchmark_id == BenchmarkMembershipSnapshot.benchmark_id,
            CustomBenchmark.owner_id == principal.user_id,
        )
        .correlate(BenchmarkMembershipSnapshot),
    )
    return sa.or_(
        owner_comparison,
        BenchmarkMembershipSnapshot.independent_comparison.is_(True),
        sa.and_(~referenced, source_ids.is_(None)),
        visible,
        comparison_visible,
    )


async def _snapshot_evidence(
    session: AsyncSession,
    benchmark_id: UUID,
    groups: Sequence[RunGroup],
    budget: ReadBudget,
    revision: str | None,
    principal: Principal,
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
        ids = [g.group_id for g in groups]
        for record in await budget.read(
            session,
            sa.select(RunGroupTask)
            .where(RunGroupTask.group_id.in_(ids))
            .order_by(RunGroupTask.ordinal),
        ):
            slot: RunGroupTask = record[0]
            slots[slot.group_id].append(slot)
        for record in await budget.read(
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
        for record in await budget.read(
            session,
            sa.select(BenchmarkMembershipSnapshot).where(
                BenchmarkMembershipSnapshot.benchmark_id == benchmark_id,
                _snapshot_visible(principal),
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
    budget: ReadBudget,
    revision: str | None,
    principal: Principal,
) -> tuple[str, dict[str, dict[str, str]], dict[str, str], list[UUID], bool]:
    """Resolve full membership using snapshots or matching historical digests."""
    members: list[CustomBenchmarkTask] = [
        record[0]
        for record in await budget.read(
            session,
            sa.select(CustomBenchmarkTask)
            .where(CustomBenchmarkTask.benchmark_id == benchmark.benchmark_id)
            .order_by(CustomBenchmarkTask.ordinal),
        )
    ]
    full_current = {str(m.task_id): m.task_digest for m in members}
    source_unavailable = False
    selected_source = full_current
    if benchmark.leaderboard_source_group_id:
        sources = await task_sources(
            session, benchmark, principal, budget, benchmark.leaderboard_source_group_id
        )
        source_unavailable = not sources
        selected_source = {
            str(t.task_id): t.task_digest for g in sources for t in g.tasks
        }
    current = await comparison_members(
        session,
        selected_members(selected_source, benchmark.leaderboard_task_ids),
        benchmark.leaderboard_ignore_task_versions,
        budget,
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
        for record in await budget.read(
            session,
            sa.select(RunGroup)
            .where(
                RunGroup.custom_benchmark_id == benchmark.benchmark_id,
                benchmark_evaluation_access(principal),
                run_group_evidence_allowed(principal),
            )
            .order_by(RunGroup.created_at, RunGroup.group_id),
        )
    ]
    proven, overrides, retained = await _snapshot_evidence(
        session, benchmark.benchmark_id, groups, budget, revision, principal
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
    cells = 0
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
        cells += len(full)
        if cells > leaderboard_budget.MAX_AGGREGATION_CELLS:
            raise capacity_error()
        identity = snapshot_digest(full)
        snapshots[identity] = full
        pools[str(group.group_id)] = identity
    return current_id, snapshots, pools, unresolved, source_unavailable


async def _matching_trials(
    session: AsyncSession,
    benchmark: CustomBenchmark,
    principal: Principal,
    members: dict[str, str],
    pools: dict[str, str],
    budget: ReadBudget,
) -> dict[str, list[dict[str, Any]]]:
    """Match selected task rules to eligible trials and group normalized evidence."""
    eligible = eligible_round_trials(
        private_group_scope(benchmark.benchmark_id, benchmark.owner_id, principal),
        rank_samples=True,
        include_run_metrics=False,
    )
    selected_pools = list(pools)
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    if selected_pools and members:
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
        legacy = [
            UUID(key) for key, value in members.items() if value == ANY_TASK_VERSION
        ]
        if legacy:
            for family_record in await budget.read(
                session,
                sa.select(Task.task_id, Task.org, Task.name).where(
                    Task.task_id.in_(
                        sa.select(
                            sa.cast(
                                sa.func.jsonb_array_elements_text(
                                    sa.literal(list(map(str, legacy)), type_=JSONB)
                                ),
                                sa.Uuid,
                            )
                        )
                    )
                ),
            ):
                families[str(family_record[0])] = [family_record[1], family_record[2]]
        base = (
            sa.select(eligible, Trial.task_digest, Trial.job_id, Trial.task_name)
            .join(Trial, Trial.trial_id == eligible.c.trial_id)
            .where(eligible.c.round_pool.in_(selected_pools))
        )
        statements = []
        if exact:
            selected = sa.func.jsonb_each_text(
                sa.literal(exact, type_=JSONB)
            ).table_valued("key", "value")
            statements.append(
                base.add_columns(selected.c.key.label("leaderboard_task_id")).join(
                    selected,
                    sa.and_(
                        Trial.task_id == sa.cast(selected.c.key, sa.Uuid),
                        Trial.task_digest == selected.c.value,
                    ),
                )
            )
        if families:
            selected = sa.func.jsonb_each(
                sa.literal(families, type_=JSONB)
            ).table_valued("key", sa.column("value", JSONB))
            executed_task = aliased(Task)
            statements.append(
                base.add_columns(selected.c.key.label("leaderboard_task_id"))
                .join(executed_task, executed_task.task_id == Trial.task_id)
                .join(
                    selected,
                    sa.and_(
                        executed_task.org == selected.c.value[0].astext,
                        executed_task.name == selected.c.value[1].astext,
                    ),
                )
            )
        for statement in statements:
            for result in await budget.read(session, statement):
                record = dict(result._mapping)
                record["executed_task_id"] = record["task_id"]
                record["task_id"] = UUID(record["leaderboard_task_id"])
                grouped[record["config_digest"]].append(record)
    return grouped


async def benchmark_leaderboard(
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
) -> BenchmarkLeaderboardPage:
    """Rank complete rounds within a saved group or legacy benchmark revision."""
    if group_id is not None:
        group = next(
            (g for g in saved_groups(benchmark) if g.group_id == group_id), None
        )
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
            )
    budget = ReadBudget()
    (
        current,
        snapshots,
        pools,
        unresolved,
        source_unavailable,
    ) = await leaderboard_snapshots(session, benchmark, budget, revision, principal)
    counts = {key: len(value) for key, value in snapshots.items()}
    for snapshot_record in await budget.read(
        session,
        sa.select(
            BenchmarkMembershipSnapshot.digest,
            sa.func.jsonb_array_length(BenchmarkMembershipSnapshot.members),
        ).where(
            BenchmarkMembershipSnapshot.benchmark_id == benchmark.benchmark_id,
            _snapshot_visible(principal),
        ),
    ):
        counts[snapshot_record[0]] = snapshot_record[1]
    chosen = current if revision is None else revision
    if chosen not in snapshots:
        raise BenchmarkRevisionNotFound("unknown benchmark revision")
    members = snapshots[chosen]
    grouped = await _matching_trials(
        session, benchmark, principal, members, pools, budget
    )
    if len(grouped) * len(members) > leaderboard_budget.MAX_AGGREGATION_CELLS:
        raise capacity_error()
    rows = [aggregate_configuration(samples, members) for samples in grouped.values()]
    ranked = rank_rows(rows)
    if include_usage:
        await populate_usage(session, ranked[offset : offset + limit], grouped, budget)
    progress = sorted(
        (row for row in rows if row.mean_score is None),
        key=lambda row: (-row.covered_tasks, row.configuration_id),
    )
    return BenchmarkLeaderboardPage(
        items=ranked[offset : offset + limit],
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
    )
