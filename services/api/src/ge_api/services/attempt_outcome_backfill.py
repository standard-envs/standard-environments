"""Recover legacy attempt classifications from stored results and retained evidence."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import Trial, TrialCriterionResult, TrialReward
from ge_api.services.trial_artifacts import read_artifact, resolve_trial_artifacts
from ge_core.harbor.attempt_outcome import (
    ATTEMPT_FAILURE_KEY,
    ATTEMPT_OUTCOME_KEY,
    NO_ANSWER,
    SCORE_REASON_KEY,
    classify_agent_phase,
    classify_score_reason,
)
from ge_core.models.trial import RewardStatus
from ge_core.ports.identity import Principal, Role

GATEWAY_USAGE_KEY = "_ge_gateway_usage"


@dataclass(frozen=True, slots=True)
class AttemptOutcomeBackfillReport:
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
) -> AttemptOutcomeBackfillReport:
    """Classify stored trials that predate the attempt outcome (review I11)."""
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
            if include_score_reasons and await _retained_no_answer(session, trial):
                no_answers.append(trial.trial_id)
                if not dry_run:
                    payload[SCORE_REASON_KEY] = NO_ANSWER
                    trial.harbor_payload = payload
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


async def _retained_no_answer(session: AsyncSession, trial: Trial) -> bool:
    """Classify unlabelled legacy rows only from retained attested verifier evidence."""
    payload = trial.harbor_payload or {}
    if payload.get(SCORE_REASON_KEY) is not None or payload.get(
        "_ge_evidence_authority"
    ) not in {"host_attested", "batch_attested"}:
        return False
    resolved = await resolve_trial_artifacts(
        session,
        Principal(user_id="attempt-outcome-backfill", role=Role.ADMIN),
        trial.trial_id,
    )
    if resolved is None:
        return False
    artifact = await asyncio.to_thread(
        read_artifact, resolved, "verifier/reward-details.json"
    )
    if artifact is None or artifact.truncated:
        return False
    try:
        details = json.loads(artifact.text)
    except (ValueError, RecursionError):
        return False
    return isinstance(details, dict) and classify_score_reason(details) == NO_ANSWER
