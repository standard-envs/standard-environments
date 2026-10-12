"""Deleting a custom benchmark with its runs: rounds of the owner run deletion, then
the benchmark itself once none of its runs is left."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    CustomBenchmark,
    JobSubmission,
    RunGroup,
    RunGroupAttemptExecution,
    RunGroupJob,
)
from ge_api.services.custom_benchmarks import CustomBenchmarkNotFound
from ge_api.services.owned_run_deletion import (
    MAX_SELECTED_RUNS,
    _eligible,
    delete_owned_runs,
)
from ge_api.services.run_groups import cancel_run_group
from ge_api.services.run_outputs import LiveRelayStore
from ge_api.services.run_purge import RunPurgeFilterValues, _store_preview
from ge_core.ports.identity import Principal
from ge_core.ports.runner import RunStatus

#: An admin may delete someone else's private benchmark after this long idle (D1).
ABANDONED_AFTER = timedelta(days=30)
_TERMINAL = (RunStatus.SUCCEEDED, RunStatus.FAILED, RunStatus.CANCELLED)


@dataclass(frozen=True, slots=True)
class BenchmarkDeletionPreview:
    """What one confirmation would delete, and what stays for a later round."""

    preview_token: str
    expires_at: datetime
    deletable: int
    still_running: int
    held_back: int
    last_activity_at: datetime


@dataclass(frozen=True, slots=True)
class BenchmarkDeletionResult:
    """One round's outcome; `benchmark_deleted` once no run of it is left."""

    deleted_job_ids: list[UUID]
    failed_job_ids: list[UUID]
    remaining: int
    benchmark_deleted: bool


def _group_ids(benchmark_id: UUID) -> sa.Select[tuple[UUID]]:
    """Every run group launched from this benchmark."""
    return sa.select(RunGroup.group_id).where(
        RunGroup.custom_benchmark_id == benchmark_id
    )


def _job_ids(benchmark_id: UUID) -> sa.CompoundSelect:
    """Every job of the benchmark's groups, retries included."""
    groups = _group_ids(benchmark_id)
    return sa.union(
        sa.select(RunGroupJob.job_id).where(RunGroupJob.group_id.in_(groups)),
        sa.select(RunGroupAttemptExecution.job_id).where(
            RunGroupAttemptExecution.group_id.in_(groups)
        ),
    )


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
    if benchmark.visibility == "public":
        return principal.is_admin
    if benchmark.owner_id == principal.user_id:
        return True
    return principal.is_admin and datetime.now(UTC) - idle_since > ABANDONED_AFTER


async def _deletable(session: AsyncSession, principal: Principal, benchmark_id: UUID):
    """The benchmark and its last activity, or not found for anyone D1/D8 refuses."""
    benchmark = await session.get(CustomBenchmark, benchmark_id, with_for_update=True)
    if benchmark is None:
        raise CustomBenchmarkNotFound(f"no custom benchmark {benchmark_id}")
    idle_since = await last_activity(session, benchmark)
    if not can_delete(principal, benchmark, idle_since):
        raise CustomBenchmarkNotFound(f"no custom benchmark {benchmark_id}")
    return benchmark, idle_since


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


async def preview_benchmark_deletion(
    session: AsyncSession, principal: Principal, benchmark_id: UUID
) -> BenchmarkDeletionPreview:
    """Counts what one confirmation deletes, freezing up to 200 deletable runs."""
    benchmark, idle_since = await _deletable(session, principal, benchmark_id)
    jobs = await _open_jobs(session, benchmark_id)
    finished = [job.job_id for job in jobs if job.status in _TERMINAL]
    eligible = await _eligible(session, benchmark.owner_id, finished)
    chosen = [job.job_id for job in eligible][:MAX_SELECTED_RUNS]
    token, expires_at = await _store_preview(
        session,
        chosen,
        RunPurgeFilterValues(
            statuses=frozenset(job.status for job in eligible),
            lanes=tuple(sorted({job.environment for job in eligible})),
            older_than_days=0,
        ),
        owner_id=benchmark.owner_id,
    )
    await session.commit()
    return BenchmarkDeletionPreview(
        preview_token=token,
        expires_at=expires_at,
        deletable=len(eligible),
        still_running=len(jobs) - len(finished),
        held_back=len(finished) - len(eligible),
        last_activity_at=idle_since,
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
    """Cancels the benchmark's groups, deletes the previewed runs, then the benchmark
    when no run is left; otherwise it is archived for a later round (D3, D4)."""
    benchmark, _ = await _deletable(session, principal, benchmark_id)
    owner_id = benchmark.owner_id
    groups = list(await session.scalars(_group_ids(benchmark_id)))
    await session.commit()
    for group_id in groups:
        # `cancel_run_group` reads as its principal; the owner always may.
        await cancel_run_group(session, group_id, principal)
    outcome = await delete_owned_runs(
        session,
        owner_id,
        preview_token,
        live_relay_store=live_relay_store,
        data_root=data_root,
        requested_by=principal.user_id,
    )
    deleted = [UUID(str(job_id)) for job_id in outcome["deleted_job_ids"]]
    failed = [UUID(str(job_id)) for job_id in outcome["failed_job_ids"]]
    # Re-locked and re-checked: the runs went over many commits, so the benchmark
    # may have gone public or seen new activity since the check above.
    remaining = len(await _open_jobs(session, benchmark_id))
    try:
        benchmark, _ = await _deletable(session, principal, benchmark_id)
    except CustomBenchmarkNotFound:
        await session.rollback()
        return BenchmarkDeletionResult(deleted, failed, remaining, False)
    if remaining:
        benchmark.archived_at = benchmark.archived_at or datetime.now(UTC)
    else:
        await session.execute(
            sa.delete(RunGroup).where(RunGroup.custom_benchmark_id == benchmark_id)
        )
        await session.delete(benchmark)
    await session.commit()
    return BenchmarkDeletionResult(deleted, failed, remaining, remaining == 0)
