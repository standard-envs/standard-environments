"""451: store criteria for trials ingested before their grader's format was read."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import Job, Trial, TrialCriterionResult
from ge_api.services.attempt_outcome_backfill import retained_evidence_validator
from ge_api.services.results import (
    _collect_reward_details,
    _ingest_criterion_results,
)
from ge_api.services.trial_artifacts import ResolvedTrialArtifacts
from ge_core.harbor.attempt_outcome import ATTEMPT_OUTCOME_KEY
from ge_core.scrubber import scrub as shape_scrub

_ATTESTED = ("host_attested", "batch_attested")

Resolve = Callable[[UUID], Awaitable[ResolvedTrialArtifacts | None]]


@dataclass(frozen=True, slots=True)
class VerifierDetailsBackfillReport:
    considered: int = 0
    backfilled_trial_ids: list[UUID] = field(default_factory=list)
    #: No retained tree, no details file, or evidence that no longer attests.
    skipped_trial_ids: list[UUID] = field(default_factory=list)


def _attestation(
    trial: Trial, job: Job, resolved: ResolvedTrialArtifacts
) -> Callable[[], bool]:
    """A bucket slice is bound to the phase digest ingest recorded, and verified
    against it when materialised; only a worker-local tree is re-attested."""
    authority = (trial.harbor_payload or {}).get("_ge_evidence_authority")
    if authority == "batch_attested" and resolved.snapshot_digest is not None:
        return lambda: True
    return retained_evidence_validator(trial, job, resolved)


def _retained_details(
    resolved: ResolvedTrialArtifacts,
    task_bundle_root: Path | None,
    still_attested: Callable[[], bool],
) -> dict[str, object] | None:
    """Details read between two attestations of the same tree. Blocking."""
    with resolved.cache_lease():
        if not still_attested():
            return None
        details = _collect_reward_details(
            resolved.trial_dir, task_bundle_root=task_bundle_root
        )
        return details if details and still_attested() else None


async def backfill_verifier_details(
    session: AsyncSession,
    resolve: Resolve,
    *,
    task_bundle_root: Path | None,
    job_id: UUID | None = None,
    limit: int | None = None,
    dry_run: bool = False,
) -> VerifierDetailsBackfillReport:
    """Give attested, scored trials with no criterion rows the ones their files hold."""
    authority = Trial.harbor_payload["_ge_evidence_authority"].astext
    query = (
        sa.select(Trial)
        .where(
            authority.in_(_ATTESTED),
            sa.func.coalesce(Trial.harbor_payload[ATTEMPT_OUTCOME_KEY].astext, "")
            != "failed",
            ~sa.exists().where(TrialCriterionResult.trial_id == Trial.trial_id),
        )
        .order_by(Trial.trial_id)
    )
    if job_id is not None:
        query = query.where(Trial.job_id == job_id)
    if limit is not None:
        query = query.limit(limit)
    trials = list(await session.scalars(query))
    backfilled: list[UUID] = []
    skipped: list[UUID] = []
    for trial in trials:
        job = await session.get(Job, trial.job_id)
        resolved = await resolve(trial.trial_id) if job is not None else None
        if job is None or resolved is None:
            skipped.append(trial.trial_id)
            continue
        try:
            details = await asyncio.to_thread(
                _retained_details,
                resolved,
                task_bundle_root,
                _attestation(trial, job, resolved),
            )
        finally:
            resolved.close()
        if details is None:
            skipped.append(trial.trial_id)
            continue
        if not dry_run:
            await _ingest_criterion_results(
                session,
                trial.trial_id,
                dict(trial.harbor_payload or {}),
                reward_details=details,
                has_sidecar=True,
                exception_type=None,
                scrub=shape_scrub,
            )
            stored = await session.scalar(
                sa.select(sa.func.count()).where(
                    TrialCriterionResult.trial_id == trial.trial_id
                )
            )
            if not stored:
                skipped.append(trial.trial_id)
                continue
        backfilled.append(trial.trial_id)
    return VerifierDetailsBackfillReport(
        considered=len(trials),
        backfilled_trial_ids=backfilled,
        skipped_trial_ids=skipped,
    )
