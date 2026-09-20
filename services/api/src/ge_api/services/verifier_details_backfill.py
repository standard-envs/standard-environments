"""451: store criteria for trials ingested before their grader's format was read."""

from __future__ import annotations

import asyncio
import logging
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
    storable_criterion_rows,
)
from ge_api.services.trial_artifacts import ResolvedTrialArtifacts
from ge_core.harbor.attempt_outcome import ATTEMPT_OUTCOME_KEY
from ge_core.scrubber import scrub as shape_scrub

logger = logging.getLogger(__name__)

_ATTESTED = ("host_attested", "batch_attested")

Resolve = Callable[[UUID], Awaitable[ResolvedTrialArtifacts | None]]


@dataclass(frozen=True, slots=True)
class VerifierDetailsBackfillReport:
    considered: int = 0
    backfilled_trial_ids: list[UUID] = field(default_factory=list)
    #: No retained tree, no storable details, or evidence that no longer attests.
    skipped_trial_ids: list[UUID] = field(default_factory=list)
    #: Raised while being read or written; the run went on to the next trial.
    failed_trial_ids: list[UUID] = field(default_factory=list)
    last_trial_id: UUID | None = None
    page_exhausted: bool = True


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


async def _backfill_one(
    session: AsyncSession,
    resolve: Resolve,
    trial: Trial,
    *,
    task_bundle_root: Path | None,
    dry_run: bool,
) -> bool:
    """Store one trial's criteria; False when it holds nothing storable."""
    job = await session.get(Job, trial.job_id)
    resolved = await resolve(trial.trial_id) if job is not None else None
    if job is None or resolved is None:
        return False
    try:
        details = await asyncio.to_thread(
            _retained_details,
            resolved,
            task_bundle_root,
            _attestation(trial, job, resolved),
        )
    finally:
        resolved.close()
    # The same check the write applies, so a dry run counts what a run stores.
    if details is None or not await storable_criterion_rows(
        session, trial.trial_id, details, scrub=shape_scrub
    ):
        return False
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
    return True


async def backfill_verifier_details(
    session: AsyncSession,
    resolve: Resolve,
    *,
    task_bundle_root: Path | None,
    job_id: UUID | None = None,
    limit: int | None = None,
    after: UUID | None = None,
    dry_run: bool = False,
) -> VerifierDetailsBackfillReport:
    """Give attested, scored trials with no criterion rows the ones their files hold.

    Each trial commits on its own, and a trial that raises is recorded and passed over.
    """
    authority = Trial.harbor_payload["_ge_evidence_authority"].astext
    query = (
        sa.select(Trial.trial_id)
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
    if after is not None:
        query = query.where(Trial.trial_id > after)
    if limit is not None:
        query = query.limit(limit + 1)
    trial_ids = list(await session.scalars(query))
    exhausted = limit is None or len(trial_ids) <= limit
    trial_ids = trial_ids if limit is None else trial_ids[:limit]
    backfilled: list[UUID] = []
    skipped: list[UUID] = []
    failed: list[UUID] = []
    stopped_at: UUID | None = None
    for trial_id in trial_ids:
        try:
            # Loaded per trial: a commit or rollback expires what came before it.
            trial = await session.get(Trial, trial_id)
            stored = trial is not None and await _backfill_one(
                session,
                resolve,
                trial,
                task_bundle_root=task_bundle_root,
                dry_run=dry_run,
            )
            await session.commit()
        except Exception:
            logger.exception("verifier details backfill failed for trial %s", trial_id)
            failed.append(trial_id)
            try:
                await session.rollback()
            except Exception:
                # The session itself is gone: stop here and let `--after` resume.
                logger.exception("rollback failed; stopping after trial %s", trial_id)
                stopped_at = trial_id
                break
            continue
        (backfilled if stored else skipped).append(trial_id)
    return VerifierDetailsBackfillReport(
        considered=len(trial_ids),
        backfilled_trial_ids=backfilled,
        skipped_trial_ids=skipped,
        failed_trial_ids=failed,
        last_trial_id=stopped_at or (trial_ids[-1] if trial_ids else None),
        page_exhausted=exhausted and stopped_at is None,
    )
