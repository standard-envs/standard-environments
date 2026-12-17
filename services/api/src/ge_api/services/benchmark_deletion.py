"""Deleting a custom benchmark with its runs: rounds of the owner run deletion, then
the benchmark itself once none of its runs is left."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    Analysis,
    AnalysisSource,
    CustomBenchmark,
    JobSubmission,
    LeaderboardTaskTotals,
    LeaderboardTotalsAudience,
    ReaderChangeDebt,
    RunGroup,
    RunGroupAttemptExecution,
    RunGroupJob,
    User,
)
from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare
from ge_api.db.tables.task_qa import TaskQaSession
from ge_api.services.board_keys import (
    drop_benchmark_board_keys,
    store_benchmark_board_keys,
)
from ge_api.services.custom_benchmarks import (
    PUBLISHED_LOCKED,
    CustomBenchmarkConflict,
    CustomBenchmarkNotFound,
    close_listing,
    publication_changed,
)
from ge_api.services.human_review_access import lock_benchmark_reviews
from ge_api.services.lock_order import lock_owners
from ge_api.services.owned_run_deletion import (
    TERMINAL_STATUSES,
    delete_owned_runs,
    freeze_deletable_runs,
    lock_job_identities,
    regrade_lineage,
)
from ge_api.services.run_groups import request_group_cancel
from ge_api.services.run_outputs import LiveRelayStore
from ge_api.services.run_purge import preview_job_ids
from ge_api.services.task_access import is_published
from ge_core.ports.identity import ADMIN_ROLES, Principal
from ge_core.task_qa import task_qa_workflow_id

#: An admin may delete someone else's private benchmark after this long idle (D1).
ABANDONED_AFTER = timedelta(days=30)


@dataclass(frozen=True, slots=True)
class BenchmarkDeletionPreview:
    """What one confirmation would delete, and what stays for a later round."""

    preview_token: str
    expires_at: datetime
    deletable: int
    later: int
    still_running: int
    held_back: int
    last_activity_at: datetime


@dataclass(frozen=True, slots=True)
class BenchmarkDeletionResult:
    """One round's outcome: the benchmark deleted, archived until its runs are gone,
    or kept because it stopped being deletable while its runs went."""

    deleted_job_ids: list[UUID]
    failed_job_ids: list[UUID]
    remaining: int
    outcome: Literal["deleted", "archived", "kept"]
    deleted_task_qa_workflow_ids: list[str] = field(default_factory=list)


def _group_ids(benchmark_id: UUID) -> sa.Select[tuple[UUID]]:
    """Every run group launched from this benchmark."""
    return sa.select(RunGroup.group_id).where(
        RunGroup.custom_benchmark_id == benchmark_id
    )


def _job_ids(benchmark_id: UUID) -> sa.Select[tuple[UUID]]:
    """Every job of the benchmark's groups, retries included, and every regrade of
    one of them, however deep the regrade chain runs."""
    groups = _group_ids(benchmark_id)
    launched = sa.union(
        sa.select(RunGroupJob.job_id).where(RunGroupJob.group_id.in_(groups)),
        sa.select(RunGroupAttemptExecution.job_id).where(
            RunGroupAttemptExecution.group_id.in_(groups)
        ),
    ).subquery()
    return regrade_lineage(sa.select(launched.c.job_id))


async def last_activity(session: AsyncSession, benchmark: CustomBenchmark) -> datetime:
    """The later of the benchmark's last edit and its newest run group (D1)."""
    newest = await session.scalar(
        sa.select(sa.func.max(RunGroup.created_at)).where(
            RunGroup.custom_benchmark_id == benchmark.benchmark_id
        )
    )
    return max(benchmark.updated_at, newest) if newest else benchmark.updated_at


def can_delete(
    principal: Principal, benchmark: CustomBenchmark, idle_since: datetime
) -> bool:
    """D1 and D8: the owner deletes a private benchmark, an admin one idle 30 days;
    a public benchmark only an admin deletes."""
    if is_published(benchmark):
        return principal.is_admin
    if benchmark.owner_id == principal.user_id:
        return True
    return principal.is_admin and datetime.now(UTC) - idle_since > ABANDONED_AFTER


