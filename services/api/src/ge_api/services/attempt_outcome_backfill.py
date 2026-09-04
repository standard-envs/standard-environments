"""Backfill the 166 attempt classification onto trials ingested before it existed.

The stored trial document carries everything `classify_agent_phase` reads
(agent usage, execution window, the job's gateway usage projection); the
verifier phase needs stdout we did not retain, so only agent failures are
recovered here and the rest stay as ingested."""

from __future__ import annotations

from dataclasses import dataclass, field
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import Trial, TrialCriterionResult, TrialReward
from ge_core.harbor.attempt_outcome import (
    ATTEMPT_FAILURE_KEY,
    ATTEMPT_OUTCOME_KEY,
    classify_agent_phase,
)
from ge_core.models.trial import RewardStatus

GATEWAY_USAGE_KEY = "_ge_gateway_usage"


@dataclass(frozen=True, slots=True)
class AttemptOutcomeBackfillReport:
    considered: int = 0
    reclassified: int = 0
    rewards_errored: int = 0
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
    for trial in trials:
        payload = dict(trial.harbor_payload or {})
        failure = classify_agent_phase(
            payload, gateway_requests=_gateway_requests(payload)
        )
        if failure is None:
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
        reclassified_trial_ids=reclassified,
        last_trial_id=trials[-1].trial_id if trials else None,
        page_exhausted=limit is None or len(trials) < limit,
    )
