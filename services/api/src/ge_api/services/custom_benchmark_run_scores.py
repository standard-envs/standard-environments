"""A private benchmark's rounds: one run group's attempt at one target configuration.

A rebuild stores them for a covered reader; a live read uses the same trials.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from pydantic import ValidationError
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, aggregate_order_by
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.base import uuid_array
from ge_api.db.tables import (
    AnalyzeGroupStats,
    AnalyzeJudgeStats,
    CustomBenchmark,
    RunGroup,
    RunGroupAttemptSlot,
    RunGroupTask,
    StoredBenchmarkRoundRow,
    StoredBenchmarkRounds,
    Task,
    Trial,
    TrialOutcome,
)
from ge_api.leaderboard_serialization import public_configuration
from ge_api.schemas import (
    CustomBenchmarkRoundRead,
    CustomBenchmarkRoundsPage,
    CustomBenchmarkUnattributedFailuresRead,
    LeaderboardComparisonGroup,
)
from ge_api.services.analyze_parts import marks_of
from ge_api.services.dataset_leaderboard import (
    RoundScope,
    _scoped_stored_trials,
    eligible_round_trials,
    round_score_columns,
)
from ge_api.services.effective_effort import logged_levels, observed_efforts
from ge_api.services.group_owners import benchmark_owner
from ge_api.services.leaderboard_groups import (
    _group_round_scope,
    is_public_benchmark,
    private_group_scope,
    saved_groups,
    visible_benchmark_runs,
)
from ge_api.services.retained_metrics import retained_metrics_from_row
from ge_api.services.run_group_freshness import (
    capture_rounds_coverage,
    rounds_candidates,
)
from ge_api.services.run_group_membership import group_job_membership
from ge_api.services.run_group_settlement import _unsettled
from ge_api.services.run_group_visibility import (
    bind_viewer,
    bound_ids,
    viewer_statement,
)
from ge_api.services.score_state import scores_state
from ge_api.services.stored_leaderboard import (
    StoredCoverage,
    viewer_may_read_stored_page,
)
from ge_api.services.task_access import QueryViewer, is_live_public, public_task
from ge_core.ports.identity import Principal


@dataclass(frozen=True, slots=True)
class CustomBenchmarkRounds:
    """One page of rounds plus the failures no target configuration owns."""

    rows: list[CustomBenchmarkRoundRead]
    total: int
    unattributed: list[CustomBenchmarkUnattributedFailuresRead]
    #: Queued or failed projection, a mark on a board this read passes, or a
    #: finished eligible trial this read covers that the stored page lacks.
    updating: bool = False
    stale: bool = False

    def page(
        self, benchmark_id: UUID, limit: int | None, offset: int
    ) -> CustomBenchmarkRoundsPage:
        """Serialize a window or the entire answer, including an empty first page."""
        return CustomBenchmarkRoundsPage(
            items=self.rows,
            total=self.total,
            limit=max(1, self.total) if limit is None else limit,
            offset=offset,
            benchmark_id=benchmark_id,
            unattributed_failures=self.unattributed,
            scores_updating=self.updating,
            scores_stale=self.stale,
        )


@dataclass(frozen=True, slots=True)
class StoredRoundSource:
    """One round the store writes: the page payload plus the columns it orders by.
    `trial_ids` are the graded trials that same statement aggregated."""

    config_digest: str
    round_pool: str
    read: CustomBenchmarkRoundRead
    trial_ids: tuple[UUID, ...] = ()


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
    coverage_group_ids: list[UUID] | None = None
    coverage_group_revisions: list[int] | None = None
    coverage_omissions: dict[str, list[str]] | None = None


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
    rounds, _sources, _ungraded = await _ranked_rounds(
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
) -> tuple[CustomBenchmarkRounds, list[StoredRoundSource], list[UUID]]:
    """Rank one page of rounds, or every round when the store asks.
    A store build skips the live task-state read; `limit` None omits the page clause."""
    scope = private_group_scope(benchmark.benchmark_id, benchmark.owner_id, principal)
    eligible = eligible_round_trials(scope)
    if for_store:
        updating, stale = False, False
    else:
        tasks = (
            sa.select(RunGroupTask.task_id)
            .join(RunGroup, RunGroup.group_id == RunGroupTask.group_id)
            .where(
                *visible_benchmark_runs(
                    benchmark.benchmark_id, principal, benchmark=benchmark
                ),
                *([RunGroup.group_id == group_id] if group_id is not None else []),
            )
        )
        if is_live_public(benchmark):
            tasks = tasks.join(Task, Task.task_id == RunGroupTask.task_id).where(
                public_task()
            )
        task_ids = list(await session.scalars(tasks))
        if is_live_public(benchmark):
            for ungraded in (False, True):
                source = (
                    eligible
                    if not ungraded
                    else eligible_round_trials(scope, ungraded=True)
                )
                counted_tasks = sa.select(source.c.task_id).distinct()
                if group_id is not None:
                    counted_tasks = counted_tasks.where(
                        source.c.round_pool == str(group_id)
                    )
                task_ids.extend(await session.scalars(counted_tasks))
        updating, stale = await scores_state(session, _sorted_ids(task_ids))
    # Review finding (a never-retried failure shifts later attempts into its round)
    # stands: rounds number the trials currently eligible, as the public leaderboard
    # does (dataset_leaderboard.py ordinal note); a slot-based numbering would change
    # that shared round definition and is the principal's call.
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
            *(
                [
                    sa.cast(
                        sa.func.array_agg(eligible.c.trial_id), ARRAY(sa.Uuid)
                    ).label("trial_ids")
                ]
                if for_store
                else []
            ),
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
    graded, errors, unattributed, ungraded_ids = await _target_totals(
        session, scope, eligible, for_store=for_store
    )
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
        return (
            CustomBenchmarkRounds([], total, failures, updating, stale),
            [],
            ungraded_ids,
        )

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
                    trial_ids=tuple(
                        item if isinstance(item, UUID) else UUID(str(item))
                        for item in (row["trial_ids"] or ())
                    ),
                )
            )
    return (
        CustomBenchmarkRounds(rows, total, failures, updating, stale),
        sources,
        ungraded_ids,
    )


async def rounds_for_store(
    session: AsyncSession, benchmark: CustomBenchmark, principal: Principal
) -> StoredRoundsWrite:
    """Every round and the coverage one rebuild stores, in the owner's principal.
    Graded and ungraded trial ids come from the same aggregate reads as the page."""
    rounds, sources, ungraded_ids = await _ranked_rounds(
        session, benchmark, principal, limit=None, offset=0, for_store=True
    )
    scope = private_group_scope(benchmark.benchmark_id, benchmark.owner_id, principal)
    graded_ids = _sorted_ids(
        trial_id for source in sources for trial_id in source.trial_ids
    )
    trial_ids, run_group_ids, task_ids, page_trial_ids = await _stored_coverage(
        session,
        scope,
        principal,
        benchmark.benchmark_id,
        graded_ids,
        _sorted_ids(ungraded_ids),
    )
    # Review note (local review #1): a trial committing after the aggregate reads is
    # absent from page_trial_ids, so capture lists it in coverage_omissions[group]; in
    # STA-868B every visible omission forces a recheck even at equal revision
    # (RES-868A §4 step 1: early-false requires zero omissions).
    freshness = await capture_rounds_coverage(
        session, benchmark.benchmark_id, page_trial_ids
    )
    return StoredRoundsWrite(
        sources=sources,
        unattributed=[item.model_dump(mode="json") for item in rounds.unattributed],
        trial_ids=trial_ids,
        run_group_ids=run_group_ids,
        named_run_group_ids=_sorted_ids(source.read.group_id for source in sources),
        task_ids=task_ids,
        page_trial_ids=page_trial_ids,
        coverage_group_ids=freshness.group_ids,
        coverage_group_revisions=freshness.group_revisions,
        coverage_omissions=freshness.omissions,
    )


async def _stored_coverage(
    session: AsyncSession,
    scope: RoundScope,
    principal: Principal,
    benchmark_id: UUID,
    graded_ids: list[UUID] | None = None,
    ungraded_ids: list[UUID] | None = None,
) -> tuple[list[UUID], list[UUID], list[UUID], list[UUID]]:
    """Graded trial ids, run groups, task ids and every eligible trial id.
    Given graded and ungraded lists are kept so no second read shifts coverage."""
    if graded_ids is None:
        graded = list(
            await session.scalars(sa.select(eligible_round_trials(scope).c.trial_id))
        )
    else:
        graded = graded_ids
    if ungraded_ids is None:
        ungraded = list(
            await session.scalars(
                sa.select(eligible_round_trials(scope, ungraded=True).c.trial_id)
            )
        )
    else:
        ungraded = ungraded_ids
    page_trial_ids = _sorted_ids([*graded, *ungraded])
    trial_ids = _sorted_ids(graded)
    run_group_ids = _sorted_ids(
        await session.scalars(
            sa.select(RunGroup.group_id).where(
                *visible_benchmark_runs(benchmark_id, principal)
            )
        )
    )
    slot_ids: list[UUID] = []
    if run_group_ids:
        live = is_public_benchmark(benchmark_id)
        slot_ids = list(
            await session.scalars(
                sa.select(RunGroupTask.task_id)
                .join(Task, Task.task_id == RunGroupTask.task_id)
                .where(
                    RunGroupTask.group_id == sa.any_(uuid_array(run_group_ids)),
                    sa.or_(~live, public_task()),
                )
            )
        )
    trial_task_ids = await _trial_task_ids(session, page_trial_ids)
    task_ids = _sorted_ids([*slot_ids, *trial_task_ids])
    return trial_ids, run_group_ids, task_ids, page_trial_ids


async def _trial_task_ids(
    session: AsyncSession, trial_ids: Sequence[UUID]
) -> set[UUID]:
    """Task versions used by the page's graded and ungraded trials."""
    if not trial_ids:
        return set()
    tasks = await session.scalars(
        sa.select(Trial.task_id)
        .where(Trial.trial_id == sa.any_(uuid_array(trial_ids)))
        .distinct()
    )
    return {task for task in tasks if task is not None}


