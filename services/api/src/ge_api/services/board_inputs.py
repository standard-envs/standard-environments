"""The per-trial inputs the Analyze board reads that no registry metric carries: a
failed trial's agent failure, and a run's earlier attempts' spend, each a pure
function of rows the projector already holds, so a backfill and the projector
cannot disagree."""

from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping
from typing import Any, cast
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import Insert, insert
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ge_api.db.tables import JobSubmission, Trial, TrialMetricValue, TrialOutcome
from ge_api.services.agent_receipts import split_receipts
from ge_api.services.metric_registry import (
    AGENT_FAILURE,
    RETRIED_ATTEMPTS,
    RETRIED_PREFIX,
    USAGE_KEYS,
)
from ge_core.metering.payer import failure_class

logger = logging.getLogger(__name__)

#: Rows one backfill commit writes; the stored inputs are small, so a few hundred.
OUTCOMES_PER_COMMIT = 200
ROOTS_PER_COMMIT = 20


def class_of_failure(outcome_class: str, failure_reason: str | None) -> str | None:
    """A failed trial's class from its job's reason (no reason is the agent's); None
    for any other outcome, as the board classes failed trials only."""
    return failure_class(failure_reason) if outcome_class == "failed" else None


def agent_failure_value(outcome_class: str, failure_class_: str | None) -> float | None:
    """The agent-failure measure of one trial: 1 when it failed for the agent's reason,
    0 when scored, none for void, unscored and platform failures (counted nowhere)."""
    if outcome_class == "scored":
        return 0.0
    if outcome_class == "failed" and failure_class_ != "system":
        return 1.0
    return None


def retry_spend(
    receipts: Iterable[Mapping[str, Any]],
    root_trial_id: str,
    measured: Mapping[tuple[str, str], float],
) -> dict[str, float]:
    """What a run's earlier attempts spent: `retried:<usage key>` summed over each
    earlier receipt's trial once, and `retried_attempts` counting every earlier
    receipt, those that recorded no usage too, so their task still counts as retried.
    *measured* holds complete `(trial id, key)` values."""
    _, earlier = split_receipts(receipts, root_trial_id)
    if not earlier:
        return {}
    spend: dict[str, float] = {RETRIED_ATTEMPTS: float(len(earlier))}
    for key in USAGE_KEYS:
        values = [measured[(t, key)] for t in sorted(earlier) if (t, key) in measured]
        if values:
            spend[RETRIED_PREFIX + key] = sum(values)
    return spend


def input_rows(
    outcomes: Mapping[UUID, Mapping[str, Any]],
    measured: Mapping[tuple[UUID, str], Mapping[str, Any]],
) -> dict[tuple[UUID, str], dict[str, Any]]:
    """The `trial_metric_values` rows these outcomes add: each counted trial's
    `agent_failure`, and each root's retried spend."""
    complete = {
        (str(trial), key): row["value"]
        for (trial, key), row in measured.items()
        if row["complete"] and key in USAGE_KEYS
    }
    rows: dict[tuple[UUID, str], dict[str, Any]] = {}

    def add(trial: UUID, key: str, value: float) -> None:
        """Record one stored value."""
        rows[(trial, key)] = {
            "trial_id": trial,
            "metric_key": key,
            "value": value,
            "complete": True,
        }

    for trial, outcome in outcomes.items():
        value = agent_failure_value(outcome["outcome_class"], outcome["failure_class"])
        if value is not None:
            add(trial, AGENT_FAILURE, value)
        receipts = (outcome.get("usage") or {}).get("usage_receipts") or ()
        if outcome["root_trial_id"] == trial and receipts:
            for key, spent in retry_spend(receipts, str(trial), complete).items():
                add(trial, key, spent)
    return rows


async def backfill_stored_inputs(sessions: async_sessionmaker[AsyncSession]) -> int:
    """Store the failure class, agent-failure rows and retried spend that outcomes
    projected before they existed lack, from the rows already stored and the projector's
    own functions, a few hundred rows a commit, queueing nothing and marking no board;
    returns the rows written."""
    written = 0
    async with sessions() as session:
        reasons = (
            await session.execute(
                sa.select(sa.distinct(JobSubmission.failure_reason))
                .join(Trial, Trial.job_id == JobSubmission.job_id)
                .join(TrialOutcome, TrialOutcome.trial_id == Trial.trial_id)
                .where(
                    TrialOutcome.outcome_class == "failed",
                    TrialOutcome.failure_class.is_(None),
                )
            )
        ).scalars()
        classes: dict[str | None, str | None] = {
            r: class_of_failure("failed", r) for r in reasons
        }
    for reason, klass in classes.items():
        while True:
            async with sessions() as session:
                pending = sa.select(TrialOutcome.trial_id).where(
                    TrialOutcome.outcome_class == "failed",
                    TrialOutcome.failure_class.is_(None),
                    TrialOutcome.trial_id.in_(
                        sa.select(Trial.trial_id)
                        .join(JobSubmission, JobSubmission.job_id == Trial.job_id)
                        .where(
                            JobSubmission.failure_reason.is_(None)
                            if reason is None
                            else JobSubmission.failure_reason == reason
                        )
                    ),
                )
                ids = list(await session.scalars(pending.limit(OUTCOMES_PER_COMMIT)))
                if not ids:
                    break
                # Checked again: the live drain may have re-projected a row since the
                # select, and the class it wrote comes from the job's newer reason.
                updated = await session.execute(
                    sa.update(TrialOutcome)
                    .where(
                        TrialOutcome.trial_id.in_(ids),
                        TrialOutcome.outcome_class == "failed",
                        TrialOutcome.failure_class.is_(None),
                    )
                    .values(failure_class=klass)
                )
                written += cast(CursorResult[Any], updated).rowcount or 0
                await session.commit()
    written += await _backfill_failure_rows(sessions)
    written += await _backfill_retried(sessions)
    logger.info("backfilled stored board inputs rows=%d", written)
    return written


