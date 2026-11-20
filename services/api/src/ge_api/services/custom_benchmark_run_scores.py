"""A private benchmark's rounds: one run group's attempt at one target configuration.

A rebuild stores them for a covered reader; a live read uses the same eligible-trial
logic as the public leaderboard, with this benchmark's task source and pool key.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.base import uuid_array
from ge_api.db.tables import (
    AnalyzeGroupStats,
    AnalyzeJudgeStats,
    CustomBenchmark,
    RunGroup,
    RunGroupTask,
    RunGroupTaskRevision,
    StoredBenchmarkRoundRow,
    StoredBenchmarkRounds,
    Task,
    Trial,
)
from ge_api.leaderboard_serialization import public_configuration
from ge_api.schemas import (
    CustomBenchmarkRoundRead,
    CustomBenchmarkUnattributedFailuresRead,
    LeaderboardComparisonGroup,
)
from ge_api.services.analyze_parts import marks_of
from ge_api.services.benchmark_access import benchmark_evaluation_access
from ge_api.services.dataset_leaderboard import (
    RoundScope,
    eligible_round_trials,
    round_score_columns,
)
from ge_api.services.effective_effort import logged_levels, observed_efforts
from ge_api.services.group_owners import benchmark_owner
from ge_api.services.retained_metrics import retained_metrics_from_row
from ge_api.services.run_group_membership import group_job_membership
from ge_api.services.run_visibility import pinned_version_of
from ge_api.services.score_state import scores_state
from ge_api.services.task_access import visible_to
from ge_api.services.visibility import (
    run_group_evidence_allowed,
    trial_evidence_allowed,
)
from ge_core.ports.identity import Principal


@dataclass(frozen=True, slots=True)
class CustomBenchmarkRounds:
    """One page of rounds plus the failures no target configuration owns."""

    rows: list[CustomBenchmarkRoundRead]
    total: int
    unattributed: list[CustomBenchmarkUnattributedFailuresRead]
    #: Queued or failed projection, or a mark on a board this read passes.
    updating: bool = False
    stale: bool = False


@dataclass(frozen=True, slots=True)
class StoredRoundSource:
    """One round the store writes: the page payload plus the columns it orders by."""

    config_digest: str
    round_pool: str
    read: CustomBenchmarkRoundRead


@dataclass(frozen=True, slots=True)
class StoredRoundsWrite:
    """Every round and the coverage one rebuild stores for a benchmark."""

    sources: list[StoredRoundSource]
    unattributed: list[dict[str, Any]]
    trial_ids: list[UUID]
    run_group_ids: list[UUID]
    named_run_group_ids: list[UUID]
    task_ids: list[UUID]
    page_trial_ids: list[UUID]


def private_group_scope(
    benchmark_id: UUID, owner_id: str, principal: Principal
) -> RoundScope:
    """Authorized run groups of one benchmark: a trial joins by its lineage root job,
    which is a launched child or a slot replacement; the group id pools its rounds."""
    group = sa.orm.aliased(RunGroup, name="scored_group")
    member = sa.orm.aliased(RunGroupTask, name="scored_group_task")
    launched = group_job_membership(
        group_ids=sa.select(RunGroup.group_id).where(
            RunGroup.custom_benchmark_id == benchmark_id
        )
    )
    slot_task = sa.orm.aliased(Task, name="newer_slot_task")
    # Each slot's newer versions this reader may read: a counted regrade grades on the
    # newest one, and a changed task's evidence needs that task's own access.
    newer = (
        sa.select(
            RunGroupTask.group_id,
            RunGroupTask.task_id.label("slot_task_id"),
            Task.task_id,
            Task.digest.label("task_digest"),
        )
        .join(RunGroup, RunGroup.group_id == RunGroupTask.group_id)
        .join(slot_task, slot_task.task_id == RunGroupTask.task_id)
        .join(Task, pinned_version_of(ran=slot_task, pinned=Task))
        .where(
            RunGroup.custom_benchmark_id == benchmark_id,
            benchmark_evaluation_access(principal),
            run_group_evidence_allowed(principal),
            Task.task_id != slot_task.task_id,
            visible_to(principal),
        )
        .cte("newer_versions")
        .prefix_with("MATERIALIZED")
    )

    def ran_in_slot(group_id: Any, slot: Any) -> sa.ColumnElement[bool]:
        """The trial ran the slot's committed version or its group's recorded draft."""
        drafted = (
            sa.select(1)
            .where(
                RunGroupTaskRevision.group_id == group_id,
                RunGroupTaskRevision.task_id == Trial.task_id,
                RunGroupTaskRevision.revision_digest == Trial.task_digest,
            )
            .correlate_except(RunGroupTaskRevision)
            .exists()
        )
        return sa.and_(
            slot.task_id == Trial.task_id,
            sa.or_(slot.task_digest == Trial.task_digest, drafted),
        )

    def lineage(statement: sa.Select[Any]) -> sa.Select[Any]:
        """Keep trials of a task some group of this benchmark selected, or of a newer
        version of it the reader may read; `rounds` keys each to its root's slot."""
        # One EXISTS over both sets keeps main's semi-join; an OR of two EXISTS ran
        # per harbor trial (RandomBench, 2026-11-03: 0.08 s to 1.4 s).
        slots = sa.union_all(
            sa.select(
                RunGroupTask.group_id, RunGroupTask.task_id, RunGroupTask.task_digest
            )
            .join(RunGroup, RunGroup.group_id == RunGroupTask.group_id)
            .where(
                RunGroup.custom_benchmark_id == benchmark_id,
                benchmark_evaluation_access(principal),
                run_group_evidence_allowed(principal),
            ),
            sa.select(newer.c.group_id, newer.c.task_id, newer.c.task_digest),
        ).subquery("lineage_slots")
        pinned = (
            sa.select(1)
            .select_from(slots)
            .where(ran_in_slot(slots.c.group_id, slots.c))
            .correlate(Trial)
            .exists()
        )
        return statement.where(pinned, trial_evidence_allowed(principal))

    def rounds(statement: sa.Select[Any], root_agent_job: Any) -> sa.Select[Any]:
        """Join the group that launched the lineage root and the slot it launched in."""
        regraded = (
            sa.select(1)
            .select_from(newer)
            .where(
                newer.c.group_id == member.group_id,
                newer.c.slot_task_id == member.task_id,
                newer.c.task_id == Trial.task_id,
                newer.c.task_digest == Trial.task_digest,
            )
            .correlate(member, Trial)
            .exists()
        )
        return (
            statement.join(launched, launched.c.job_id == root_agent_job.job_id)
            .join(
                group,
                sa.and_(
                    group.group_id == launched.c.group_id,
                    group.custom_benchmark_id == benchmark_id,
                    benchmark_evaluation_access(principal, group),
                    run_group_evidence_allowed(principal, group),
                ),
            )
            .join(
                member,
                sa.and_(
                    member.group_id == group.group_id,
                    member.task_id == launched.c.task_id,
                ),
            )
            .where(sa.or_(ran_in_slot(group.group_id, member), regraded))
        )

    return RoundScope(
        restrict_lineage=lineage,
        restrict_rounds=rounds,
        round_pool=sa.cast(group.group_id, sa.Text),
        slot_task_id=member.task_id,
    )


