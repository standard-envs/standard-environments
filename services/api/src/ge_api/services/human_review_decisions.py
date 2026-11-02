"""Private immutable presentations and append-only personal decisions."""

from __future__ import annotations

import secrets
from datetime import UTC, datetime
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables.human_reviews import (
    HumanReviewCandidate,
    HumanReviewCollection,
    HumanReviewDecision,
    HumanReviewPresentation,
)
from ge_api.human_review_schemas import (
    HumanReviewRead,
    HumanReviewSave,
)
from ge_api.services.human_review_access import (
    PRESENTATION_POLICY,
    HumanReviewConflict,
    _authorize,
    _collection,
    _digest,
    _label,
    _lock_scope,
    _rounds_in,
    _samples,
    _samples_allowed,
    _scope,
    _touch_review_events,
)
from ge_api.services.human_review_reads import read_human_review
from ge_core.ports.identity import Principal


async def open_human_review(
    session: AsyncSession,
    principal: Principal,
    group_id: UUID,
    task_id: UUID,
) -> HumanReviewRead:
    """Randomize once per reviewer and reuse that immutable opaque mapping forever."""
    group, _ = await _authorize(session, principal, group_id, task_id, write=True)
    scope = await _scope(session, group)
    # Opens from any group in the scope reuse the first mapping under this lock.
    await _lock_scope(session, scope, task_id)
    collection = await _collection(session, scope, task_id)
    if collection is None or collection.state != "ready":
        raise HumanReviewConflict("this comparison is still being prepared")
    samples = await _samples(session, collection.collection_id)
    await _samples_allowed(session, principal, samples)
    existing = await session.scalar(
        sa.select(HumanReviewPresentation).where(
            HumanReviewPresentation.collection_id == collection.collection_id,
            HumanReviewPresentation.reviewer_id == principal.user_id,
        )
    )
    if existing is None:
        presentation = HumanReviewPresentation(
            presentation_id=uuid4(),
            collection_id=collection.collection_id,
            reviewer_id=principal.user_id,
            policy_version=PRESENTATION_POLICY,
            revision=0,
        )
        session.add(presentation)
        await session.flush()
        secrets.SystemRandom().shuffle(samples)
        session.add_all(
            HumanReviewCandidate(
                candidate_id=uuid4(),
                presentation_id=presentation.presentation_id,
                collection_id=collection.collection_id,
                sample_id=sample.sample_id,
                ordinal=index,
                label=_label(index),
            )
            for index, sample in enumerate(samples)
        )
        await session.flush()
        await _touch_review_events(session, scope, task_id)
    return await read_human_review(session, principal, group_id, task_id)


async def save_human_review(
    session: AsyncSession,
    principal: Principal,
    group_id: UUID,
    task_id: UUID,
    body: HumanReviewSave,
) -> HumanReviewRead:
    """Append a revision atomically, rejecting stale edits and changed-body replays."""
    group, _ = await _authorize(session, principal, group_id, task_id, write=True)
    scope = await _scope(session, group)
    # A round committed mid-save would take the decision for an older round.
    await _lock_scope(session, scope, task_id)
    request_digest = _digest(body.model_dump(mode="json"))
    # A retry replays from the round it saved on, which a newer round may now follow.
    replay = (
        await session.execute(
            sa.select(
                HumanReviewDecision.request_digest,
                HumanReviewPresentation.collection_id,
            )
            .join(
                HumanReviewPresentation,
                HumanReviewPresentation.presentation_id
                == HumanReviewDecision.presentation_id,
            )
            .join(
                HumanReviewCollection,
                HumanReviewCollection.collection_id
                == HumanReviewPresentation.collection_id,
            )
            .where(
                HumanReviewDecision.presentation_id == body.presentation_id,
                HumanReviewDecision.idempotency_key == body.idempotency_key,
                HumanReviewPresentation.reviewer_id == principal.user_id,
                _rounds_in(scope),
                HumanReviewCollection.task_id == task_id,
            )
        )
    ).first()
    if replay is not None:
        if replay.request_digest != request_digest:
            raise HumanReviewConflict(
                "idempotency key was already used for a different decision"
            )
        return await read_human_review(
            session, principal, group_id, task_id, replay.collection_id
        )
    collection = await _collection(session, scope, task_id)
    if collection is None:
        raise HumanReviewConflict("no prepared comparison")
    await _samples_allowed(
        session, principal, await _samples(session, collection.collection_id)
    )
    presentation = await session.scalar(
        sa.select(HumanReviewPresentation)
        .where(
            HumanReviewPresentation.collection_id == collection.collection_id,
            HumanReviewPresentation.reviewer_id == principal.user_id,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if presentation is None:
        raise HumanReviewConflict("open your comparison before recording a decision")
    if body.presentation_id != presentation.presentation_id:
        raise HumanReviewConflict("display presentation changed; reload before saving")
    if presentation.revision != body.expected_revision:
        raise HumanReviewConflict("review revision changed; reload before saving")
    members = set(
        await session.scalars(
            sa.select(HumanReviewCandidate.candidate_id).where(
                HumanReviewCandidate.presentation_id == presentation.presentation_id
            )
        )
    )
    if not set(body.selected_candidate_ids) <= members:
        raise HumanReviewConflict("a selected candidate is outside this presentation")
    presentation.revision += 1
    presentation.revealed_at = presentation.revealed_at or datetime.now(UTC)
    session.add(
        HumanReviewDecision(
            presentation_id=presentation.presentation_id,
            revision=presentation.revision,
            outcome=body.outcome,
            selected_candidate_ids=body.selected_candidate_ids,
            notes=body.notes,
            idempotency_key=body.idempotency_key,
            request_digest=request_digest,
        )
    )
    await session.flush()
    await _touch_review_events(session, scope, task_id)
    return await read_human_review(session, principal, group_id, task_id)
