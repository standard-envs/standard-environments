"""The trials a stored board covers that no report its reader may read has read yet;
okf/architectures/analyze-board.md, "New trials"."""

from __future__ import annotations

from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.analysis_targets import AnalysisStatus
from ge_api.db.base import uuid_array
from ge_api.db.tables import (
    Analysis,
    AnalysisAttempt,
    JobSubmission,
    Trial,
    TrialOutcome,
)
from ge_api.services.agent_receipts import held_by_a_round
from ge_api.services.analyses import analysis_facts
from ge_api.services.run_visibility import HARBOR_RUN_KIND
from ge_api.services.visibility import job_evidence_allowed
from ge_core.ports.identity import Principal


async def _read_by_reports(
    session: AsyncSession, principal: Principal, trials: list[UUID]
) -> set[UUID]:
    """The *trials* a ready report *principal* reads has read, whatever its target."""
    attempts = (
        await session.execute(
            sa.select(AnalysisAttempt.trial_id, AnalysisAttempt.analysis_id).where(
                AnalysisAttempt.trial_id == sa.any_(uuid_array(trials))
            )
        )
    ).all()
    if not attempts:
        return set()
    reports = await session.scalars(
        sa.select(Analysis).where(
            Analysis.analysis_id.in_({found for _, found in attempts}),
            Analysis.status == AnalysisStatus.READY,
        )
    )
    readable = (await analysis_facts(session, list(reports), principal)).readable
    return {trial for trial, found in attempts if found in readable and trial}


async def _launchable(
    session: AsyncSession, principal: Principal, trials: list[UUID]
) -> list[tuple[UUID, UUID]]:
    """The (trial, job) pairs of *trials* in runs a launch by *principal* may name:
    their own, or any an admin reads, as `resolve_target` allows."""
    owned = (
        job_evidence_allowed(principal)
        if principal.is_admin
        else JobSubmission.submitted_by == principal.user_id
    )
    rows = await session.execute(
        sa.select(Trial.trial_id, Trial.job_id)
        .join(JobSubmission, JobSubmission.job_id == Trial.job_id)
        .where(
            Trial.trial_id == sa.any_(uuid_array(trials)),
            JobSubmission.kind == HARBOR_RUN_KIND,
            owned,
        )
    )
    return [(trial, job) for trial, job in rows]


async def new_trials(
    session: AsyncSession, principal: Principal, covered: list[UUID]
) -> dict[str, list[UUID]]:
    """The *covered* trials no report *principal* reads has read, and the runs and
    trials of those a launch of theirs may name; an attempt a retry replaced is none."""
    held = await session.scalars(
        sa.select(TrialOutcome.trial_id).where(
            TrialOutcome.trial_id == sa.any_(uuid_array(covered)), held_by_a_round()
        )
    )
    read = await _read_by_reports(session, principal, covered)
    fresh = sorted(set(held) - read)
    launchable = await _launchable(session, principal, fresh) if fresh else []
    return {
        "trial_ids": fresh,
        "launch_job_ids": sorted({job for _, job in launchable}),
        "launch_trial_ids": sorted(trial for trial, _ in launchable),
    }
