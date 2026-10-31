"""Private immutable presentations and append-only personal decisions."""

from __future__ import annotations

import secrets
from datetime import UTC, datetime
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables.human_reviews import (
    HumanReviewCandidate,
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
    _check_scrub_revisions,
    _collection,
    _digest,
    _label,
    _require_current_collection,
    _sample_scrub_contexts,
    _samples,
    _samples_allowed,
)
from ge_api.services.human_review_reads import read_human_review
from ge_core.ports.identity import Principal
from ge_core.ports.secrets import SecretStore

MAX_PRESENTATION_REVISIONS = 128
REVISION_LIMIT_MESSAGE = (
    "This review has reached its revision limit. Your saved history remains available."
)


async def open_human_review(
    session: AsyncSession,
    principal: Principal,
    group_id: UUID,
    task_id: UUID,
    *,
    secret_store: SecretStore | None = None,
) -> HumanReviewRead:
    """Randomize once per reviewer and reuse that immutable opaque mapping forever."""
    await _authorize(session, principal, group_id, task_id, write=True)
    collection = await _collection(session, group_id, task_id)
    if collection is None or collection.state != "ready":
        raise HumanReviewConflict("prepare the complete comparison before opening it")
    samples = await _samples(session, collection.collection_id)
    await _samples_allowed(session, principal, samples)
    contexts = await _sample_scrub_contexts(
        session, secret_store, samples, principal=principal
    )
    await _authorize(session, principal, group_id, task_id, lock=True, write=True)
    await _require_current_collection(
        session, group_id, task_id, collection.collection_id
    )
    await _samples_allowed(session, principal, samples, lock=True)
    await _check_scrub_revisions(session, samples, contexts)
    # _authorize(lock=True) holds the exclusive RunGroup row lock for dataset and
    # custom groups, so competing opens reuse the first committed immutable mapping.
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
    return await read_human_review(
        session,
        principal,
        group_id,
        task_id,
        secrets=secret_store,
        _scrub_contexts=contexts,
    )


async def save_human_review(
    session: AsyncSession,
    principal: Principal,
    group_id: UUID,
    task_id: UUID,
    body: HumanReviewSave,
    *,
    secret_store: SecretStore | None = None,
) -> HumanReviewRead:
    """Append a revision atomically, rejecting stale edits and changed-body replays."""
    await _authorize(session, principal, group_id, task_id, write=True)
    collection = await _collection(session, group_id, task_id)
    if collection is None:
        raise HumanReviewConflict("no prepared comparison")
    samples = await _samples(session, collection.collection_id)
    await _samples_allowed(session, principal, samples)
    contexts = await _sample_scrub_contexts(
        session, secret_store, samples, principal=principal
    )
    await _authorize(session, principal, group_id, task_id, lock=True, write=True)
    await _require_current_collection(
        session, group_id, task_id, collection.collection_id
    )
    await _samples_allowed(session, principal, samples, lock=True)
    await _check_scrub_revisions(session, samples, contexts)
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
    request_digest = _digest(body.model_dump(mode="json"))
    replay = await session.scalar(
        sa.select(HumanReviewDecision).where(
            HumanReviewDecision.presentation_id == presentation.presentation_id,
            HumanReviewDecision.idempotency_key == body.idempotency_key,
        )
    )
    if replay is not None:
        if replay.request_digest != request_digest:
            raise HumanReviewConflict(
                "idempotency key was already used for a different decision"
            )
        return await read_human_review(
            session,
            principal,
            group_id,
            task_id,
            secrets=secret_store,
            _scrub_contexts=contexts,
        )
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
    if presentation.revision >= MAX_PRESENTATION_REVISIONS:
        raise HumanReviewConflict(REVISION_LIMIT_MESSAGE)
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
    return await read_human_review(
        session,
        principal,
        group_id,
        task_id,
        secrets=secret_store,
        _scrub_contexts=contexts,
    )
