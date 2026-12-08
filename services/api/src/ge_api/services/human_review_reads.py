"""Authorized review projections, document addresses and exports."""

from __future__ import annotations

from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import Task, Trial, TrialReward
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
    _open_coverage,
    _open_rows,
    _rounds_in,
    _rounds_of,
    _samples,
    _samples_allowed,
    _scope,
    _task_family,
    _unavailable_count,
    _waiting_state,
    sample_versions,
)
from ge_api.services.human_review_results import graded_runs
from ge_api.services.run_group_membership import group_job_membership
from ge_api.services.visibility import visible_to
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
        try:
            _, _, rows, _ = await _inventory(session, group, task_id)
        except HumanReviewConflict:
            # The launch captured no review contract or ran repeat attempts: a read
            # says so, where preparing or opening one refuses.
            return HumanReviewRead(
                group_id=group_id,
                task_id=task_id,
                state="unsupported",
                intended_count=0,
                eligible_count=0,
                unavailable_count=0,
                can_review=writable,
            )
        rows = await _open_rows(session, principal, rows)
        return HumanReviewRead(
            group_id=group_id,
            task_id=task_id,
            state=_waiting_state(rows),
            intended_count=len(rows),
            eligible_count=0,
            unavailable_count=0,
            can_review=writable,
        )
    samples = await _samples(session, collection.collection_id)
    await _samples_allowed(session, principal, samples)
    coverage = await _open_coverage(session, principal, collection.coverage, samples)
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
        intended_count=collection.intended_count
        - (len(collection.coverage) - len(coverage)),
        eligible_count=len(samples)
        if collection.state == "ready"
        else sum(item["state"] == "eligible" for item in coverage),
        unavailable_count=_unavailable_count(coverage),
        coverage=_blind_coverage(coverage),
        can_review=writable,
    )
    if presentation is None:
        return result
    result.presentation_id = presentation.presentation_id
    result.revision = presentation.revision
    result.revealed = presentation.revealed_at is not None
    members = {sample.sample_id: sample for sample in samples}
    versions = await sample_versions(session, samples)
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


async def read_run_human_review(
    session: AsyncSession, principal: Principal, job_id: UUID
) -> HumanReviewRead:
    """Read the review of the task *job_id* ran, through the run group that launched it
    or a slot it replaced; any run of a task opens the same round, and a regrade opens
    its run's (the group still authorizes the reader)."""
    graded = await graded_runs(session, principal, Trial.job_id, [job_id])
    run_job = graded.get(job_id, (None, job_id))[1] or job_id
    membership = group_job_membership(job_ids=[run_job])
    entry = (
        await session.execute(sa.select(membership.c.group_id, membership.c.task_id))
    ).first()
    if entry is None:
        raise HumanReviewNotFound("this run belongs to no run group")
    # Review note (PR 1406): no check of this launch's own contract here. Rounds are per
    # task in a scope, so a run whose launch captured none still opens the scope's
    # round, as open and save do; `unsupported` is read only when the task has no round.
    return await read_human_review(session, principal, entry.group_id, entry.task_id)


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
    versions = await sample_versions(session, samples)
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
    # The contract is the newest launch's, whose version may be closed to this reader.
    contract_open = await session.scalar(
        sa.select(Task.task_id).where(
            Task.task_id == collection.task_id, visible_to(principal)
        )
    )
    return dict(
        version=1,
        reviewer_id=principal.user_id,
        collection_id=str(collection.collection_id),
        task_org=collection.task_org,
        task_name=collection.task_name,
        renderer_policy_version=collection.renderer_policy_version,
        task_digest=collection.task_digest if contract_open else None,
        contract_snapshot=collection.contract_snapshot if contract_open else None,
        contract_digest=collection.contract_digest if contract_open else None,
        membership_digest=collection.membership_digest,
        machine_measures=machine_measures,
        coverage=await _open_coverage(session, principal, collection.coverage, samples),
        presentation=current.model_dump(mode="json"),
        revisions=[
            HumanReviewDecisionRead.model_validate(row).model_dump(mode="json")
            for row in revisions
        ],
    )
