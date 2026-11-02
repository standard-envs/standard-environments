"""Authorized review projections, document addresses and exports."""

from __future__ import annotations

from collections import Counter
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    RunGroupTask,
    Task,
    TrialReward,
)
from ge_api.db.tables.human_reviews import (
    HumanReviewCandidate,
    HumanReviewCollection,
    HumanReviewDecision,
    HumanReviewPresentation,
    HumanReviewSample,
)
from ge_api.db.tables.run_groups import RunGroupAttemptSlot
from ge_api.human_review_schemas import (
    HumanReviewCandidateRead,
    HumanReviewDecisionRead,
    HumanReviewRead,
)
from ge_api.services.human_review_access import (
    HumanReviewConflict,
    HumanReviewNotFound,
    TaskFamily,
    _authorize,
    _blind_coverage,
    _collection,
    _intended,
    _inventory,
    _inventory_rows,
    _InventoryRow,
    _rounds_in,
    _rounds_of,
    _samples,
    _samples_allowed,
    _scope,
    _task_family,
    _unavailable_count,
    _visible_trial_ids,
    _waiting_state,
)
from ge_core.ports.identity import Principal


async def read_human_review(
    session: AsyncSession,
    principal: Principal,
    group_id: UUID,
    task_id: UUID,
    collection_id: UUID | None = None,
) -> HumanReviewRead:
    """Read only the caller's personal presentation and reveal state, on the newest
    round or on *collection_id*, a round of the same scope and task."""
    group, writable = await _authorize(session, principal, group_id, task_id)
    collection = await _collection(
        session,
        await _scope(session, group),
        await _task_family(session, task_id),
        collection_id,
    )
    if collection is None:
        _, _, rows, _ = await _inventory(session, group, task_id)
        return HumanReviewRead(
            group_id=group_id,
            task_id=task_id,
            state=_waiting_state(rows),
            intended_count=_intended(rows),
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
        round_number=collection.round_number,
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
    versions = await _sample_versions(session, samples)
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
            task_id=versions[candidate.sample_id][0],
            version=versions[candidate.sample_id][1],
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


async def _sample_versions(
    session: AsyncSession, samples: list[HumanReviewSample]
) -> dict[UUID, tuple[UUID, int]]:
    """Read which task version each sample's slot ran, keyed by sample id."""
    rows = await session.execute(
        sa.select(RunGroupAttemptSlot.slot_id, Task.task_id, Task.version)
        .join(Task, Task.task_id == RunGroupAttemptSlot.task_id)
        .where(RunGroupAttemptSlot.slot_id.in_({sample.slot_id for sample in samples}))
    )
    by_slot = {slot_id: (task_id, version) for slot_id, task_id, version in rows}
    return {sample.sample_id: by_slot[sample.slot_id] for sample in samples}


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
    group, _ = await _authorize(session, principal, group_id, task_id)
    scope = await _scope(session, group)
    family = await _task_family(session, task_id)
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
                _rounds_in(scope),
                _rounds_of(family),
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
    collection_id: UUID | None = None,
) -> dict[str, Any]:
    """Project frozen identities, raw machine measures and every saved revision of the
    newest round, or of *collection_id*, the round a reader still holds."""
    from ge_api.services.runs import trial_reward_summaries

    current = await read_human_review(
        session, principal, group_id, task_id, collection_id
    )
    if not current.revealed:
        raise HumanReviewConflict("record a decision before revealing identities")
    # The round the reveal check read; a round committed since stays undisclosed.
    collection = await session.get(HumanReviewCollection, current.collection_id)
    assert collection is not None
    samples = await _samples(session, collection.collection_id)
    versions = await _sample_versions(session, samples)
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
                task_id=str(versions[sample.sample_id][0]),
                version=versions[sample.sample_id][1],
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
        task_org=collection.task_org,
        task_name=collection.task_name,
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
    """Batch each task's newest round across the group's scope, in one request."""
    group, writable = await _authorize(session, principal, group_id, None)
    scope = await _scope(session, group)
    group_tasks = list(
        await session.scalars(
            sa.select(RunGroupTask)
            .where(RunGroupTask.group_id == group_id)
            .order_by(RunGroupTask.ordinal)
        )
    )
    families: dict[UUID, TaskFamily] = {
        task_id: (org, name)
        for task_id, org, name in await session.execute(
            sa.select(Task.task_id, Task.org, Task.name).where(
                Task.task_id.in_([task.task_id for task in group_tasks])
            )
        )
    }
    declared = {families[task.task_id] for task in group_tasks if task.review_snapshot}
    newest = {
        (collection.task_org, collection.task_name): collection
        for collection in await session.scalars(
            sa.select(HumanReviewCollection)
            .where(
                _rounds_in(scope),
                sa.tuple_(
                    HumanReviewCollection.task_org, HumanReviewCollection.task_name
                ).in_(list(declared)),
            )
            .distinct(HumanReviewCollection.task_org, HumanReviewCollection.task_name)
            .order_by(
                HumanReviewCollection.task_org,
                HumanReviewCollection.task_name,
                HumanReviewCollection.round_number.desc(),
            )
        )
    }
    ids = [collection.collection_id for collection in newest.values()]
    samples = list(
        await session.scalars(
            sa.select(HumanReviewSample).where(HumanReviewSample.collection_id.in_(ids))
        )
    )
    visible = await _visible_trial_ids(
        session, principal, {sample.trial_id for sample in samples}
    )
    # A run another user purged closes only the comparisons that include it.
    closed = {
        sample.collection_id for sample in samples if sample.trial_id not in visible
    }
    sample_counts = Counter(sample.collection_id for sample in samples)
    reviewed = set(
        await session.scalars(
            sa.select(HumanReviewPresentation.collection_id).where(
                HumanReviewPresentation.collection_id.in_(ids),
                HumanReviewPresentation.reviewer_id == principal.user_id,
                HumanReviewPresentation.revision > 0,
            )
        )
    )
    unprepared = [family for family in declared if family not in newest]
    rows: dict[TaskFamily, list[_InventoryRow]] = {family: [] for family in unprepared}
    if unprepared:
        for row in await _inventory_rows(session, scope, unprepared):
            rows[row.family].append(row)
    tasks = []
    for task in group_tasks:
        collection = newest.get(families[task.task_id])
        if task.review_snapshot is None:
            state, intended, eligible_count = "unsupported", 0, 0
        elif collection is None:
            task_rows = rows[families[task.task_id]]
            state, intended, eligible_count = (
                _waiting_state(task_rows),
                _intended(task_rows),
                0,
            )
        else:
            # A closed round keeps its counts, runs a share hides included: counts carry
            # no run's output, identity or evidence, which is all the review contract
            # guards, and this reader's reads of the round itself refuse.
            state = (
                "unavailable"
                if collection.collection_id in closed
                else collection.state
            )
            intended = collection.intended_count
            eligible_count = (
                sample_counts[collection.collection_id]
                if collection.state == "ready"
                else sum(item["state"] == "eligible" for item in collection.coverage)
            )
        tasks.append(
            dict(
                task_id=str(task.task_id),
                supported=task.review_snapshot is not None,
                state=state,
                round_number=collection.round_number if collection else None,
                intended_count=intended,
                eligible_count=eligible_count,
                unavailable_count=_unavailable_count(collection.coverage)
                if collection
                else 0,
                reviewed=collection is not None
                and collection.collection_id in reviewed,
                coverage=_blind_coverage(collection.coverage) if collection else [],
            )
        )
    return dict(
        group_id=str(group_id),
        can_review=writable,
        tasks=tasks,
    )