@dataclass(frozen=True, slots=True)
class HeldRounds:
    """Page identity and flag inputs held across authorization and freshness reads."""

    benchmark_id: UUID
    computed_at: datetime
    generation: int
    page_trial_ids: tuple[UUID, ...]
    task_ids: tuple[UUID, ...]

    @classmethod
    def capture(cls, header: StoredBenchmarkRounds) -> HeldRounds:
        """Keep the original values even if the ORM instance is refreshed."""
        return cls(
            header.benchmark_id,
            header.computed_at,
            header.generation,
            tuple(header.page_trial_ids),
            tuple(header.task_ids),
        )

    async def tasks_for_access(
        self, session: AsyncSession, benchmark: CustomBenchmark
    ) -> tuple[UUID, ...]:
        """Check uncounted public tasks or private trials beyond their launched slot."""
        if is_live_public(benchmark):
            counted = await _trial_task_ids(session, self.page_trial_ids)
            return tuple(task for task in self.task_ids if task not in counted)
        if not self.page_trial_ids:
            return ()
        launched = group_job_membership(
            group_ids=sa.select(RunGroup.group_id).where(
                RunGroup.custom_benchmark_id == self.benchmark_id
            )
        )
        tasks = await session.scalars(
            sa.select(Trial.task_id)
            .outerjoin(TrialOutcome, TrialOutcome.trial_id == Trial.trial_id)
            .outerjoin(launched, launched.c.job_id == TrialOutcome.root_agent_job_id)
            .where(
                Trial.trial_id == sa.any_(uuid_array(self.page_trial_ids)),
                Trial.task_id.is_distinct_from(launched.c.task_id),
            )
            .distinct()
        )
        return tuple(task for task in tasks if task is not None)


