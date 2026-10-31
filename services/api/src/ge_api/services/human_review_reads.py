"""Authorized review projections, documents, history and exports."""

from __future__ import annotations

import asyncio
import json
import sys
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from functools import partial
from io import BytesIO
from pathlib import Path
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
    public_review_evidence,
)
from ge_api.services.human_review_access import (
    HumanReviewConflict,
    HumanReviewNotFound,
    _authorize,
    _blind_coverage,
    _check_scrub_revisions,
    _collection,
    _current_collections,
    _inventory,
    _inventory_rows,
    _InventoryRow,
    _matches_display_policy,
    _sample_scrub_contexts,
    _samples,
    _samples_allowed,
    _settled,
    _unavailable_count,
    renderer_policy_version,
)
from ge_api.services.human_review_delivery import (
    EncodedReviewJSON,
    encode_json,
    json_spool,
)
from ge_core.ports.identity import Principal
from ge_core.ports.secrets import SecretStore
from ge_core.ports.storage import ObjectStorage
from ge_core.scrubber import scrub_structure


async def _metadata_result(
    session: AsyncSession, result: HumanReviewRead, *, prepared: bool
) -> HumanReviewRead:
    """Release metadata read transactions while preserving internal writes."""
    from ge_api.services.human_review_contract import ReviewArtifactError
    from ge_api.services.human_review_credentials import release_review_session

    if not prepared:
        try:
            await release_review_session(session)
        except ReviewArtifactError as exc:
            raise HumanReviewConflict(str(exc)) from None
    return result