def _ratio(
    numerator: float | int | None, denominator: float | int | None
) -> float | None:
    """`numerator / denominator`, or None when either is missing or the divisor is 0."""
    if numerator is None or not denominator:
        return None
    return float(numerator) / float(denominator)


def _sorted_ids(ids: Iterable[UUID]) -> list[UUID]:
    """Unique ids in one order, so two stores of the same set match."""
    return sorted(set(ids), key=str)


async def custom_benchmark_rounds(
    session: AsyncSession,
    benchmark: CustomBenchmark,
    principal: Principal,
    *,
    limit: int,
    offset: int,
    group_id: UUID | None = None,
) -> CustomBenchmarkRounds:
    """Rank the benchmark's rounds, complete ones first; unknown cost, tokens or
    runtime reduce coverage, never eligibility."""
    rounds, _sources = await _ranked_rounds(
        session,
        benchmark,
        principal,
        limit=limit,
        offset=offset,
        group_id=group_id,
    )
    return rounds


async def _ranked_rounds(
    session: AsyncSession,
    benchmark: CustomBenchmark,
    principal: Principal,
    *,
    limit: int | None,
    offset: int,
    group_id: UUID | None = None,
    for_store: bool = False,
) -> tuple[CustomBenchmarkRounds, list[StoredRoundSource]]:
    """Rank one page of rounds, or every round when the store asks.

    A store build skips the live task-state read; `limit` None omits the page clause.
    """
    scope = private_group_scope(benchmark.benchmark_id, benchmark.owner_id, principal)
    if for_store:
        updating, stale = False, False
    else:
        tasks = (
            sa.select(RunGroupTask.task_id)
            .join(RunGroup, RunGroup.group_id == RunGroupTask.group_id)
            .where(
                RunGroup.custom_benchmark_id == benchmark.benchmark_id,
                benchmark_evaluation_access(principal),
                run_group_evidence_allowed(principal),
                *([RunGroup.group_id == group_id] if group_id is not None else []),
            )
        )
        updating, stale = await scores_state(
            session, list(await session.scalars(tasks))
        )
    # Review finding (a never-retried failure shifts later attempts into its round)
    # stands: rounds number the trials currently eligible, as the public leaderboard
    # does (dataset_leaderboard.py ordinal note); a slot-based numbering would change
    # that shared round definition and is the principal's call.
    eligible = eligible_round_trials(scope)
    reward_with_cost = sa.case((eligible.c.cost_usd.is_not(None), eligible.c.reward))
    both_cache = sa.and_(
        eligible.c.n_cache_tokens.is_not(None), eligible.c.n_input_tokens.is_not(None)
    )
    scores = (
        sa.select(
            eligible.c.config_digest,
            eligible.c.config,
            eligible.c.round_pool,
            eligible.c.round_number,
            *round_score_columns(eligible),
            sa.func.max(eligible.c.reward).label("best_grade"),
            sa.func.count().filter(eligible.c.solved.is_(True)).label("full_marks"),
            sa.func.sum(reward_with_cost).label("reward_with_cost"),
            sa.func.sum(eligible.c.n_input_tokens).label("input_tokens"),
            sa.func.sum(eligible.c.n_cache_tokens).label("cache_tokens"),
            sa.func.sum(eligible.c.n_output_tokens).label("output_tokens"),
            sa.func.count(eligible.c.n_input_tokens).label("token_covered_tasks"),
            sa.func.sum(sa.case((both_cache, eligible.c.n_cache_tokens))).label(
                "ratio_cache"
            ),
            sa.func.sum(sa.case((both_cache, eligible.c.n_input_tokens))).label(
                "ratio_input"
            ),
            sa.func.count().filter(eligible.c.timeout_zero).label("timeout_trials"),
        )
        .group_by(
            eligible.c.config_digest,
            eligible.c.config,
            eligible.c.round_pool,
            eligible.c.round_number,
        )
        .cte("private_round_scores")
    )
    pool_group = sa.cast(RunGroup.group_id, sa.Text) == scores.c.round_pool
    selected = (
        sa.select(
            scores,
            RunGroup.group_id,
            RunGroup.created_at.label("group_submitted_at"),
            RunGroup.selected_task_count,
            (scores.c.covered_tasks >= RunGroup.selected_task_count).label("complete"),
        )
        .join(RunGroup, pool_group)
        .where(*([RunGroup.group_id == group_id] if group_id is not None else []))
        .cte("private_rounds")
    )
    total = int(
        await session.scalar(sa.select(sa.func.count()).select_from(selected)) or 0
    )
    page = sa.select(selected).order_by(
        selected.c.complete.desc(),
        selected.c.score.desc(),
        selected.c.completed_at.desc(),
        selected.c.group_id,
        selected.c.config_digest,
        selected.c.round_number,
    )
    ordered = page if limit is None else page.limit(limit).offset(offset)
    page_rows = (await session.execute(ordered)).mappings().all()
    graded, errors, unattributed = await _target_totals(session, scope, eligible)
    # A group with no round at all appears on no page, so the first page lists it.
    ranked = set(await session.scalars(sa.select(selected.c.group_id).distinct()))
    shown = {row["group_id"] for row in page_rows}
    failures = [
        CustomBenchmarkUnattributedFailuresRead(group_id=group, failed_trials=count)
        for group, count in sorted(unattributed.items(), key=lambda item: str(item[0]))
        if group_id in (None, group)
        and (group in shown or (offset == 0 and group not in ranked))
    ]
    if not page_rows:
        return CustomBenchmarkRounds([], total, failures, updating, stale), []

    judges = await _round_judges(
        session, eligible, [r["round_pool"] for r in page_rows]
    )
    observed = await observed_efforts(session, {r["config_digest"] for r in page_rows})
    sources: list[StoredRoundSource] = []
    rows = []
    for row in page_rows:
        key = (row["round_pool"], row["config_digest"])
        covered = int(row["covered_tasks"])
        error_trials = errors.get(key, 0)
        cost_covered = int(row["cost_covered_tasks"])
        full_marks = int(row["full_marks"])
        read = CustomBenchmarkRoundRead(
            group_id=row["group_id"],
            group_submitted_at=row["group_submitted_at"],
            configuration=public_configuration(
                row["config"],
                judges.get(key + (int(row["round_number"]),), []),
                levels=logged_levels(
                    row["config"]["harness"],
                    row["config"]["model_name"],
                    observed.get(row["config_digest"], ()),
                ),
            ),
            round_number=row["round_number"],
            score=float(row["score"]),
            best_grade=float(row["best_grade"]),
            task_count=row["selected_task_count"],
            covered_tasks=covered,
            complete=bool(row["complete"]),
            completed_at=row["completed_at"],
            full_marks_tasks=full_marks,
            retained_metrics=retained_metrics_from_row(row),
            cost_usd=float(row["cost_usd"]) if cost_covered else None,
            cost_covered_tasks=cost_covered,
            cost_per_full_marks_task=(
                _ratio(row["cost_usd"], full_marks) if cost_covered else None
            ),
            reward_per_dollar=_ratio(row["reward_with_cost"], row["cost_usd"]),
            input_tokens=_count(row["input_tokens"]),
            cache_tokens=_count(row["cache_tokens"]),
            output_tokens=_count(row["output_tokens"]),
            token_covered_tasks=row["token_covered_tasks"],
            cache_ratio=_ratio(row["ratio_cache"], row["ratio_input"]),
            runtime_seconds=(
                float(row["runtime_seconds"]) if row["runtime_covered_tasks"] else None
            ),
            runtime_covered_tasks=row["runtime_covered_tasks"],
            attempt_count=int(row["attempt_count"]),
            retry_rate=(int(row["attempt_count"]) - covered) / covered,
            timeout_trials=row["timeout_trials"],
            timeout_rate=row["timeout_trials"] / covered,
            error_trials=error_trials,
            error_rate=error_trials / (error_trials + graded[key]),
        )
        rows.append(read)
        if for_store:
            sources.append(
                StoredRoundSource(
                    config_digest=str(row["config_digest"]),
                    round_pool=str(row["round_pool"]),
                    read=read,
                )
            )
    return CustomBenchmarkRounds(rows, total, failures, updating, stale), sources