async def checked_stored_rounds(
    session: AsyncSession,
    benchmark: CustomBenchmark,
    principal: Principal,
    *,
    limit: int | None,
    offset: int = 0,
    group_id: UUID | None = None,
) -> tuple[HeldRounds, CustomBenchmarkRoundsPage] | str:
    """Return the snapshot answer or the reason to read live."""
    header = await session.get(StoredBenchmarkRounds, benchmark.benchmark_id)
    if header is None:
        return "rounds_missing"
    held = HeldRounds.capture(header)
    coverage = StoredCoverage(
        header.trial_ids,
        header.run_group_ids,
        header.named_run_group_ids,
        await held.tasks_for_access(session, benchmark),
        held.page_trial_ids,
    )
    if not await viewer_may_read_stored_page(session, principal, benchmark, coverage):
        return "rounds_viewer"
    rounds = await stored_rounds_page(
        session,
        held,
        principal=principal,
        limit=limit,
        offset=offset,
        group_id=group_id,
    )
    if rounds is None:
        return "rounds_raced"
    return held, rounds.page(held.benchmark_id, limit, offset)


async def public_rounds_answer(
    session: AsyncSession, benchmark: CustomBenchmark
) -> tuple[HeldRounds, dict[str, Any]] | None:
    """Check the signed-in audience in the caller's repeatable snapshot."""
    from ge_api.services.board_keys import _stand_ins
    from ge_api.services.task_keys import SIGNED_IN_KEY

    if not is_live_public(benchmark):
        return None
    viewer = next(p for p, key in _stand_ins() if key == SIGNED_IN_KEY)
    answer = await checked_stored_rounds(session, benchmark, viewer, limit=None)
    if isinstance(answer, str):
        return None
    held, page = answer
    return held, page.model_dump(mode="json")