async def read_human_review(
    session: AsyncSession,
    principal: Principal,
    group_id: UUID,
    task_id: UUID,
    *,
    collection_id: UUID | None = None,
    secrets: SecretStore | None = None,
    _scrub_contexts: dict[UUID, Any] | None = None,
) -> HumanReviewRead:
    """Read only the caller's personal presentation and reveal state."""
    group, writable = await _authorize(session, principal, group_id, task_id)
    current = await _collection(session, group_id, task_id)
    collection = (
        current
        if collection_id is None
        else await _collection(session, group_id, task_id, collection_id=collection_id)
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
                HumanReviewCollection.collection_id != current.collection_id
                if current is not None
                else sa.true(),
            )
        )
    )
    if collection is None:
        task, rows, _, _ = await _inventory(session, group, task_id)
        result = HumanReviewRead(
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
        return await _metadata_result(
            session, result, prepared=_scrub_contexts is not None
        )
    samples = await _samples(session, collection.collection_id)
    await _samples_allowed(session, principal, samples)
    contexts = await _sample_scrub_contexts(
        session, secrets, samples, principal=principal, prepared=_scrub_contexts
    )
    await _authorize(session, principal, group_id, task_id, lock=True)
    await _samples_allowed(session, principal, samples, lock=True)
    await _check_scrub_revisions(session, samples, contexts)
    current = await _collection(session, group_id, task_id)
    if collection_id is None and (
        current is None or current.collection_id != collection.collection_id
    ):
        raise HumanReviewConflict(
            "this saved display is obsolete; prepare the current review"
        )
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
        is_current_policy=current is not None
        and collection.collection_id == current.collection_id,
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
        return await _metadata_result(
            session, result, prepared=_scrub_contexts is not None
        )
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
            identity=scrub_structure(
                _identity(members[candidate.sample_id]),
                contexts[candidate.sample_id].scrubber,
            )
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
    return await _metadata_result(session, result, prepared=_scrub_contexts is not None)


def _identity(sample: HumanReviewSample) -> dict[str, Any]:
    """Project captured execution identity only after the first persisted outcome."""
    return dict(
        trial_id=str(sample.trial_id),
        job_id=str(sample.job_id),
        slot_id=str(sample.slot_id),
        attempt_number=sample.attempt_number,
        configuration=sample.configuration,
        configuration_digest=sample.configuration_digest,
        evidence=public_review_evidence(sample.evidence),
    )


async def _prepared_payload(
    storage: ObjectStorage,
    sample: HumanReviewSample | _DocumentReference,
    *,
    consume: Callable[[dict[str, Any]], int] | None = None,
) -> dict[str, Any] | int:
    """Read and verify the complete immutable CAS object outside authorization locks."""

    def read() -> dict[str, Any] | int:
        """Verify and decode complete bytes in the worker that owns the CAS reader."""
        with storage.open_reader(
            sample.prepared_digest, expected_size=sample.prepared_size
        ) as reader:
            payload = reader.read()
        decoded = json.loads(payload)
        return consume(decoded) if consume is not None else decoded

    try:
        return await asyncio.to_thread(read)
    except FileNotFoundError as exc:
        raise HumanReviewNotFound("prepared review evidence is unavailable") from exc


@dataclass(frozen=True)
class _DocumentReference:
    """Capture the immutable personal binding and verified CAS address across I/O."""

    sample_id: UUID
    collection_id: UUID
    presentation_id: UUID
    trial_id: UUID
    job_id: UUID
    slot_id: UUID
    attempt_number: int
    configuration_digest: str
    membership_digest: str
    prepared_digest: str
    prepared_size: int
    renderer_policy_version: str
    scrub_context: dict[str, Any]
    image_documents: tuple[str, ...] | None
    contexts: dict[UUID, Any] = field(compare=False, repr=False)


async def _document_reference(
    session: AsyncSession,
    principal: Principal,
    group_id: UUID,
    task_id: UUID,
    candidate_id: UUID,
    document: str,
    *,
    lock: bool = False,
    secrets: SecretStore | None = None,
    contexts: dict[UUID, Any] | None = None,
) -> _DocumentReference:
    """Resolve the caller's candidate and require every collection evidence grant."""
    await _authorize(session, principal, group_id, task_id, lock=lock)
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
            .execution_options(populate_existing=True)
        )
    ).first()
    if record is None:
        raise HumanReviewNotFound("no review document")
    sample, collection, presentation = record
    samples = await _samples(session, collection.collection_id)
    await _samples_allowed(session, principal, samples, lock=lock)
    current = await _collection(session, group_id, task_id)
    if current is None or collection.collection_id != current.collection_id:
        raise HumanReviewConflict(
            "this saved display is obsolete; prepare the current review"
        )
    if document == "evidence" and presentation.revealed_at is None:
        raise HumanReviewConflict("record a decision before revealing explanations")
    if lock and contexts is None:
        raise HumanReviewConflict(
            "review credential context must be loaded before locking"
        )
    contexts = await _sample_scrub_contexts(
        session, secrets, samples, principal=principal, prepared=contexts
    )
    if lock:
        await _check_scrub_revisions(session, samples, contexts)
    return _DocumentReference(
        sample_id=sample.sample_id,
        collection_id=collection.collection_id,
        presentation_id=presentation.presentation_id,
        trial_id=sample.trial_id,
        job_id=sample.job_id,
        slot_id=sample.slot_id,
        attempt_number=sample.attempt_number,
        configuration_digest=sample.configuration_digest,
        membership_digest=collection.membership_digest,
        prepared_digest=sample.prepared_digest,
        prepared_size=sample.prepared_size,
        renderer_policy_version=collection.renderer_policy_version,
        scrub_context=contexts[sample.sample_id].binding(),
        image_documents=_image_documents(sample.evidence),
        contexts=contexts,
    )


IMAGE_OWNER_MESSAGE = (
    "Images from another run owner are unavailable. The text redline remains available."
)


def _image_documents(payload: dict[str, Any]) -> tuple[str, ...] | None:
    """Accept only the renderer's explicit private per-document image certificate."""
    marker = payload.get("image_documents")
    if (
        not isinstance(marker, list)
        or any(not isinstance(kind, str) for kind in marker)
        or marker != sorted(set(marker))
        or not set(marker) <= {"original", "revised"}
    ):
        return None
    return tuple(marker)