async def rounds_for_store(
    session: AsyncSession, benchmark: CustomBenchmark, principal: Principal
) -> StoredRoundsWrite:
    """Every round and the coverage one rebuild stores, in the owner's principal."""
    rounds, sources = await _ranked_rounds(
        session, benchmark, principal, limit=None, offset=0, for_store=True
    )
    scope = private_group_scope(benchmark.benchmark_id, benchmark.owner_id, principal)
    trial_ids, run_group_ids, task_ids, page_trial_ids = await _stored_coverage(
        session, scope, principal, benchmark.benchmark_id
    )
    return StoredRoundsWrite(
        sources=sources,
        unattributed=[item.model_dump(mode="json") for item in rounds.unattributed],
        trial_ids=trial_ids,
        run_group_ids=run_group_ids,
        named_run_group_ids=list(run_group_ids),
        task_ids=task_ids,
        page_trial_ids=page_trial_ids,
    )


async def _stored_coverage(
    session: AsyncSession, scope: RoundScope, principal: Principal, benchmark_id: UUID
) -> tuple[list[UUID], list[UUID], list[UUID], list[UUID]]:
    """Graded trial ids, run groups, task ids and every eligible trial id.

    Graded and ungraded trials are separate statements; their CTE names collide.
    """
    graded = list(
        await session.scalars(sa.select(eligible_round_trials(scope).c.trial_id))
    )
    ungraded = list(
        await session.scalars(
            sa.select(eligible_round_trials(scope, ungraded=True).c.trial_id)
        )
    )
    page_trial_ids = _sorted_ids([*graded, *ungraded])
    trial_ids = _sorted_ids(graded)
    run_group_ids = _sorted_ids(
        await session.scalars(
            sa.select(RunGroup.group_id).where(
                RunGroup.custom_benchmark_id == benchmark_id,
                benchmark_evaluation_access(principal),
                run_group_evidence_allowed(principal),
            )
        )
    )
    slot_ids: list[UUID] = []
    if run_group_ids:
        slot_ids = list(
            await session.scalars(
                sa.select(RunGroupTask.task_id).where(
                    RunGroupTask.group_id == sa.any_(uuid_array(run_group_ids))
                )
            )
        )
    trial_task_ids: list[UUID] = []
    if page_trial_ids:
        trial_task_ids = list(
            await session.scalars(
                sa.select(Trial.task_id).where(
                    Trial.trial_id == sa.any_(uuid_array(page_trial_ids))
                )
            )
        )
    task_ids = _sorted_ids([*slot_ids, *trial_task_ids])
    return trial_ids, run_group_ids, task_ids, page_trial_ids


