"""Authorized review projections, document addresses and exports."""

from __future__ import annotations

from collections import Counter
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    RunGroupTask,
    TrialReward,
)
from ge_api.db.tables.human_reviews import (
    HumanReviewCandidate,
    HumanReviewCollection,
    HumanReviewDecision,
    HumanReviewPresentation,
    HumanReviewSample,
)
from ge_api.human_review_schemas import (
    HumanReviewCandidateRead,
    HumanReviewDecisionRead,
    HumanReviewRead,
)
from ge_api.services.human_review_access import (
    HumanReviewConflict,
    HumanReviewNotFound,
    _authorize,
    _blind_coverage,
    _collection,
    _inventory,
    _inventory_rows,
    _InventoryRow,
    _samples,
    _samples_allowed,
    _settled,
    _unavailable_count,
)
from ge_core.ports.identity import Principal


async def read_human_review(
    session: AsyncSession,
    principal: Principal,
    group_id: UUID,
    task_id: UUID,
) -> HumanReviewRead:
    """Read only the caller's personal presentation and reveal state."""
    group, writable = await _authorize(session, principal, group_id, task_id)
    collection = await _collection(session, group_id, task_id)
    if collection is None:
        _, rows, _, _ = await _inventory(session, group, task_id)
        return HumanReviewRead(
            group_id=group_id,
            task_id=task_id,
            state="awaiting_preparation"
            if _settled(group, rows)
            else "collecting_runs",
            intended_count=group.target_count,
            eligible_count=0,
            unavailable_count=0,
            can_review=writable,
        )
    samples = await _samples(session, collection.collection_id)
    await _samples_allowed(session, principal, samples)
    presentation = await session.scalar(
        sa.select(HumanReviewPresentation).where(
            HumanReviewPresentation.collection_id == collection.collection_id,
            HumanReviewPresentation.reviewer_id == principal.user_id,
        )
    )
    result = HumanReviewRead(
        group_id=group_id,
        task_id=task_id,
        state=collection.state,
        collection_id=collection.collection_id,
        intended_count=collection.intended_count,
        eligible_count=len(samples)
        if collection.state == "ready"
        else sum(item["state"] == "eligible" for item in collection.coverage),
        unavailable_count=_unavailable_count(collection.coverage),
        coverage=_blind_coverage(collection.coverage),
        can_review=writable,
    )
    if presentation is None:
        return result
    result.presentation_id = presentation.presentation_id
    result.revision = presentation.revision
    result.revealed = presentation.revealed_at is not None
    members = {sample.sample_id: sample for sample in samples}
    candidates = list(
        await session.scalars(
            sa.select(HumanReviewCandidate)
            .where(HumanReviewCandidate.presentation_id == presentation.presentation_id)
            .order_by(HumanReviewCandidate.ordinal)
        )
    )
    result.candidates = [
        HumanReviewCandidateRead(
            candidate_id=candidate.candidate_id,
            label=candidate.label,
            notices=members[candidate.sample_id].evidence.get("notices", []),
            identity=_identity(members[candidate.sample_id])
            if result.revealed
            else None,
        )
        for candidate in candidates
    ]
    if presentation.revision:
        decision = await session.get(
            HumanReviewDecision, (presentation.presentation_id, presentation.revision)
        )
        result.decision = HumanReviewDecisionRead.model_validate(decision)
    return result


def _revealed_evidence(evidence: dict[str, Any]) -> dict[str, Any]:
    """Keep raw hashes server-side: one could confirm a guess at a scrubbed secret."""
    revealed = {key: evidence[key] for key in evidence if key != "boundary_evidence"}
    revealed["files"] = {
        name: {key: hashes[key] for key in ("scrubbed_sha256", "display_sha256")}
        for name, hashes in evidence["files"].items()
    }
    return revealed


def _identity(sample: HumanReviewSample) -> dict[str, Any]:
    """Project captured execution identity only after the first persisted outcome."""
    return dict(
        trial_id=str(sample.trial_id),
        job_id=str(sample.job_id),
        slot_id=str(sample.slot_id),
        attempt_number=sample.attempt_number,
        configuration=sample.configuration,
        configuration_digest=sample.configuration_digest,
        evidence=_revealed_evidence(sample.evidence),
    )


async def review_object(
    session: AsyncSession,
    principal: Principal,
    group_id: UUID,
    task_id: UUID,
    candidate_id: UUID,
    document: str,
) -> tuple[str, int]:
    """Authorize the caller's candidate and return its CAS digest and size."""
    await _authorize(session, principal, group_id, task_id)
    record = (
        await session.execute(
            sa.select(HumanReviewSample, HumanReviewCollection, HumanReviewPresentation)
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
                HumanReviewCollection,
                HumanReviewCollection.collection_id
                == HumanReviewPresentation.collection_id,
            )
            .where(
                HumanReviewCandidate.candidate_id == candidate_id,
                HumanReviewCollection.group_id == group_id,
                HumanReviewCollection.task_id == task_id,
                HumanReviewPresentation.reviewer_id == principal.user_id,
            )
        )
    ).first()
    if record is None:
        raise HumanReviewNotFound("no review document")
    sample, collection, presentation = record
    await _samples_allowed(
        session, principal, await _samples(session, collection.collection_id)
    )
    if document == "evidence":
        if presentation.revealed_at is None:
            raise HumanReviewConflict("record a decision before revealing explanations")
        return sample.prepared_digest, sample.prepared_size
    return getattr(sample, f"{document}_digest"), getattr(sample, f"{document}_size")