@asynccontextmanager
async def read_human_review_document(
    session: AsyncSession,
    principal: Principal,
    group_id: UUID,
    task_id: UUID,
    candidate_id: UUID,
    document: str,
    storage: ObjectStorage,
    *,
    data_dir: Path,
    secrets: SecretStore | None = None,
) -> AsyncIterator[EncodedReviewJSON]:
    """Own complete encoding and delivery without request transactions during I/O."""
    from ge_api.services.human_review_read_admission import (
        complete_owned_work,
        read_reservation,
    )

    if document not in {"original", "revised", "redline", "evidence"}:
        raise HumanReviewNotFound("no review document")
    await _authorize(session, principal, group_id, task_id)
    await session.close()
    async with read_reservation(session, principal.user_id) as admitted:
        if not admitted:
            raise HumanReviewConflict(
                "review document read capacity is occupied; retry"
            )
        reference = await _document_reference(
            session,
            principal,
            group_id,
            task_id,
            candidate_id,
            document,
            secrets=secrets,
        )
        await session.close()
        with json_spool(data_dir) as handle:

            def consume(payload: dict[str, Any]) -> int:
                """Validate policy and encode every selected byte in the CAS worker."""
                if not _matches_display_policy(
                    payload.get("policy_version"), payload.get("scrub_version")
                ):
                    raise HumanReviewConflict(
                        "cached display policy is obsolete; prepare the current review"
                    )
                if payload.get("scrub_context") != reference.scrub_context:
                    raise HumanReviewConflict(
                        "cached review credential context does not match"
                    )
                marker = _image_documents(payload)
                if marker is None or marker != reference.image_documents:
                    raise HumanReviewConflict(
                        "cached review image certificate does not match"
                    )
                context = reference.contexts[reference.sample_id]
                if document in marker and any(
                    contributor.owner_id != principal.user_id
                    for contributor in (context.contributors or (context,))
                ):
                    raise HumanReviewConflict(IMAGE_OWNER_MESSAGE)
                selected = (
                    {
                        key: payload[key]
                        for key in ("changes", "provenance", "completion")
                    }
                    if document == "evidence"
                    else {"srcdoc": payload["documents"][document]}
                )
                return encode_json(selected, handle, reference.prepared_size)

            size = await complete_owned_work(
                asyncio.create_task(
                    _prepared_payload(storage, reference, consume=consume)
                )
            )
            assert isinstance(size, int)
            refreshed = await _document_reference(
                session,
                principal,
                group_id,
                task_id,
                candidate_id,
                document,
                secrets=secrets,
            )
            await session.close()
            current = await _document_reference(
                session,
                principal,
                group_id,
                task_id,
                candidate_id,
                document,
                lock=True,
                secrets=secrets,
                contexts=refreshed.contexts,
            )
            if current != reference:
                raise HumanReviewConflict("review document binding changed during read")
            await session.close()
            yield EncodedReviewJSON(handle, size)


async def _export_header(
    session: AsyncSession,
    principal: Principal,
    group_id: UUID,
    task_id: UUID,
    *,
    collection_id: UUID | None = None,
    secrets: SecretStore | None = None,
) -> dict[str, Any]:
    """Project frozen identities and source metadata for a revealed review export."""
    await _authorize(session, principal, group_id, task_id)
    current = await read_human_review(
        session,
        principal,
        group_id,
        task_id,
        collection_id=collection_id,
        secrets=secrets,
    )
    if not current.revealed:
        raise HumanReviewConflict("record a decision before revealing identities")
    collection = await _collection(
        session, group_id, task_id, collection_id=collection_id
    )
    assert collection is not None
    from ge_api.services.machine_measure_roles import machine_measure_projection
    from ge_api.services.runs import trial_reward_summaries

    samples = await _samples(session, collection.collection_id)
    summaries = await trial_reward_summaries(
        session, [sample.trial_id for sample in samples]
    )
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
        dimension, value = summaries.get(sample.trial_id, (None, None))
        primary = next(
            (entry for entry in dimensions if entry["dimension"] == dimension), None
        )
        machine_measures.append(
            dict(
                trial_id=str(sample.trial_id),
                job_id=str(sample.job_id),
                dimensions=dimensions,
                projection=machine_measure_projection(
                    reward=value,
                    role=role,
                    status=primary["status"] if primary else "not_recorded",
                    context_origin="captured_group",
                ),
            )
        )
    result = dict(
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
    )

    from ge_api.services.human_review_credentials import release_review_session

    await release_review_session(session)
    return result


EXPORT_PAGE_REVISIONS = 64


