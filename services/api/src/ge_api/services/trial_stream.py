"""Resolve an authorized live-trial reference to worker-owned files."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import JobSubmission, Trial
from ge_core.live_trajectory import (
    LiveStreamMeta,
    make_stream_ref,
    parse_stream_ref,
    read_authoritative,
    read_meta,
    safe_trial_directory,
)
from ge_core.ports.identity import Principal


@dataclass(frozen=True, slots=True)
class ResolvedTrialStream:
    trial_dir: Path
    meta: LiveStreamMeta

    def authoritative_trajectory(self) -> dict[str, Any] | None:
        return read_authoritative(self.trial_dir, stream_ref=self.meta.stream_ref)


async def resolve_trial_stream(
    session: AsyncSession, principal: Principal, reference: str
) -> ResolvedTrialStream | None:
    """Resolve a live reference or ingested UUID without revealing ownership."""
    requested_trial_id: UUID | None = None
    try:
        job_id, trial_name = parse_stream_ref(reference)
    except ValueError:
        try:
            trial_id = UUID(reference)
        except ValueError:
            return None
        requested_trial_id = trial_id
        trial = await session.scalar(
            sa.select(Trial).where(
                Trial.trial_id == trial_id,
                sa.true()
                if principal.is_admin
                else Trial.submitted_by == principal.user_id,
            )
        )
        if trial is None or trial.job_id is None:
            return None
        job_id, trial_name = trial.job_id, trial.trial_name

    job = await session.get(JobSubmission, job_id)
    if job is None or job.output_dir is None:
        return None
    if not principal.is_admin and job.submitted_by != principal.user_id:
        return None

    try:
        trial_dir = safe_trial_directory(Path(job.output_dir), trial_name)
    except (OSError, ValueError):
        return None
    meta = read_meta(trial_dir)
    if (
        meta is None
        or meta.stream_ref != make_stream_ref(job_id, trial_name)
        or (requested_trial_id is not None and meta.trial_id != requested_trial_id)
    ):
        return None
    return ResolvedTrialStream(trial_dir=trial_dir, meta=meta)
