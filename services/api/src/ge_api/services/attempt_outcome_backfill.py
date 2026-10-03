"""Recover legacy attempt classifications from stored results and retained evidence."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    Job,
    JobSubmission,
    Trial,
    TrialCriterionResult,
    TrialReward,
)
from ge_api.services.cli_evidence_policy import protected_projection
from ge_api.services.trial_artifacts import (
    Resolve,
    ResolvedTrialArtifacts,
    read_retained_reward_details,
    resolve_trial_artifacts,
)
from ge_core.harbor.attempt_outcome import (
    ATTEMPT_FAILURE_KEY,
    ATTEMPT_OUTCOME_KEY,
    NO_ANSWER,
    SCORE_REASON_KEY,
    classify_agent_phase,
    classify_score_reason,
)
from ge_core.harbor.batch_evidence import inspect_batch_runs
from ge_core.harbor.evidence import inspect_completed_runs
from ge_core.models.trial import RewardStatus
from ge_core.ports.identity import Principal, Role

#: The ingest authorities whose retained evidence a backfill may read.
ATTESTED_AUTHORITIES = frozenset({"host_attested", "batch_attested"})

GATEWAY_USAGE_KEY = "_ge_gateway_usage"


@dataclass(frozen=True, slots=True)
class AttemptOutcomeBackfillReport:
    """What one attempt-outcome backfill pass found and changed."""

    considered: int = 0
    reclassified: int = 0
    rewards_errored: int = 0
    score_reasons_backfilled: int = 0
    no_answer_trial_ids: list[UUID] = field(default_factory=list)
    reclassified_trial_ids: list[UUID] = field(default_factory=list)
    last_trial_id: UUID | None = None
    page_exhausted: bool = True


def _gateway_requests(payload: dict) -> int | None:
    """Requests a model answered; a refused request is not evidence of a call."""
    usage = payload.get(GATEWAY_USAGE_KEY)
    if not isinstance(usage, dict):
        return None
    requests = usage.get("requests")
    failed = usage.get("failed_requests", 0)
    if not isinstance(requests, int):
        return None
    return max(requests - (failed if isinstance(failed, int) else 0), 0)


async def backfill_attempt_outcomes(
    session: AsyncSession,
    *,
    limit: int | None = None,
    job_id: UUID | None = None,
    dry_run: bool = False,
    after: UUID | None = None,
    include_score_reasons: bool = False,
    resolve: Resolve | None = None,
) -> AttemptOutcomeBackfillReport:
    """Classify stored trials that predate the attempt outcome (review I11); *resolve*
    reads retained evidence, default this host's trees only."""
    if resolve is None:

        async def resolve(trial_id: UUID) -> ResolvedTrialArtifacts | None:
            """A trial's retained tree on this host; no object store is wired."""
            return await resolve_trial_artifacts(
                session,
                Principal(user_id="attempt-outcome-backfill", role=Role.ADMIN),
                trial_id,
            )

    query = (
        sa.select(Trial)
        .where(~Trial.harbor_payload.has_key(ATTEMPT_OUTCOME_KEY))
        .order_by(Trial.trial_id)
    )
    if job_id is not None:
        query = query.where(Trial.job_id == job_id)
    if after is not None:
        query = query.where(Trial.trial_id > after)
    if limit is not None:
        query = query.limit(limit)
    trials = list(await session.scalars(query))
    reclassified: list[UUID] = []
    rewards_errored = 0
    no_answers: list[UUID] = []
    for trial in trials:
        payload = dict(trial.harbor_payload or {})
        failure = classify_agent_phase(
            payload, gateway_requests=_gateway_requests(payload)
        )
        if failure is None:
            dimensions = (
                await _retained_no_answer(session, trial, resolve)
                if include_score_reasons
                else None
            )
            if dimensions is not None:
                reward_clause = _stored_no_answer_clause(trial.trial_id, dimensions)
                if dry_run:
                    if not await session.scalar(sa.select(reward_clause)):
                        continue
                else:
                    updated = await session.scalar(
                        sa.update(Trial)
                        .where(
                            Trial.trial_id == trial.trial_id,
                            Trial.harbor_payload == payload,
                            reward_clause,
                        )
                        .values(
                            harbor_payload=Trial.harbor_payload.op("||")(
                                {SCORE_REASON_KEY: NO_ANSWER}
                            )
                        )
                        .returning(Trial.trial_id)
                        .execution_options(synchronize_session=False)
                    )
                    if updated is None:
                        continue
                    await session.refresh(trial, ["harbor_payload"])
                no_answers.append(trial.trial_id)
            continue
        reclassified.append(trial.trial_id)
        if dry_run:
            continue
        payload[ATTEMPT_OUTCOME_KEY] = "failed"
        payload[ATTEMPT_FAILURE_KEY] = failure.projection()
        trial.harbor_payload = payload
        result = await session.execute(
            sa.update(TrialReward)
            .where(
                TrialReward.trial_id == trial.trial_id,
                TrialReward.status == RewardStatus.SCORED.value,
            )
            .values(
                value=None,
                status=RewardStatus.ERRORED.value,
                error=failure.code,
                kind="agent_failed",
            )
        )
        rewards_errored += int(getattr(result, "rowcount", 0) or 0)
        # A failed attempt has no scored criteria; clear stale rows so /trials
        # never renders pass/fail rows for it, matching the live ingest path.
        await session.execute(
            sa.delete(TrialCriterionResult).where(
                TrialCriterionResult.trial_id == trial.trial_id
            )
        )
    if not dry_run:
        await session.flush()
    return AttemptOutcomeBackfillReport(
        considered=len(trials),
        reclassified=len(reclassified),
        rewards_errored=rewards_errored,
        score_reasons_backfilled=len(no_answers),
        no_answer_trial_ids=no_answers,
        reclassified_trial_ids=reclassified,
        last_trial_id=trials[-1].trial_id if trials else None,
        page_exhausted=limit is None or len(trials) < limit,
    )