@asynccontextmanager
async def export_human_review(
    session: AsyncSession,
    principal: Principal,
    group_id: UUID,
    task_id: UUID,
    *,
    data_dir: Path,
    collection_id: UUID | None = None,
    secrets: SecretStore | None = None,
) -> AsyncIterator[EncodedReviewJSON]:
    """Spool every retained revision in bounded pages under owned read admission."""
    from ge_api.services.human_review_read_admission import (
        complete_owned_work,
        read_reservation,
    )

    await _authorize(session, principal, group_id, task_id)
    await session.close()
    async with read_reservation(session, principal.user_id) as admitted:
        if not admitted:
            raise HumanReviewConflict(
                "review document read capacity is occupied; retry"
            )
        header = await _export_header(
            session,
            principal,
            group_id,
            task_id,
            collection_id=collection_id,
            secrets=secrets,
        )
        presentation = header["presentation"]
        presentation_id = UUID(presentation["presentation_id"])
        maximum = presentation["revision"]
        await session.close()
        with json_spool(data_dir) as handle:

            def begin() -> None:
                """Encode the bounded header after the request transaction closes."""
                encode_json(header, handle, sys.maxsize)
                handle.seek(-1, 2)
                handle.write(b',"revisions":[')

            await complete_owned_work(asyncio.create_task(asyncio.to_thread(begin)))
            cursor = 0
            while cursor < maximum:
                rows = list(
                    await session.scalars(
                        sa.select(HumanReviewDecision)
                        .where(
                            HumanReviewDecision.presentation_id == presentation_id,
                            HumanReviewDecision.revision > cursor,
                            HumanReviewDecision.revision <= maximum,
                        )
                        .order_by(HumanReviewDecision.revision)
                        .limit(EXPORT_PAGE_REVISIONS)
                    )
                )
                await session.close()
                if not rows:
                    raise HumanReviewConflict("retained review history is incomplete")

                def page(page_rows: list[HumanReviewDecision], after: int) -> None:
                    """Convert one detached bounded page and append its JSON members."""
                    values = [
                        HumanReviewDecisionRead.model_validate(row).model_dump(
                            mode="json"
                        )
                        for row in page_rows
                    ]
                    with BytesIO() as encoded:
                        encode_json(values, encoded, sys.maxsize)
                        if after:
                            handle.write(b",")
                        handle.write(encoded.getbuffer()[1:-1])

                await complete_owned_work(
                    asyncio.create_task(asyncio.to_thread(partial(page, rows, cursor)))
                )
                cursor = rows[-1].revision
            refreshed = await read_human_review(
                session,
                principal,
                group_id,
                task_id,
                collection_id=UUID(header["collection_id"]),
                secrets=secrets,
            )
            await session.close()
            if refreshed.model_dump(mode="json") != presentation:
                raise HumanReviewConflict("review export binding changed during read")

            def finish() -> int:
                """Finish complete JSON before any response bytes become visible."""
                handle.write(b"]}")
                size = handle.tell()
                handle.flush()
                handle.seek(0)
                return size

            size = await complete_owned_work(
                asyncio.create_task(asyncio.to_thread(finish))
            )
            yield EncodedReviewJSON(handle, size)


async def read_human_review_history(
    session: AsyncSession,
    principal: Principal,
    group_id: UUID,
    task_id: UUID,
) -> dict[str, Any]:
    """List the caller's immutable display versions without serving obsolete HTML."""
    await _authorize(session, principal, group_id, task_id, lock=True)
    current = await _collection(session, group_id, task_id)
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
            sa.select(HumanReviewDecision)
            .join(
                HumanReviewPresentation,
                sa.and_(
                    HumanReviewPresentation.presentation_id
                    == HumanReviewDecision.presentation_id,
                    HumanReviewPresentation.revision == HumanReviewDecision.revision,
                ),
            )
            .where(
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
                is_current_policy=current is not None
                and collection.collection_id == current.collection_id,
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
    current = _current_collections(group_id)
    all_samples = list(
        await session.scalars(
            sa.select(HumanReviewSample)
            .join(
                HumanReviewCollection,
                HumanReviewCollection.collection_id == HumanReviewSample.collection_id,
            )
            .where(
                HumanReviewCollection.group_id == group_id,
                HumanReviewCollection.collection_id.in_(
                    sa.select(current.c.collection_id)
                ),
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
            .select_from(RunGroupTask)
            .outerjoin(
                current,
                sa.and_(
                    current.c.group_id == RunGroupTask.group_id,
                    current.c.task_id == RunGroupTask.task_id,
                ),
            )
            .outerjoin(
                HumanReviewCollection,
                HumanReviewCollection.collection_id == current.c.collection_id,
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
    unprepared_rows: dict[UUID, list[_InventoryRow]] = {
        task.task_id: []
        for task, collection, _, _ in rows
        if collection is None and task.review_snapshot is not None
    }
    if unprepared_rows:
        for row in await _inventory_rows(session, group):
            if row.slot.task_id in unprepared_rows:
                unprepared_rows[row.slot.task_id].append(row)
    tasks = []
    for task, collection, count, revision in rows:
        eligible_count = 0
        if collection:
            state = collection.state
            if collection.state == "ready":
                eligible_count = count or 0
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