async def _deletable(
    session: AsyncSession,
    principal: Principal,
    benchmark_id: UUID,
    *,
    for_no_key_update: bool = False,
    lock: bool = True,
) -> tuple[CustomBenchmark, datetime]:
    """The locked, freshly read benchmark and its last activity, or not found for
    anyone D1/D8 refuses; with *lock* false, only that refusal, locking nothing."""
    query = (
        sa.select(CustomBenchmark)
        .where(CustomBenchmark.benchmark_id == benchmark_id)
        .execution_options(populate_existing=True)
    )
    if lock:
        query = query.with_for_update(key_share=for_no_key_update)
    benchmark = await session.scalar(query)
    if benchmark is None:
        raise CustomBenchmarkNotFound(f"no custom benchmark {benchmark_id}")
    idle_since = await last_activity(session, benchmark)
    if not can_delete(principal, benchmark, idle_since):
        if is_published(benchmark) and benchmark.owner_id == principal.user_id:
            raise CustomBenchmarkConflict(PUBLISHED_LOCKED)
        raise CustomBenchmarkNotFound(f"no custom benchmark {benchmark_id}")
    if lock:
        await _refuse_pinned_skills(session, benchmark_id)
        await _refuse_pinned_reports(session, benchmark_id)
    return benchmark, idle_since


async def _refuse_pinned_reports(session: AsyncSession, benchmark_id: UUID) -> None:
    """Lock cascade sources before checking references that must survive deletion."""
    await session.execute(
        sa.select(RunGroup.group_id)
        .where(RunGroup.custom_benchmark_id == benchmark_id)
        .order_by(RunGroup.group_id)
        .with_for_update()
    )
    sources = sa.select(Analysis.analysis_id).where(
        Analysis.group_id.in_(_group_ids(benchmark_id))
    )
    await session.execute(sources.order_by(Analysis.analysis_id).with_for_update())
    comparisons = await session.scalar(
        sa.select(sa.func.count())
        .select_from(Analysis)
        .where(
            sa.or_(
                Analysis.baseline_analysis_id.in_(sources),
                Analysis.analysis_id.in_(
                    sa.select(AnalysisSource.analysis_id).where(
                        AnalysisSource.source_analysis_id.in_(sources)
                    )
                ),
            )
        )
    )
    followups = await session.scalar(
        sa.select(sa.func.count())
        .select_from(Analysis)
        .where(
            Analysis.previous_analysis_id.in_(sources),
            Analysis.analysis_id.not_in(sources),
        )
    )
    if comparisons:
        raise CustomBenchmarkConflict(
            f"saved analysis comparisons ({comparisons}) prevent benchmark deletion"
        )
    if followups:
        raise CustomBenchmarkConflict(
            f"saved analysis follow-ups ({followups}) prevent benchmark deletion"
        )
    if await session.scalar(sa.select(sa.exists(sources))):
        raise CustomBenchmarkConflict(
            "saved analyses prevent benchmark deletion; delete them first"
        )


async def _open_jobs(session: AsyncSession, benchmark_id: UUID) -> list[JobSubmission]:
    """The benchmark's jobs whose files have not been deleted yet."""
    return list(
        await session.scalars(
            sa.select(JobSubmission).where(
                JobSubmission.job_id.in_(_job_ids(benchmark_id)),
                JobSubmission.purged_at.is_(None),
            )
        )
    )


async def _submitters(session: AsyncSession, benchmark: CustomBenchmark) -> set[str]:
    """The owner and the launchers with Edit (an admin or an Edit grant); a Community
    reader's runs, like anyone else's, are held back, never deleted."""
    edit_grant = sa.exists().where(
        CustomBenchmarkShare.benchmark_id == benchmark.benchmark_id,
        CustomBenchmarkShare.user_id == RunGroup.submitted_by,
        CustomBenchmarkShare.can_edit.is_(True),
    )
    launchers = await session.scalars(
        sa.select(RunGroup.submitted_by)
        .join(User, User.user_id == RunGroup.submitted_by)
        .where(
            RunGroup.custom_benchmark_id == benchmark.benchmark_id,
            sa.or_(User.role.in_(ADMIN_ROLES), edit_grant),
        )
        .distinct()
    )
    return {benchmark.owner_id, *launchers}


async def preview_benchmark_deletion(
    session: AsyncSession, principal: Principal, benchmark_id: UUID
) -> BenchmarkDeletionPreview:
    """Counts what one confirmation deletes, freezing up to 200 deletable runs."""
    benchmark, idle_since = await _deletable(session, principal, benchmark_id)
    jobs = await _open_jobs(session, benchmark_id)
    finished = [job.job_id for job in jobs if job.status in TERMINAL_STATUSES]
    token, expires_at, frozen, eligible = await freeze_deletable_runs(
        session,
        benchmark.owner_id,
        finished,
        submitters=await _submitters(session, benchmark),
    )
    await session.commit()
    return BenchmarkDeletionPreview(
        preview_token=token,
        expires_at=expires_at,
        deletable=len(frozen),
        later=eligible - len(frozen),
        still_running=len(jobs) - len(finished),
        held_back=len(finished) - eligible,
        last_activity_at=idle_since,
    )