async def stored_rounds_page(
    session: AsyncSession,
    header: StoredBenchmarkRounds,
    *,
    principal: Principal,
    limit: int,
    offset: int,
    group_id: UUID | None = None,
) -> CustomBenchmarkRounds:
    """One page of stored rounds, re-filtering failures the way a live page does."""
    filters = [StoredBenchmarkRoundRow.benchmark_id == header.benchmark_id]
    if group_id is not None:
        filters.append(StoredBenchmarkRoundRow.group_id == group_id)
    total = int(
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(StoredBenchmarkRoundRow)
            .where(*filters)
        )
        or 0
    )
    ranked = set(
        await session.scalars(
            sa.select(StoredBenchmarkRoundRow.group_id).where(*filters).distinct()
        )
    )
    page_rows = list(
        await session.scalars(
            sa.select(StoredBenchmarkRoundRow)
            .where(*filters)
            .order_by(
                StoredBenchmarkRoundRow.complete.desc(),
                StoredBenchmarkRoundRow.score.desc(),
                StoredBenchmarkRoundRow.completed_at.desc(),
                StoredBenchmarkRoundRow.group_id,
                StoredBenchmarkRoundRow.config_digest,
                StoredBenchmarkRoundRow.round_number,
            )
            .limit(limit)
            .offset(offset)
        )
    )
    shown = {row.group_id for row in page_rows}
    failures = [
        item
        for item in (
            CustomBenchmarkUnattributedFailuresRead.model_validate(raw)
            for raw in header.unattributed_failures
        )
        if group_id in (None, item.group_id)
        and (item.group_id in shown or (offset == 0 and item.group_id not in ranked))
    ]
    updating, stale = await _stored_rounds_flags(session, header, principal, group_id)
    rows = [CustomBenchmarkRoundRead.model_validate(row.payload) for row in page_rows]
    return CustomBenchmarkRounds(rows, total, failures, updating, stale)


