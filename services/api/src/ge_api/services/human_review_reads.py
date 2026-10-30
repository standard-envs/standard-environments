"""Authorized review projections, documents, history and exports."""

from __future__ import annotations

import asyncio
import json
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
    _matches_display_policy,
    _samples,
    _samples_allowed,
    _settled,
    _unavailable_count,
    renderer_policy_version,
)
from ge_core.ports.identity import Principal
from ge_core.ports.storage import ObjectStorage


async def read_human_review(
    session: AsyncSession,
    principal: Principal,
    group_id: UUID,
    task_id: UUID,
    *,
    collection_id: UUID | None = None,
) -> HumanReviewRead:
    """Read only the caller's personal presentation and reveal state."""
    group, writable = await _authorize(session, principal, group_id, task_id, lock=True)
    collection = await _collection(
        session, group_id, task_id, collection_id=collection_id
    )
    if collection_id is not None and collection is None:
        raise HumanReviewNotFound("no human review collection")
    previously_revealed = await session.scalar(
        sa.select(
            sa.exists().where(
                HumanReviewCollection.group_id == group_id,
                HumanReviewCollection.task_id == task_id,
                HumanReviewCollection.collection_id
                == HumanReviewPresentation.collection_id,
                HumanReviewPresentation.reviewer_id == principal.user_id,
                HumanReviewPresentation.revealed_at.is_not(None),
                HumanReviewCollection.renderer_policy_version
                != renderer_policy_version(),
            )
        )
    )
    if collection is None:
        task, rows, _, _ = await _inventory(session, group, task_id)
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
            renderer_policy_version=renderer_policy_version(),
            previously_revealed=bool(previously_revealed),
        )
    samples = await _samples(session, collection.collection_id)
    await _samples_allowed(session, principal, samples, lock=True)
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
        renderer_policy_version=collection.renderer_policy_version,
        is_current_policy=collection.renderer_policy_version
        == renderer_policy_version(),
        previously_revealed=bool(previously_revealed),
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


def _identity(sample: HumanReviewSample) -> dict[str, Any]:
    """Project captured execution identity only after the first persisted outcome."""
    return dict(
        trial_id=str(sample.trial_id),
        job_id=str(sample.job_id),
        slot_id=str(sample.slot_id),
        attempt_number=sample.attempt_number,
        configuration=sample.configuration,
        configuration_digest=sample.configuration_digest,
        evidence=sample.evidence,
    )


async def _prepared_payload(
    storage: ObjectStorage, sample: HumanReviewSample
) -> dict[str, Any]:
    """Read and verify the complete immutable CAS object outside authorization locks."""

    def read() -> bytes:
        """Let the storage reader verify its exact size and digest at EOF."""
        with storage.open_reader(
            sample.prepared_digest, expected_size=sample.prepared_size
        ) as reader:
            return reader.read()

    try:
        return json.loads(await asyncio.to_thread(read))
    except FileNotFoundError as exc:
        raise HumanReviewNotFound("prepared review evidence is unavailable") from exc


