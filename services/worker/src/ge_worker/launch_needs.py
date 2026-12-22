"""Reads and writes the launch needs kept for run-group children: the sibling queries
behind a group's placement pick, and the writes made at ADMIT and at each launch."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import fields
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.batch_handle_sql import batch_phase_job_name
from ge_api.db.tables import (
    JobLaunchNeed,
    JobProviderPhase,
    JobSubmission,
    RunGroupAttemptCurrentExecution,
    RunGroupAttemptSlot,
    RunnerHandle,
)
from ge_core.config import RunnerEnvironment
from ge_core.gcp_batch.shape import LaunchNeed
from ge_core.harbor.lane_reservation import LANE_RESERVATION_KEY
from ge_core.ports.runner import JobSpec, RunStatus, TeamExecutionDescriptor


def launch_spec(
    job_id: UUID,
    row: JobSubmission,
    *,
    team_execution: TeamExecutionDescriptor | None = None,
    harbor_job_config: dict[str, Any] | None = None,
    environment_kwargs: dict[str, Any] | None = None,
    **launch_fields: Any,
) -> JobSpec:
    """Share public demand inputs between preflight and the materialized launch."""
    return JobSpec(
        job_id=job_id,
        environment=row.environment,
        harbor_job_config=(
            row.harbor_job_config if harbor_job_config is None else harbor_job_config
        ),
        environment_kwargs=(
            row.environment_kwargs if environment_kwargs is None else environment_kwargs
        ),
        team_execution=team_execution,
        **launch_fields,
    )


def siblings_needing_vms(group_id: UUID, *columns: Any) -> sa.Select[Any]:
    """*columns* over a group's current sibling jobs still needing a VM: pending, or
    running with no secured one (quota usage counts it), and not cancelled."""
    batch = RunnerHandle.provider == RunnerEnvironment.GCPBATCH.value
    batch_handle = sa.cast(sa.case((batch, RunnerHandle.handle)), JSONB)
    replaced = (
        sa.exists()
        .where(
            RunnerHandle.job_id == JobProviderPhase.job_id,
            batch,
            batch_phase_job_name(batch_handle, JobProviderPhase.phase).is_distinct_from(
                JobProviderPhase.external_job_name
            ),
        )
        .correlate(JobProviderPhase)
    )
    holds_vm = sa.exists().where(
        JobProviderPhase.job_id == JobSubmission.job_id,
        JobProviderPhase.capacity_acquired_at.is_not(None),
        JobProviderPhase.ended_at.is_(None),
        ~replaced,
    )
    return (
        sa.select(*columns)
        .select_from(RunGroupAttemptCurrentExecution)
        .join(
            RunGroupAttemptSlot,
            RunGroupAttemptSlot.slot_id == RunGroupAttemptCurrentExecution.slot_id,
        )
        .join(
            JobSubmission,
            JobSubmission.job_id == RunGroupAttemptCurrentExecution.job_id,
        )
        .where(
            RunGroupAttemptSlot.group_id == group_id,
            JobSubmission.status.in_([RunStatus.PENDING, RunStatus.RUNNING]),
            JobSubmission.cancel_requested_at.is_(None),
            sa.or_(JobSubmission.status == RunStatus.PENDING, ~holds_vm),
        )
    )


#: A need's kept fields: trials per VM are read from the job's row at each pick,
#: since a claim's lane reservation can still lower them after the need is kept.
KEPT_NEED_FIELDS = tuple(f.name for f in fields(LaunchNeed) if f.name != "at_once")


async def run_group_launch_needs(
    session: AsyncSession, group_id: UUID
) -> tuple[int, list[tuple[LaunchNeed, Any, int]]]:
    """How many siblings `run_group_vm_count` counts have no need kept yet, and the
    rest as one row per kept need and current lane stamp, with its sibling count."""
    kept = [getattr(JobLaunchNeed, name) for name in KEPT_NEED_FIELDS]
    # Unkept siblings group as one row, whatever their stamps; grouping by the label
    # keeps the stamp's bound key out of a second copy of the expression.
    stamp = sa.type_coerce(
        sa.case(
            (JobLaunchNeed.job_id.is_(None), sa.null()),
            else_=JobSubmission.harbor_job_config[LANE_RESERVATION_KEY],
        ),
        JSONB,
    ).label("lane_stamp")
    rows = await session.execute(
        siblings_needing_vms(
            group_id,
            *kept,
            stamp,
            sa.func.count(sa.distinct(RunGroupAttemptCurrentExecution.job_id)).label(
                "siblings"
            ),
        )
        .outerjoin(
            JobLaunchNeed,
            JobLaunchNeed.job_id == RunGroupAttemptCurrentExecution.job_id,
        )
        .group_by(*kept, sa.literal_column("lane_stamp"))
    )
    unkept, shapes = 0, []
    for row in rows:
        if row.boot_disk_gb is None:
            unkept += row.siblings
            continue
        need = LaunchNeed(**{name: getattr(row, name) for name in KEPT_NEED_FIELDS})
        shapes.append((need, row.lane_stamp, row.siblings))
    return unkept, shapes


async def run_group_unnoted_launches(
    session: AsyncSession, group_id: UUID
) -> list[tuple[UUID, LaunchNeed, Any]]:
    """Each counted sibling that launched, whose kept need names no floor and no type it
    launched on, with that need and its lane stamp; none once every launch is noted."""
    kept = [getattr(JobLaunchNeed, name) for name in KEPT_NEED_FIELDS]
    stamp = sa.type_coerce(JobSubmission.harbor_job_config[LANE_RESERVATION_KEY], JSONB)
    rows = await session.execute(
        siblings_needing_vms(
            group_id, JobLaunchNeed.job_id, *kept, stamp.label("lane_stamp")
        )
        .join(
            JobLaunchNeed,
            JobLaunchNeed.job_id == RunGroupAttemptCurrentExecution.job_id,
        )
        .where(
            JobLaunchNeed.submitted_on.is_(None),
            JobLaunchNeed.floor.is_(None),
            JobSubmission.external_ref.is_not(None),
        )
        # A child has a row per slot (one per target and sample). Every column is the
        # child's, so DISTINCT leaves one row per child.
        .distinct()
    )
    return [
        (
            row.job_id,
            LaunchNeed(**{name: getattr(row, name) for name in KEPT_NEED_FIELDS}),
            row.lane_stamp,
        )
        for row in rows
    ]


async def record_launch_needs(
    session: AsyncSession, needs: Mapping[UUID, LaunchNeed]
) -> None:
    """Store each job's derived need, keeping any already stored; rows are sorted by
    `job_id` so concurrent idempotent inserts cannot deadlock."""
    if not needs:
        return
    kept = [
        {
            "job_id": job,
            **{name: getattr(needs[job], name) for name in KEPT_NEED_FIELDS},
        }
        for job in sorted(needs)
    ]
    await session.execute(
        pg_insert(JobLaunchNeed)
        .values(kept)
        .on_conflict_do_nothing(index_elements=["job_id"])
    )


async def record_submitted_on(
    session: AsyncSession, job_id: UUID, machine_type: str
) -> None:
    """Note the group's type *job_id* launched on, in a conditional write that changes
    its kept need only when the type differs; a job with none kept changes nothing."""
    await session.execute(
        sa.update(JobLaunchNeed)
        .where(
            JobLaunchNeed.job_id == job_id,
            JobLaunchNeed.submitted_on.is_distinct_from(machine_type),
        )
        .values(submitted_on=machine_type)
    )