def _drop_totals(benchmark_id: UUID) -> sa.Delete:
    """The delete of a benchmark's leaderboard totals."""
    return sa.delete(LeaderboardTaskTotals).where(
        LeaderboardTaskTotals.owner_kind == "benchmark",
        LeaderboardTaskTotals.owner_id == benchmark_id,
    )


def _drop_audiences(benchmark_id: UUID) -> sa.Delete:
    """The delete of its audience rows, after the totals delete, whose trigger writes
    the owner's generation row this removes (STA-878b)."""
    return sa.delete(LeaderboardTotalsAudience).where(
        LeaderboardTotalsAudience.benchmark_id == benchmark_id
    )


def _drop_debts(benchmark_id: UUID) -> sa.Delete:
    """The delete of its readers' routed debt; a change this deletion commits is routed
    after it and cleared by the readers' step, which builds nothing (STA-878c)."""
    return sa.delete(ReaderChangeDebt).where(
        ReaderChangeDebt.benchmark_id == benchmark_id
    )


async def delete_benchmark(
    session: AsyncSession,
    principal: Principal,
    benchmark_id: UUID,
    preview_token: str,
    *,
    live_relay_store: LiveRelayStore,
    data_root: Path,
) -> BenchmarkDeletionResult:
    """Deletes the previewed runs, cancels the benchmark's groups, then deletes the
    benchmark when no run is left; otherwise it is archived for later (D3, D4)."""
    # The preview's task identities lock before the benchmark row, as a push takes
    # them before the benchmarks it moves; the consume below stays the token's check.
    previewer = await session.scalar(
        sa.select(CustomBenchmark.owner_id).where(
            CustomBenchmark.benchmark_id == benchmark_id
        )
    )
    # Review (headless Sonnet, this PR) invalid: locking before `_deletable`'s check
    # needs a token scoped to this benchmark's owner, which only that owner or an admin
    # previewing for them can hold; any other caller's token matches no row here.
    held = None
    if previewer is not None:
        held = await lock_job_identities(
            session, await preview_job_ids(session, preview_token, owner_id=previewer)
        )
    # D1/D8 first, unlocked, so a refused caller takes no review key; the key is held
    # until admission commits the start, so a review writer commits first (STA-900).
    await _deletable(session, principal, benchmark_id, lock=False)
    await lock_benchmark_reviews(session, benchmark_id)
    benchmark, _ = await _deletable(
        session, principal, benchmark_id, for_no_key_update=True
    )
    from ge_api.services.canonical_task_counts import lock_benchmark_writes

    # Its trigger rewrites the members' keys, so member rows lock first (`lock_order`).
    await lock_benchmark_writes(session, benchmark_id)
    owner_id = benchmark.owner_id
    submitters = await _submitters(session, benchmark)
    own_runs = set(await session.scalars(_job_ids(benchmark_id)))
    benchmark.deletion_started_at = benchmark.deletion_started_at or datetime.now(UTC)
    # A benchmark being deleted serves no stored board: the keys go with this commit.
    await drop_benchmark_board_keys(session, benchmark_id)
    if is_published(benchmark):
        from ge_api.services.campaigns import end_benchmark_campaigns

        await end_benchmark_campaigns(session, benchmark_id)
        await publication_changed(session)
    await close_listing(session, benchmark_id)
    # Keep the row lock until validated purge admission commits this durable fence.
    # Interrupted or partial purges retain it; retrying deletion completes recovery.
    outcome = await delete_owned_runs(
        session,
        owner_id,
        preview_token,
        live_relay_store=live_relay_store,
        data_root=data_root,
        requested_by=principal.user_id,
        submitters=submitters,
        # Review (PR 886) raised an empty token from another benchmark: it freezes no
        # runs, so it can only confirm a benchmark the caller may delete and that has
        # no runs left, which that benchmark's own preview would freeze empty too.
        within_job_ids=own_runs,
        # A trial landing after the lock above refuses there, not under the row lock.
        held_identities=held,
    )
    # A key write that read the rule before the start committed may land after the
    # drop, so the rule is asked again; committed before the benchmark's row is locked.
    await store_benchmark_board_keys(session, benchmark_id)
    await session.commit()
    deleted = [UUID(str(job_id)) for job_id in outcome["deleted_job_ids"]]
    failed = [UUID(str(job_id)) for job_id in outcome["failed_job_ids"]]
    # Re-locked and re-read: the runs went over many commits, so the benchmark may
    # have gone public or seen new activity since the check above.
    try:
        # Admission's commit released the review key: taken again after the unlocked
        # check and before the row, as at the start (STA-900).
        await _deletable(session, principal, benchmark_id, lock=False)
        await lock_benchmark_reviews(session, benchmark_id)
        benchmark, _ = await _deletable(session, principal, benchmark_id)
    except (CustomBenchmarkNotFound, CustomBenchmarkConflict):
        await session.rollback()
        remaining = len(await _open_jobs(session, benchmark_id))
        # A row another confirm deleted meanwhile is gone, not kept.
        gone = await session.get(CustomBenchmark, benchmark_id) is None
        return BenchmarkDeletionResult(
            deleted, failed, remaining, "deleted" if gone else "kept"
        )
    groups = list(
        await session.scalars(
            sa.select(RunGroup)
            .where(RunGroup.custom_benchmark_id == benchmark_id)
            .order_by(RunGroup.group_id)
            .with_for_update()
        )
    )
    # This commit's archive or delete rewrites the members' keys too; run groups lock
    # first, as `lock_versions` takes them before member rows.
    await lock_benchmark_writes(session, benchmark_id)
    for group in groups:
        await request_group_cancel(session, group)
    from ge_api.services.canonical_task_counts import queue_benchmark_families

    await queue_benchmark_families(session, benchmark_id)
    remaining = len(await _open_jobs(session, benchmark_id))
    deleted_task_qa_workflow_ids: list[str] = []
    if remaining:
        benchmark.archived_at = benchmark.archived_at or datetime.now(UTC)
    else:
        # Removed and read in one statement, so a dispatcher pass skips these rows.
        # Review finding shown invalid for creation: a new chat's foreign key waits on
        # the benchmark's `FOR UPDATE` above and fails once this commits.
        sessions = await session.execute(
            sa.delete(TaskQaSession)
            .where(TaskQaSession.benchmark_id == benchmark_id)
            .returning(
                TaskQaSession.session_id,
                TaskQaSession.generation,
                TaskQaSession.status,
            )
        )
        deleted_task_qa_workflow_ids = [
            task_qa_workflow_id(session_id, generation)
            for session_id, generation, status in sessions
            if status in ("starting", "running") and generation > 0
        ]
        await session.execute(
            sa.delete(RunGroup).where(RunGroup.custom_benchmark_id == benchmark_id)
        )
        # An owner may be a benchmark or a dataset, so totals keep no foreign key.
        await session.execute(_drop_totals(benchmark_id))
        await session.execute(_drop_audiences(benchmark_id))
        await session.execute(_drop_debts(benchmark_id))
        await session.delete(benchmark)
    await session.commit()
    if not remaining:
        # A drain holding the owner lock may have written totals this delete missed;
        # past its lock they show, and a later drain's insert finds no run groups.
        await lock_owners(session, [benchmark_id])
        await session.execute(_drop_totals(benchmark_id))
        await session.execute(_drop_audiences(benchmark_id))
        await session.execute(_drop_debts(benchmark_id))
        await session.commit()
    return BenchmarkDeletionResult(
        deleted,
        failed,
        remaining,
        "archived" if remaining else "deleted",
        deleted_task_qa_workflow_ids,
    )


