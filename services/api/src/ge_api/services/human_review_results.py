"""Saved review decisions, read back onto the trials and runs they judged."""

from __future__ import annotations

from collections.abc import Collection
from typing import Any, NamedTuple
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import RunGroupAttemptSlot, RunGroupTask
from ge_api.db.tables.human_reviews import (
    HumanReviewCandidate,
    HumanReviewCollection,
    HumanReviewDecision,
    HumanReviewPresentation,
    HumanReviewSample,
)
from ge_api.schemas import HumanPreferenceRead, TrialHumanReviewDecisionRead
from ge_api.services.run_group_membership import group_job_membership
from ge_core.human_review import MachineResultRole


class Launch(NamedTuple):
    """What a job's launch declared: its machine result's role, and whether people
    review its outputs (a task can opt out of review and keep the role)."""

    role: MachineResultRole
    reviewed: bool


async def machine_result_roles(
    session: AsyncSession, job_ids: Collection[UUID]
) -> dict[UUID, Launch]:
    """What each job's launch declared for its machine result and its review; a job no
    run group launched has no entry."""
    if not job_ids:
        return {}
    membership = group_job_membership(job_ids=list(job_ids))
    rows = await session.execute(
        sa.select(
            membership.c.job_id,
            RunGroupTask.machine_result_role,
            RunGroupTask.review_snapshot.is_not(None),
        ).join(
            RunGroupTask,
            sa.and_(
                RunGroupTask.group_id == membership.c.group_id,
                RunGroupTask.task_id == membership.c.task_id,
            ),
        )
    )
    return {job_id: Launch(role, reviewed) for job_id, role, reviewed in rows}


def _saved_decisions(key: Any, keys: Collection[UUID]) -> sa.Select[Any]:
    """Each reviewer's current decision on every round holding one of *keys*' outputs
    in a version the reviewer showed, with whether it chose that output."""
    chosen = HumanReviewCandidate.candidate_id == sa.any_(
        HumanReviewDecision.selected_candidate_ids
    )
    shown = HumanReviewDecision.shown_task_ids
    return (
        sa.select(
            key.label("key"),
            HumanReviewPresentation.presentation_id,
            HumanReviewDecision.outcome,
            chosen.label("chosen"),
        )
        .select_from(HumanReviewSample)
        # Review note (2026-11-02): no index leads with candidates.sample_id; production
        # plans this join from presentations by their key (1.4 ms for a 50-run page,
        # EXPLAIN ANALYZE 2026-11-02), so an index waits for a measured slow read.
        .join(
            HumanReviewCandidate,
            HumanReviewCandidate.sample_id == HumanReviewSample.sample_id,
        )
        .join(
            HumanReviewPresentation,
            HumanReviewPresentation.presentation_id
            == HumanReviewCandidate.presentation_id,
        )
        .join(
            HumanReviewDecision,
            sa.and_(
                HumanReviewDecision.presentation_id
                == HumanReviewPresentation.presentation_id,
                HumanReviewDecision.revision == HumanReviewPresentation.revision,
            ),
        )
        .join(
            RunGroupAttemptSlot,
            RunGroupAttemptSlot.slot_id == HumanReviewSample.slot_id,
        )
        .where(
            key.in_(list(keys)),
            # A decision saved before versions were recorded showed every version.
            sa.or_(
                sa.func.cardinality(shown) == 0,
                RunGroupAttemptSlot.task_id == sa.any_(shown),
            ),
        )
    )


async def _tallies(
    session: AsyncSession, key: Any, keys: Collection[UUID]
) -> dict[UUID, tuple[int, int]]:
    """`(preferred, decided)` per key, one per decision even when a run shows several
    outputs in it; a skip judges nothing, so it is in neither."""
    if not keys:
        return {}
    decisions = _saved_decisions(key, keys).subquery()
    presentation = decisions.c.presentation_id
    rows = await session.execute(
        sa.select(
            decisions.c.key,
            sa.func.count(sa.distinct(presentation)).filter(decisions.c.chosen),
            sa.func.count(sa.distinct(presentation)).filter(
                decisions.c.outcome != "skip"
            ),
        ).group_by(decisions.c.key)
    )
    return {row[0]: (row[1], row[2]) for row in rows}


def _preference(launch: Launch, counts: tuple[int, int]) -> HumanPreferenceRead:
    """The read a list row carries."""
    return HumanPreferenceRead(
        machine_result_role=launch.role,
        review_enabled=launch.reviewed,
        preferred_count=counts[0],
        decided_count=counts[1],
    )


async def run_preferences(
    session: AsyncSession, job_ids: Collection[UUID]
) -> dict[UUID, HumanPreferenceRead]:
    """One page of runs' declared role and saved preference counts, in two queries; a
    run no run group launched has no entry."""
    roles = await machine_result_roles(session, job_ids)
    counts = await _tallies(session, HumanReviewSample.job_id, roles)
    return {
        job_id: _preference(launch, counts.get(job_id, (0, 0)))
        for job_id, launch in roles.items()
    }


async def trial_preferences(
    session: AsyncSession, trials: Collection[tuple[UUID, UUID | None]]
) -> dict[UUID, HumanPreferenceRead]:
    """The same read for `(trial_id, job_id)` pairs, counted per trial."""
    roles = await machine_result_roles(
        session, {job_id for _, job_id in trials if job_id is not None}
    )
    launched = {
        trial_id: roles[job_id] for trial_id, job_id in trials if job_id in roles
    }
    counts = await _tallies(session, HumanReviewSample.trial_id, launched)
    return {
        trial_id: _preference(launch, counts.get(trial_id, (0, 0)))
        for trial_id, launch in launched.items()
    }


async def trial_preference(
    session: AsyncSession, trial_id: UUID, job_id: UUID | None
) -> HumanPreferenceRead | None:
    """One trial's read, for its detail and its decisions route."""
    return (await trial_preferences(session, [(trial_id, job_id)])).get(trial_id)


async def trial_decisions(
    session: AsyncSession, trial_id: UUID
) -> list[TrialHumanReviewDecisionRead]:
    """Every reviewer's current decision on each round that shows *trial_id*'s output,
    newest round first; the caller has already authorized the trial."""
    decisions = (
        _saved_decisions(HumanReviewSample.trial_id, [trial_id])
        .add_columns(
            HumanReviewPresentation.reviewer_id,
            HumanReviewCollection.round_number,
            HumanReviewCandidate.label,
            HumanReviewDecision.created_at,
        )
        .join(
            HumanReviewCollection,
            HumanReviewCollection.collection_id == HumanReviewSample.collection_id,
        )
    )
    rows = await session.execute(
        decisions.order_by(
            HumanReviewCollection.round_number.desc(),
            HumanReviewDecision.created_at.desc(),
        )
    )
    return [
        TrialHumanReviewDecisionRead(
            reviewer_id=row.reviewer_id,
            round_number=row.round_number,
            label=row.label,
            outcome=row.outcome,
            chosen=row.chosen,
            saved_at=row.created_at,
        )
        for row in rows
    ]