async def read_human_review_document(
    session: AsyncSession,
    principal: Principal,
    group_id: UUID,
    task_id: UUID,
    candidate_id: UUID,
    document: str,
    storage: ObjectStorage,
) -> dict[str, Any]:
    """Serve sandbox srcdoc through an opaque authenticated JSON handle."""
    if document not in {"original", "revised", "redline", "evidence"}:
        raise HumanReviewNotFound("no review document")
    await _authorize(session, principal, group_id, task_id)
    record = (
        await session.execute(
            sa.select(HumanReviewSample, HumanReviewCollection)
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
    sample, collection = record if record is not None else (None, None)
    if sample is None:
        raise HumanReviewNotFound("no review document")
    assert collection is not None
    samples = await _samples(session, collection.collection_id)
    await _samples_allowed(session, principal, samples)
    if collection.renderer_policy_version != renderer_policy_version():
        raise HumanReviewConflict(
            "this saved display uses an older renderer policy; open the current review"
        )
    payload = await _prepared_payload(storage, sample)
    if not _matches_display_policy(
        payload.get("policy_version"), payload.get("scrub_version")
    ):
        raise HumanReviewConflict(
            "cached display policy is obsolete; prepare the current review"
        )
    await _authorize(session, principal, group_id, task_id, lock=True)
    await _samples_allowed(session, principal, samples, lock=True)
    if document == "evidence":
        presentation = await session.scalar(
            sa.select(HumanReviewPresentation).where(
                HumanReviewPresentation.collection_id == collection.collection_id,
                HumanReviewPresentation.reviewer_id == principal.user_id,
            )
        )
        if presentation is None or presentation.revealed_at is None:
            raise HumanReviewConflict("record a decision before revealing explanations")
        return {key: payload[key] for key in ("changes", "provenance", "completion")}
    return {"srcdoc": payload["documents"][document]}


async def export_human_review(
    session: AsyncSession,
    principal: Principal,
    group_id: UUID,
    task_id: UUID,
    *,
    collection_id: UUID | None = None,
) -> dict[str, Any]:
    """Export exact categorical history and provenance only after identities reveal."""
    await _authorize(session, principal, group_id, task_id, lock=True)
    current = await read_human_review(
        session, principal, group_id, task_id, collection_id=collection_id
    )
    if not current.revealed:
        raise HumanReviewConflict("record a decision before revealing identities")
    collection = await _collection(
        session, group_id, task_id, collection_id=collection_id
    )
    assert collection is not None
    revisions = list(
        await session.scalars(
            sa.select(HumanReviewDecision)
            .where(HumanReviewDecision.presentation_id == current.presentation_id)
            .order_by(HumanReviewDecision.revision)
        )
    )
    from ge_api.services.machine_measure_roles import machine_measure_projection

    samples = await _samples(session, collection.collection_id)
    rewards = list(
        await session.scalars(
            sa.select(TrialReward).where(
                TrialReward.trial_id.in_([sample.trial_id for sample in samples])
            )
        )
    )
    role = collection.contract_snapshot["contract"]["machine_result_role"]
    machine_measures = []
    for sample in samples:
        dimensions: list[dict[str, Any]] = [
            dict(
                dimension=reward.dimension,
                value=reward.value,
                status=str(reward.status),
                kind=reward.kind,
            )
            for reward in rewards
            if reward.trial_id == sample.trial_id
        ]
        primary = next(
            (value for value in dimensions if value["dimension"] == "reward"), None
        )
        machine_measures.append(
            dict(
                trial_id=str(sample.trial_id),
                job_id=str(sample.job_id),
                dimensions=dimensions,
                projection=machine_measure_projection(
                    reward=primary["value"] if primary else None,
                    role=role,
                    status=primary["status"] if primary else "not_recorded",
                    context_origin="captured_group",
                ),
            )
        )
    return dict(
        version=1,
        reviewer_id=principal.user_id,
        collection_id=str(collection.collection_id),
        renderer_policy_version=collection.renderer_policy_version,
        display_policy={
            "renderer": samples[0].evidence.get("policy_version"),
            "scrub": samples[0].evidence.get("scrub_version"),
        },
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


async def read_human_review_history(
    session: AsyncSession,
    principal: Principal,
    group_id: UUID,
    task_id: UUID,
) -> dict[str, Any]:
    """List the caller's immutable display versions without serving obsolete HTML."""
    await _authorize(session, principal, group_id, task_id, lock=True)
    rows = (
        await session.execute(
            sa.select(HumanReviewCollection, HumanReviewPresentation)
            .join(
                HumanReviewPresentation,
                HumanReviewPresentation.collection_id
                == HumanReviewCollection.collection_id,
            )
            .where(
                HumanReviewCollection.group_id == group_id,
                HumanReviewCollection.task_id == task_id,
                HumanReviewPresentation.reviewer_id == principal.user_id,
            )
            .order_by(HumanReviewCollection.created_at.desc())
        )
    ).all()
    samples = list(
        await session.scalars(
            sa.select(HumanReviewSample).where(
                HumanReviewSample.collection_id.in_(
                    [collection.collection_id for collection, _ in rows]
                )
            )
        )
    )
    await _samples_allowed(session, principal, samples, lock=True)
    decisions = {
        (row.presentation_id, row.revision): row
        for row in await session.scalars(
            sa.select(HumanReviewDecision).where(
                HumanReviewDecision.presentation_id.in_(
                    [presentation.presentation_id for _, presentation in rows]
                )
            )
        )
    }
    return dict(
        group_id=str(group_id),
        task_id=str(task_id),
        previously_revealed=any(
            presentation.revealed_at is not None for _, presentation in rows
        ),
        presentations=[
            dict(
                collection_id=str(collection.collection_id),
                renderer_policy_version=collection.renderer_policy_version,
                is_current_policy=collection.renderer_policy_version
                == renderer_policy_version(),
                presentation_id=str(presentation.presentation_id),
                revision=presentation.revision,
                revealed=presentation.revealed_at is not None,
                created_at=presentation.created_at.isoformat(),
                decision=HumanReviewDecisionRead.model_validate(
                    decisions[presentation.presentation_id, presentation.revision]
                ).model_dump(mode="json")
                if presentation.revision
                else None,
            )
            for collection, presentation in rows
        ],
    )


async def read_group_human_reviews(
    session: AsyncSession,
    principal: Principal,
    group_id: UUID,
) -> dict[str, Any]:
    """Batch supported task readiness beneath the existing visible group identity."""
    group, writable = await _authorize(session, principal, group_id, None, lock=True)
    all_samples = list(
        await session.scalars(
            sa.select(HumanReviewSample)
            .join(
                HumanReviewCollection,
                HumanReviewCollection.collection_id == HumanReviewSample.collection_id,
            )
            .where(
                HumanReviewCollection.group_id == group_id,
                HumanReviewCollection.renderer_policy_version
                == renderer_policy_version(),
            )
        )
    )
    await _samples_allowed(session, principal, all_samples, lock=True)
    sample_counts = (
        sa.select(HumanReviewSample.collection_id, sa.func.count().label("count"))
        .group_by(HumanReviewSample.collection_id)
        .subquery()
    )
    rows = (
        await session.execute(
            sa.select(
                RunGroupTask,
                HumanReviewCollection,
                sample_counts.c.count,
                HumanReviewPresentation.revision,
            )
            .outerjoin(
                HumanReviewCollection,
                sa.and_(
                    HumanReviewCollection.group_id == RunGroupTask.group_id,
                    HumanReviewCollection.task_id == RunGroupTask.task_id,
                    HumanReviewCollection.renderer_policy_version
                    == renderer_policy_version(),
                ),
            )
            .outerjoin(
                sample_counts,
                sample_counts.c.collection_id == HumanReviewCollection.collection_id,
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
    return dict(
        group_id=str(group_id),
        can_review=writable,
        tasks=[
            dict(
                task_id=str(task.task_id),
                supported=task.review_snapshot is not None,
                state=collection.state
                if collection
                else "awaiting_preparation"
                if task.review_snapshot
                else "unsupported",
                intended_count=group.target_count,
                eligible_count=(count or 0)
                if collection and collection.state == "ready"
                else sum(item["state"] == "eligible" for item in collection.coverage)
                if collection
                else 0,
                unavailable_count=_unavailable_count(collection.coverage)
                if collection
                else 0,
                reviewed=bool(revision),
                coverage=_blind_coverage(collection.coverage) if collection else [],
            )
            for task, collection, count, revision in rows
        ],
    )