def _missing() -> Insert:
    """An insert of stored-input rows that keeps a row another writer stored after this
    pass read it missing (a second start-up pass, or the live drain)."""
    return insert(TrialMetricValue).on_conflict_do_nothing(
        index_elements=[TrialMetricValue.trial_id, TrialMetricValue.metric_key]
    )


async def _backfill_failure_rows(sessions: async_sessionmaker[AsyncSession]) -> int:
    """Insert the `agent_failure` row of each counted outcome lacking it."""
    written = 0
    while True:
        # Commits only what it wrote: a pass with nothing to store commits nothing.
        async with sessions() as session:
            has = sa.exists().where(
                TrialMetricValue.trial_id == TrialOutcome.trial_id,
                TrialMetricValue.metric_key == AGENT_FAILURE,
            )
            rows = (
                await session.execute(
                    sa.select(
                        TrialOutcome.trial_id,
                        TrialOutcome.outcome_class,
                        TrialOutcome.failure_class,
                    )
                    .where(
                        TrialOutcome.outcome_class.in_(("scored", "failed")),
                        ~has,
                        sa.or_(
                            TrialOutcome.outcome_class == "scored",
                            TrialOutcome.failure_class.is_distinct_from("system"),
                        ),
                    )
                    .order_by(TrialOutcome.trial_id)
                    .limit(OUTCOMES_PER_COMMIT)
                )
            ).all()
            if not rows:
                return written
            await session.execute(
                _missing(),
                [
                    {
                        "trial_id": trial,
                        "metric_key": AGENT_FAILURE,
                        "value": agent_failure_value(outcome, klass),
                        "complete": True,
                    }
                    for trial, outcome, klass in rows
                ],
            )
            await session.commit()
            written += len(rows)


async def _backfill_retried(sessions: async_sessionmaker[AsyncSession]) -> int:
    """Insert the retried-spend rows of each root with earlier receipts lacking them."""
    written = 0
    done: set[UUID] = set()
    while True:
        async with sessions() as session:
            has = sa.exists().where(
                TrialMetricValue.trial_id == TrialOutcome.trial_id,
                TrialMetricValue.metric_key == RETRIED_ATTEMPTS,
            )
            roots = (
                await session.execute(
                    sa.select(TrialOutcome.trial_id, TrialOutcome.usage)
                    .where(
                        TrialOutcome.trial_id == TrialOutcome.root_trial_id,
                        sa.text(
                            "EXISTS (SELECT 1 FROM jsonb_array_elements("
                            "COALESCE(trial_outcomes.usage->'usage_receipts', '[]')) e"
                            " WHERE e->>'receipt_trial_id' IS NOT NULL"
                            " AND e->>'receipt_trial_id'"
                            " <> trial_outcomes.trial_id::text)"
                        ),
                        ~has,
                        TrialOutcome.trial_id.not_in(done) if done else sa.true(),
                    )
                    .order_by(TrialOutcome.trial_id)
                    .limit(ROOTS_PER_COMMIT)
                )
            ).all()
            if not roots:
                return written
            receipts = {trial: usage["usage_receipts"] for trial, usage in roots}
            earlier = {
                UUID(t)
                for trial, listed in receipts.items()
                for t in split_receipts(listed, str(trial))[1]
            }
            measured = {
                (str(t), key): value
                for t, key, value in await session.execute(
                    sa.select(
                        TrialMetricValue.trial_id,
                        TrialMetricValue.metric_key,
                        TrialMetricValue.value,
                    ).where(
                        TrialMetricValue.trial_id.in_(earlier),
                        TrialMetricValue.metric_key.in_(USAGE_KEYS),
                        TrialMetricValue.complete,
                    )
                )
            }
            inserts = [
                {"trial_id": trial, "metric_key": key, "value": value, "complete": True}
                for trial, listed in receipts.items()
                for key, value in retry_spend(listed, str(trial), measured).items()
            ]
            done |= {trial for trial, _ in roots}
            if inserts:
                await session.execute(_missing(), inserts)
                await session.commit()
                written += len(inserts)
