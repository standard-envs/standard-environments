"""Per-run-group concurrency admission (429): `RunGroup.max_concurrency` caps
concurrent trials for a subscription-routed run, in `studio_admission`'s shape."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Collection
from dataclasses import dataclass, field
from datetime import UTC, datetime
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import JobSubmission
from ge_api.db.tables.run_groups import RunGroup, RunGroupAttemptExecution
from ge_core.harbor.lane_reservation import LANE_RESERVATION_KEY
from ge_core.ports.runner import RunStatus
from ge_worker.store import claim_readiness_conditions, job_id_filter
from ge_worker.studio_admission import StudioTickAdmission, _trial_count

#: What one cap counts: a run group, or one person's run groups in a campaign.
type CapKey = UUID | tuple[UUID, str]

__all__ = [
    "RunGroupConcurrencyAdmission",
    "reserve_group_trials",
    "run_group_concurrency_for_tick",
]


@dataclass(frozen=True)
class RunGroupConcurrencyAdmission:
    """One tick's snapshot: PENDING jobs a group's `max_concurrency` blocks,
    and the `n_concurrent_trials` reservation for one that may claim."""

    blocked_job_ids: list[UUID] = field(default_factory=list)
    reservations: dict[UUID, int] = field(default_factory=dict)
    #: Blocked by RUNNING trials alone, whatever its siblings or Studio decide.
    cap_full_job_ids: list[UUID] = field(default_factory=list)


def _group_jobs() -> sa.Subquery:
    """One row per (job, group): each job carries one execution row per sample."""
    return (
        sa.select(RunGroupAttemptExecution.job_id, RunGroupAttemptExecution.group_id)
        .distinct()
        .subquery()
    )


def _cap_key(group_id: UUID, campaign_id: UUID | None, submitted_by: str) -> CapKey:
    """The running total a group's cap is checked against: a campaign range launches
    in pieces, so one person's capped groups in a campaign add up."""
    # Review finding shown invalid: joins with different caps need no reconciling. A
    # range's pieces carry one value, and a separate join checks the cap its person
    # chose for it against this total; an uncapped join stays out, as it asked to.
    return group_id if campaign_id is None else (campaign_id, submitted_by)


async def _running_trials_by_cap(session: AsyncSession) -> dict[CapKey, int]:
    """Trials charged against each cap right now; an unstamped row is charged its
    full count, and a quota-waiting row counts because it starts later."""
    group_jobs = _group_jobs()
    rows = (
        await session.execute(
            sa.select(
                JobSubmission.harbor_job_config,
                JobSubmission.terminal_status,
                JobSubmission.external_ref,
                group_jobs.c.group_id,
                RunGroup.campaign_id,
                RunGroup.submitted_by,
            )
            .select_from(JobSubmission)
            .join(group_jobs, group_jobs.c.job_id == JobSubmission.job_id)
            .join(RunGroup, RunGroup.group_id == group_jobs.c.group_id)
            .where(
                JobSubmission.status == RunStatus.RUNNING,
                RunGroup.max_concurrency.is_not(None),
            )
        )
    ).tuples()
    used: dict[CapKey, int] = defaultdict(int)
    for config, terminal_status, _ref, group_id, campaign_id, submitted_by in rows:
        if terminal_status is not None:
            continue  # ingestion retry: its trials already finished
        stamped = config.get(LANE_RESERVATION_KEY)
        trials = int(stamped) if stamped is not None else _trial_count(config)
        used[_cap_key(group_id, campaign_id, submitted_by)] += trials
    return dict(used)


async def run_group_concurrency_for_tick(
    session: AsyncSession,
    *,
    runner_cap: int | None = None,
    studio: StudioTickAdmission | None = None,
    deployment: str | None = None,
    candidate_job_ids: Collection[UUID] | None = None,
) -> RunGroupConcurrencyAdmission:
    """Oldest-first admission of one `deployment`'s rows, charged per cap; jobs
    `studio` blocks hold no group budget, and reservations respect `runner_cap`."""
    studio_blocked = set(studio.blocked_job_ids) if studio is not None else set()
    used = await _running_trials_by_cap(session)
    group_jobs = _group_jobs()
    candidate_rows = (
        await session.execute(
            sa.select(
                JobSubmission.job_id,
                JobSubmission.harbor_job_config,
                group_jobs.c.group_id,
                RunGroup.max_concurrency,
                RunGroup.campaign_id,
                RunGroup.submitted_by,
            )
            .select_from(JobSubmission)
            .join(group_jobs, group_jobs.c.job_id == JobSubmission.job_id)
            .join(RunGroup, RunGroup.group_id == group_jobs.c.group_id)
            .where(
                *claim_readiness_conditions(datetime.now(UTC), deployment),
                RunGroup.max_concurrency.is_not(None),
                *(
                    [job_id_filter(candidate_job_ids)]
                    if candidate_job_ids is not None
                    else []
                ),
            )
            .order_by(
                JobSubmission.available_at,
                JobSubmission.submitted_at,
                JobSubmission.job_id,
            )
        )
    ).tuples()

    result = RunGroupConcurrencyAdmission()
    reserved_this_call: dict[CapKey, int] = defaultdict(int)
    for job_id, config, group_id, cap, campaign_id, submitted_by in candidate_rows:
        cap_key = _cap_key(group_id, campaign_id, submitted_by)
        if cap - used.get(cap_key, 0) <= 0:
            result.cap_full_job_ids.append(job_id)
        if job_id in studio_blocked:
            continue
        free = cap - used.get(cap_key, 0) - reserved_this_call[cap_key]
        if free <= 0:
            result.blocked_job_ids.append(job_id)
            continue
        limits = [_trial_count(config), free]
        if runner_cap:
            limits.append(runner_cap)
        if studio is not None and job_id in studio.reservations:
            limits.append(studio.reservations[job_id])
        reservation = min(limits)
        result.reservations[job_id] = reservation
        reserved_this_call[cap_key] += reservation
    return result


def reserve_group_trials(job: JobSubmission, reservation: int) -> None:
    """Stamp the admitted trial count on Studio's `n_concurrent_trials` key;
    reassigning the dict lets JSONB change tracking see it."""
    job.harbor_job_config = {
        **job.harbor_job_config,
        LANE_RESERVATION_KEY: reservation,
    }