async def stored_rounds_page(
    session: AsyncSession,
    header: HeldRounds,
    *,
    principal: Principal,
    limit: int | None,
    offset: int,
    group_id: UUID | None = None,
) -> CustomBenchmarkRounds | None:
    """One page of the authorized generation, or None once that generation is gone.
    Total and page are one statement, so a commit between them cannot empty the page."""
    # A group filter in WHERE would drop the header when that group has no rows.
    row_match = (
        StoredBenchmarkRounds.benchmark_id == StoredBenchmarkRoundRow.benchmark_id
    )
    if group_id is not None:
        row_match = sa.and_(row_match, StoredBenchmarkRoundRow.group_id == group_id)
    authorized = sa.and_(
        StoredBenchmarkRounds.benchmark_id == header.benchmark_id,
        StoredBenchmarkRounds.computed_at == header.computed_at,
        StoredBenchmarkRounds.generation == header.generation,
    )
    totals = (
        sa.select(
            StoredBenchmarkRounds.unattributed_failures.label("unattributed_failures"),
            sa.func.count(StoredBenchmarkRoundRow.group_id).label("total"),
            sa.func.array_agg(sa.distinct(StoredBenchmarkRoundRow.group_id))
            .filter(StoredBenchmarkRoundRow.group_id.is_not(None))
            .label("ranked_ids"),
        )
        .select_from(StoredBenchmarkRounds)
        .outerjoin(StoredBenchmarkRoundRow, row_match)
        .where(authorized)
        .group_by(StoredBenchmarkRounds.benchmark_id)
        .subquery("stored_rounds_totals")
    )
    page_order = (
        StoredBenchmarkRoundRow.complete.desc(),
        StoredBenchmarkRoundRow.score.desc(),
        StoredBenchmarkRoundRow.completed_at.desc(),
        StoredBenchmarkRoundRow.group_id,
        StoredBenchmarkRoundRow.config_digest,
        StoredBenchmarkRoundRow.round_number,
    )
    page = (
        sa.select(
            StoredBenchmarkRoundRow.group_id.label("group_id"),
            StoredBenchmarkRoundRow.payload.label("payload"),
            StoredBenchmarkRoundRow.complete.label("complete"),
            StoredBenchmarkRoundRow.score.label("score"),
            StoredBenchmarkRoundRow.completed_at.label("completed_at"),
            StoredBenchmarkRoundRow.config_digest.label("config_digest"),
            StoredBenchmarkRoundRow.round_number.label("round_number"),
        )
        .join(
            StoredBenchmarkRounds,
            sa.and_(
                StoredBenchmarkRounds.benchmark_id
                == StoredBenchmarkRoundRow.benchmark_id,
                authorized,
            ),
        )
        .where(
            StoredBenchmarkRoundRow.benchmark_id == header.benchmark_id,
            *(
                [StoredBenchmarkRoundRow.group_id == group_id]
                if group_id is not None
                else []
            ),
        )
        .order_by(*page_order)
        .limit(limit)
        .offset(offset)
        .correlate(totals)
        .lateral("stored_rounds_page")
    )
    header_row = (
        await session.execute(
            sa.select(
                totals.c.unattributed_failures,
                totals.c.total,
                totals.c.ranked_ids,
                sa.func.jsonb_agg(
                    aggregate_order_by(
                        page.c.payload,
                        page.c.complete.desc(),
                        page.c.score.desc(),
                        page.c.completed_at.desc(),
                        page.c.group_id,
                        page.c.config_digest,
                        page.c.round_number,
                    ),
                    type_=JSONB,
                )
                .filter(page.c.payload.is_not(None))
                .label("payloads"),
            )
            .select_from(totals)
            .outerjoin(page, sa.true())
            .group_by(
                totals.c.unattributed_failures,
                totals.c.total,
                totals.c.ranked_ids,
            )
        )
    ).one_or_none()
    if header_row is None:
        return None
    if limit is None and not isinstance(header_row.unattributed_failures, list):
        return None
    ranked = set(header_row.ranked_ids or [])
    try:
        rows = [
            CustomBenchmarkRoundRead.model_validate(item)
            for item in (header_row.payloads or [])
        ]
        parsed = [
            CustomBenchmarkUnattributedFailuresRead.model_validate(raw)
            for raw in header_row.unattributed_failures
        ]
    except ValidationError:
        return None
    if limit is None and len(rows) != header_row.total:
        return None
    shown = {row.group_id for row in rows}
    failures = [
        item
        for item in parsed
        if group_id in (None, item.group_id)
        and (item.group_id in shown or (offset == 0 and item.group_id not in ranked))
    ]
    updating, stale = await _stored_rounds_flags(session, header, principal, group_id)
    return CustomBenchmarkRounds(
        rows, int(header_row.total or 0), failures, updating, stale
    )