async def _refuse_pinned_skills(session: AsyncSession, benchmark_id: UUID) -> None:
    """Active skill revisions and their rollback predecessors must survive deletion."""
    from ge_api.db.tables.skill_refinements import SkillActivation, SkillRefinement
    from ge_api.db.tables.task_qa import TaskQaSession
    from ge_core.skill_refinement import activation_chain

    ids = set(
        map(
            str,
            await session.scalars(
                sa.select(SkillRefinement.refinement_id)
                .join(TaskQaSession)
                .where(TaskQaSession.benchmark_id == benchmark_id)
            ),
        )
    )
    if not ids:
        return
    pending = await session.scalar(
        sa.select(Analysis.analysis_id)
        .join(SkillRefinement, SkillRefinement.analysis_id == Analysis.analysis_id)
        .where(
            SkillRefinement.refinement_id.in_([UUID(value) for value in ids]),
            Analysis.status == "queued",
        )
        .limit(1)
    )
    if pending is not None:
        raise CustomBenchmarkConflict(
            "Cancel the running refinement or wait for it to finish "
            "before deleting its source benchmark"
        )
    for activation in await session.scalars(
        sa.select(SkillActivation).where(SkillActivation.refinement_id.is_not(None))
    ):
        referenced = set(
            activation_chain(str(activation.refinement_id), activation.history)
        )
        if ids & referenced:
            # Roll back is admin-only; the any-owner Settings reset was retired on
            # 2026-11-10 with no activation live (principal's call), so an owner who
            # loses the admin role keeps the pointer until the role is restored.
            raise CustomBenchmarkConflict(
                "Roll back the active skill in Task QA "
                "before deleting its source benchmark"
            )