async def export_human_review(
    session: AsyncSession,
    principal: Principal,
    group_id: UUID,
    task_id: UUID,
) -> dict[str, Any]:
    """Project frozen identities, raw machine measures and every saved revision."""
    from ge_api.services.runs import trial_reward_summaries

    current = await read_human_review(session, principal, group_id, task_id)
    if not current.revealed:
        raise HumanReviewConflict("record a decision before revealing identities")
    collection = await _collection(session, group_id, task_id)
    assert collection is not None
    samples = await _samples(session, collection.collection_id)
    trial_ids = [sample.trial_id for sample in samples]
    summaries = await trial_reward_summaries(session, trial_ids)
    rewards = list(
        await session.scalars(
            sa.select(TrialReward).where(TrialReward.trial_id.in_(trial_ids))
        )
    )
    machine_measures = []
    for sample in samples:
        dimension, value = summaries.get(sample.trial_id, (None, None))
        machine_measures.append(
            dict(
                trial_id=str(sample.trial_id),
                job_id=str(sample.job_id),
                dimensions=[
                    dict(
                        dimension=reward.dimension,
                        value=reward.value,
                        status=str(reward.status),
                        error=reward.error,
                        attempts=reward.attempts,
                        kind=reward.kind,
                    )
                    for reward in rewards
                    if reward.trial_id == sample.trial_id
                ],
                selected_dimension=dimension,
                reward=value,
            )
        )
    revisions = await session.scalars(
        sa.select(HumanReviewDecision)
        .where(HumanReviewDecision.presentation_id == current.presentation_id)
        .order_by(HumanReviewDecision.revision)
    )
    return dict(
        version=1,
        reviewer_id=principal.user_id,
        collection_id=str(collection.collection_id),
        renderer_policy_version=collection.renderer_policy_version,
        task_digest=collection.task_digest,
        contract_snapshot=collection.contract_snapshot,
        contract_digest=collection.contract_digest,
        membership_digest=collection.membership_digest,
        machine_measures=machine_measures,
        coverage=collection.coverage,
        presentation=current.model_dump(mode="json"),
        revisions=[
            HumanReviewDecisionRead.model_validate(row).model_dump(mode="json")
            for row in revisions
        ],
    )


async def read_group_human_reviews(
    session: AsyncSession,
    principal: Principal,
    group_id: UUID,
) -> dict[str, Any]:
    """Batch supported task readiness beneath the existing visible group identity."""
    group, writable = await _authorize(session, principal, group_id, None)
    all_samples = list(
        await session.scalars(
            sa.select(HumanReviewSample)
            .join(
                HumanReviewCollection,
                HumanReviewCollection.collection_id == HumanReviewSample.collection_id,
            )
            .where(HumanReviewCollection.group_id == group_id)
        )
    )
    await _samples_allowed(session, principal, all_samples)
    sample_counts = Counter(sample.collection_id for sample in all_samples)
    rows = (
        await session.execute(
            sa.select(
                RunGroupTask,
                HumanReviewCollection,
                HumanReviewPresentation.revision,
            )
            .select_from(RunGroupTask)
            .outerjoin(
                HumanReviewCollection,
                sa.and_(
                    HumanReviewCollection.group_id == RunGroupTask.group_id,
                    HumanReviewCollection.task_id == RunGroupTask.task_id,
                ),
            )
            .outerjoin(
                HumanReviewPresentation,
                sa.and_(
                    HumanReviewPresentation.collection_id
                    == HumanReviewCollection.collection_id,
                    HumanReviewPresentation.reviewer_id == principal.user_id,
                ),
            )
            .where(RunGroupTask.group_id == group_id)
            .order_by(RunGroupTask.ordinal)
        )
    ).all()
    unprepared_rows: dict[UUID, list[_InventoryRow]] = {
        task.task_id: []
        for task, collection, _ in rows
        if collection is None and task.review_snapshot is not None
    }
    if unprepared_rows:
        for row in await _inventory_rows(session, group):
            if row.slot.task_id in unprepared_rows:
                unprepared_rows[row.slot.task_id].append(row)
    tasks = []
    for task, collection, revision in rows:
        eligible_count = 0
        if collection:
            state = collection.state
            if collection.state == "ready":
                eligible_count = sample_counts[collection.collection_id]
            else:
                eligible_count = sum(
                    item["state"] == "eligible" for item in collection.coverage
                )
        elif task.review_snapshot is not None:
            if _settled(group, unprepared_rows[task.task_id]):
                state = "awaiting_preparation"
            else:
                state = "collecting_runs"
        else:
            state = "unsupported"
        tasks.append(
            dict(
                task_id=str(task.task_id),
                supported=task.review_snapshot is not None,
                state=state,
                intended_count=group.target_count,
                eligible_count=eligible_count,
                unavailable_count=_unavailable_count(collection.coverage)
                if collection
                else 0,
                reviewed=bool(revision),
                coverage=_blind_coverage(collection.coverage) if collection else [],
            )
        )
    return dict(
        group_id=str(group_id),
        can_review=writable,
        tasks=tasks,
    )