def _comparison_covers(group: LeaderboardComparisonGroup, run_id: UUID) -> bool:
    """Whether this saved comparison's definition covers one run."""
    runs = group.run_group_ids
    if group.legacy or runs is None:
        return True
    return run_id in runs


async def _stored_flag_scope(
    session: AsyncSession,
    header: StoredBenchmarkRounds,
    principal: Principal,
    group_id: UUID | None,
) -> tuple[list[UUID], list[UUID]]:
    """Tasks and boards this read's flags cover: every group board and the judge, or,
    for a run the viewer may see, the comparisons whose definition covers that run."""
    if group_id is None:
        boards = list(
            await session.scalars(
                sa.select(AnalyzeGroupStats.board_id).where(
                    AnalyzeGroupStats.benchmark_id == header.benchmark_id
                )
            )
        )
        judge = await session.scalar(
            sa.select(AnalyzeJudgeStats.board_id).where(
                AnalyzeJudgeStats.benchmark_id == header.benchmark_id
            )
        )
        if judge is not None:
            boards.append(judge)
        return list(header.task_ids), boards
    benchmark = await session.get(CustomBenchmark, header.benchmark_id)
    if benchmark is None:
        return [], []
    tasks = list(
        await session.scalars(
            sa.select(RunGroupTask.task_id)
            .join(RunGroup, RunGroup.group_id == RunGroupTask.group_id)
            .where(
                RunGroup.custom_benchmark_id == header.benchmark_id,
                RunGroup.group_id == group_id,
                benchmark_evaluation_access(principal),
                run_group_evidence_allowed(principal),
            )
        )
    )
    # `leaderboard_groups` imports this module, so the import stays inside the call.
    from ge_api.services.leaderboard_groups import saved_groups

    covering = [
        group.group_id
        for group in saved_groups(await benchmark_owner(benchmark).definitions(session))
        if _comparison_covers(group, group_id)
    ]
    if not covering:
        return tasks, []
    return tasks, list(
        await session.scalars(
            sa.select(AnalyzeGroupStats.board_id).where(
                AnalyzeGroupStats.benchmark_id == header.benchmark_id,
                AnalyzeGroupStats.group_id.in_(covering),
            )
        )
    )