def _stored_no_answer_clause(
    trial_id: UUID, dimensions: set[str]
) -> sa.ColumnElement[bool]:
    """Require matching zeros; the root reward may aggregate named details."""
    rewards = sa.select(TrialReward.trial_id).where(TrialReward.trial_id == trial_id)
    valid = sa.and_(
        TrialReward.status == RewardStatus.SCORED.value,
        TrialReward.value == 0,
        TrialReward.dimension.in_(sorted(dimensions | {"reward"})),
    )
    criteria = sa.select(TrialCriterionResult.trial_id).where(
        TrialCriterionResult.trial_id == trial_id
    )
    return sa.and_(
        sa.exists(rewards),
        ~sa.exists(rewards.where(valid.is_not(True))),
        ~sa.exists(criteria),
    )


def retained_evidence_validator(
    trial: Trial, job: Job, resolved: ResolvedTrialArtifacts
) -> Callable[[], bool]:
    """Re-attest a retained tree under its ingest authority (blocking): a stored tree
    rests on the digest ingest recorded, so a host or batch attestation holds there."""
    job_id, harbor_job_id, trial_id = trial.job_id, job.harbor_job_id, trial.trial_id
    authority = (trial.harbor_payload or {}).get("_ge_evidence_authority")
    if resolved.tree is not None:
        # Not bound to `Trial.artifacts_digest` (#654 review, declined): the principal's
        # rule is that a finished run with results is valid, attested or not, and
        # legacy rows carry no digest. The tree is read by the digest its row names,
        # and protected projections are excluded by the caller.
        stored_attests = authority in ATTESTED_AUTHORITIES
        return lambda: stored_attests

    def revalidate() -> bool:
        """Re-run the recorded authority's inspection on this host's tree."""
        output = Path(resolved.trial_dir.parent)
        if authority == "batch_attested":
            evidence = inspect_batch_runs(
                output, expected_platform_job_id=job_id, trial_ids=(trial_id,)
            )[trial_id]
        else:
            evidence = inspect_completed_runs(
                output,
                expected_platform_job_id=job_id,
                expected_harbor_job_id=harbor_job_id,
                trial_ids=(trial_id,),
            )[trial_id]
        return evidence.sidecars_allowed and evidence.authority == authority

    return revalidate


async def _retained_no_answer(
    session: AsyncSession, trial: Trial, resolve: Resolve
) -> set[str] | None:
    """Classify unlabelled legacy rows only from retained attested verifier
    evidence, read from this host's tree or the stored one its digest names."""
    payload = trial.harbor_payload or {}
    if (
        payload.get(SCORE_REASON_KEY) is not None
        or payload.get("_ge_evidence_authority") not in ATTESTED_AUTHORITIES
    ):
        return None
    submission = await session.get(JobSubmission, trial.job_id)
    if submission is not None and protected_projection(submission.harbor_job_config):
        return None  # its stored tree is the private original: no public score reason
    resolved = await resolve(trial.trial_id)
    if resolved is None:
        return None
    try:
        job = await session.get(Job, trial.job_id)
        if job is None:
            return None
        details = await asyncio.to_thread(
            read_retained_reward_details,
            resolved,
            validate=retained_evidence_validator(trial, job, resolved),
        )
    finally:
        await resolved.aclose()
    return (
        set(details)
        if details and classify_score_reason(details) == NO_ANSWER
        else None
    )