def _comparison_covers(
    group: LeaderboardComparisonGroup, run_id: UUID, run_task_ids: Iterable[UUID]
) -> bool:
    """Whether this saved comparison's definition covers one run.
    A task filter with no run list covers a run only when its tasks overlap."""
    # Review finding (rule 6, apply `_exclusion` to a listed run and match families)
    # does not hold: a listed run stays membership, the rule already on main. The task
    # check applies only when no runs are named, and it uses the member task ids both
    # sides store. Family and version scoring stays in the comparison scorer.
    if group.legacy:
        return True
    runs = group.run_group_ids
    if runs is not None:
        return run_id in runs
    if group.task_ids:
        return bool(set(run_task_ids) & set(group.task_ids))
    return True


async def _stored_flag_scope(
    session: AsyncSession,
    header: HeldRounds,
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
    visible = await session.scalar(
        sa.select(RunGroup.group_id).where(
            *visible_benchmark_runs(
                header.benchmark_id, principal, benchmark=benchmark
            ),
            RunGroup.group_id == group_id,
        )
    )
    if visible is None:
        return [], []
    slot_query = (
        sa.select(RunGroupTask.task_id)
        .join(RunGroup, RunGroup.group_id == RunGroupTask.group_id)
        .where(
            *visible_benchmark_runs(
                header.benchmark_id, principal, benchmark=benchmark
            ),
            RunGroup.group_id == group_id,
        )
    )
    if is_live_public(benchmark):
        slot_query = slot_query.join(Task, Task.task_id == RunGroupTask.task_id).where(
            public_task()
        )
    tasks = list(await session.scalars(slot_query))
    if is_live_public(benchmark) and header.page_trial_ids:
        scope = private_group_scope(header.benchmark_id, benchmark.owner_id, principal)
        for ungraded in (False, True):
            scoped = _scoped_stored_trials(
                scope,
                Trial.task_id,
                scope.round_pool.label("round_pool"),
                ungraded=ungraded,
                candidate_ids=header.page_trial_ids,
            ).subquery()
            tasks.extend(
                await session.scalars(
                    sa.select(scoped.c.task_id)
                    .where(scoped.c.round_pool == str(group_id))
                    .distinct()
                )
            )
        tasks = _sorted_ids(tasks)
    covering = [
        group.group_id
        for group in saved_groups(await benchmark_owner(benchmark).definitions(session))
        if _comparison_covers(group, group_id, tasks)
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


def _missing_trial(
    viewer: QueryViewer | None, filtered: bool, ungraded: bool, bounded: bool
) -> sa.Select[Any]:
    """Whether the bound benchmark counts a settled trial the held ids lack, among the
    candidates when *bounded*; no *viewer* is the published scope, graded or not."""
    # Private slots have one version rank per ordinal. Existence needs no ranking.
    # `private_group_scope` adds to this builder only an owner id it never reads, and
    # a kept statement has none to give.
    scope = _group_round_scope(sa.bindparam("benchmark_id", type_=sa.Uuid), viewer)
    eligible = _scoped_stored_trials(
        scope,
        Trial.trial_id,
        scope.round_pool.label("round_pool"),
        ungraded=None if viewer is None else ungraded,
        candidate_ids=bound_ids("candidate_ids") if bounded else None,
    ).subquery()
    settled = ~_unsettled(
        RunGroupAttemptSlot.group_id == sa.cast(eligible.c.round_pool, sa.Uuid),
        paused=False,
    ).exists()
    filters = [eligible.c.trial_id != sa.all_(bound_ids("held_ids")), settled]
    if filtered:
        filters.append(
            eligible.c.round_pool == sa.bindparam("round_pool", type_=sa.Text)
        )
    return sa.select(sa.literal(True)).select_from(eligible).where(*filters).limit(1)


async def _finished_trial_missing(
    session: AsyncSession,
    header: HeldRounds,
    principal: Principal,
    group_id: UUID | None,
    *,
    repeatable: bool,
) -> bool:
    """Whether this read covers a finished eligible trial the stored page lacks."""
    benchmark = await session.get(CustomBenchmark, header.benchmark_id)
    if benchmark is None:
        return False
    held_ids = tuple(header.page_trial_ids)
    candidates = await rounds_candidates(
        session,
        benchmark,
        header.generation,
        held_ids,
        principal,
        group_id,
        repeatable=repeatable,
    )
    if candidates == []:
        return False
    # list_benchmark_rounds loads the benchmark inside the GET's repeatable snapshot.
    shared = repeatable and candidates is not None and is_live_public(benchmark)
    viewer = None
    values: dict[str, Any] = {
        "benchmark_id": header.benchmark_id,
        "held_ids": list(held_ids),
    }
    if not shared:
        viewer, bindings = bind_viewer(principal)
        values.update(bindings)
    if candidates is not None:
        values["candidate_ids"] = candidates
    if group_id is not None:
        values["round_pool"] = str(group_id)
    # Each fallback query defines scoped_trials, so run them separately.
    for ungraded in (False,) if shared else (False, True):
        check = viewer_statement(
            _missing_trial,
            viewer,
            group_id is not None,
            ungraded,
            candidates is not None,
        )
        if await session.scalar(check, values):
            return True
    return False


async def stored_rounds_behind(
    session: AsyncSession, benchmark_id: UUID, owner: Principal
) -> bool:
    """Whether the stored rounds page lacks a finished eligible trial its owner reads;
    a benchmark with no stored page reads live and lacks none."""
    # Review (pre-push, a header cached earlier in the session) does not hold: the
    # identity map keeps objects weakly and nothing on this path holds a header, so
    # each call reads the row (the stored-rounds pause test reads one first).
    header = await session.get(StoredBenchmarkRounds, benchmark_id)
    return header is not None and await _finished_trial_missing(
        session, HeldRounds.capture(header), owner, None, repeatable=False
    )


async def _stored_rounds_flags(
    session: AsyncSession,
    header: HeldRounds,
    principal: Principal,
    group_id: UUID | None,
) -> tuple[bool, bool]:
    """Queued task, a passed board's mark, or a finished eligible trial this read
    covers that the stored page lacks; stale stays a failed projection."""
    task_ids, board_ids = await _stored_flag_scope(session, header, principal, group_id)
    updating, stale = await scores_state(session, task_ids)
    if board_ids:
        updating = updating or bool(await marks_of(session, board_ids))
    if not updating and await _finished_trial_missing(
        session, header, principal, group_id, repeatable=True
    ):
        updating = True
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
    session: AsyncSession,
    scope: RoundScope,
    eligible: sa.CTE,
    *,
    for_store: bool = False,
) -> tuple[
    dict[tuple[str, str], int],
    dict[tuple[str, str], int],
    dict[UUID, int],
    list[UUID],
]:
    """Per (group, digest): graded and errored trials; per group: unattributed errors.
    When `for_store` is set, also aggregates the ungraded trial ids from that read."""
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
    ungraded_ids: list[UUID] = []
    columns: list[Any] = [
        failed.c.round_pool,
        failed.c.config_digest,
        sa.func.count(),
    ]
    if for_store:
        columns.append(
            sa.cast(sa.func.array_agg(failed.c.trial_id), ARRAY(sa.Uuid)).label(
                "trial_ids"
            )
        )
    result = await session.execute(
        sa.select(*columns).group_by(failed.c.round_pool, failed.c.config_digest)
    )
    for row in result.all():
        pool, digest, count = row[0], row[1], row[2]
        if for_store:
            ungraded_ids.extend(
                item if isinstance(item, UUID) else UUID(str(item))
                for item in (row[3] or ())
            )
        if digest is None:
            unattributed[UUID(pool)] = int(count)
        else:
            errors[(pool, digest)] = int(count)
    return graded, errors, unattributed, ungraded_ids