async def _stored_rounds_flags(
    session: AsyncSession,
    header: StoredBenchmarkRounds,
    principal: Principal,
    group_id: UUID | None,
) -> tuple[bool, bool]:
    """Updating while a covered task is queued or a board this read passes is marked;
    stale stays a failed projection, and a definition mark still serves stored rows."""
    task_ids, board_ids = await _stored_flag_scope(session, header, principal, group_id)
    updating, stale = await scores_state(session, task_ids)
    if board_ids:
        updating = updating or bool(await marks_of(session, board_ids))
    return updating, stale


def _count(value: Any) -> int | None:
    """A summed count as an int, keeping None for 'no trial reported it'."""
    return None if value is None else int(value)


async def _round_judges(
    session: AsyncSession, eligible: sa.CTE, pools: list[str]
) -> dict[tuple[str, str, int], list[dict[str, Any]]]:
    """Each round's judges with their trial counts, keyed by pool, digest and round."""
    result = await session.execute(
        sa.select(
            eligible.c.round_pool,
            eligible.c.config_digest,
            eligible.c.round_number,
            eligible.c.judge,
            sa.func.count().label("trial_count"),
        )
        .where(eligible.c.round_pool.in_(pools))
        .group_by(
            eligible.c.round_pool,
            eligible.c.config_digest,
            eligible.c.round_number,
            eligible.c.judge,
        )
    )
    judges: dict[tuple[str, str, int], list[dict[str, Any]]] = defaultdict(list)
    for pool, digest, number, judge, count in result.all():
        judges[(pool, digest, int(number))].append(
            {"judge": judge, "trial_count": count}
        )
    return judges


async def _target_totals(
    session: AsyncSession, scope: RoundScope, eligible: sa.CTE
) -> tuple[dict[tuple[str, str], int], dict[tuple[str, str], int], dict[UUID, int]]:
    """Per (group, digest): graded trials and errored trials; per group: errored
    trials that never resolved a configuration, which no target can own."""
    graded: dict[tuple[str, str], int] = {}
    result = await session.execute(
        sa.select(
            eligible.c.round_pool, eligible.c.config_digest, sa.func.count()
        ).group_by(eligible.c.round_pool, eligible.c.config_digest)
    )
    for pool, digest, count in result.all():
        graded[(pool, digest)] = int(count)
    failed = eligible_round_trials(scope, ungraded=True)
    errors: dict[tuple[str, str], int] = {}
    unattributed: dict[UUID, int] = {}
    result = await session.execute(
        sa.select(
            failed.c.round_pool, failed.c.config_digest, sa.func.count()
        ).group_by(failed.c.round_pool, failed.c.config_digest)
    )
    for pool, digest, count in result.all():
        if digest is None:
            unattributed[UUID(pool)] = int(count)
        else:
            errors[(pool, digest)] = int(count)
    return graded, errors, unattributed
