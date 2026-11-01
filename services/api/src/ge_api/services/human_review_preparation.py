"""Freeze one task's comparison from complete retained outputs."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    Job,
    JobSubmission,
    RunGroup,
    RunGroupTarget,
    RunGroupTask,
    Trial,
)
from ge_api.db.tables.human_reviews import (
    HumanReviewCollection,
    HumanReviewSample,
)
from ge_api.db.tables.run_groups import (
    RunGroupAttemptCurrentExecution,
    RunGroupAttemptSlot,
)
from ge_api.human_review_schemas import HumanReviewRead
from ge_api.services import human_review_artifacts
from ge_api.services.human_review_access import (
    _WAITING_ARTIFACT_CODES,
    HumanReviewConflict,
    HumanReviewNotFound,
    _authorize,
    _collection,
    _digest,
    _inventory,
    _InventoryRow,
    _json,
    _settled,
    _touch_review_events,
    _visible_trial_ids,
)
from ge_api.services.human_review_artifacts import (
    POLICY_VERSION,
    PreparedReviewArtifacts,
    ReviewArtifactError,
    review_scrubber,
)
from ge_api.services.human_review_reads import read_human_review
from ge_api.services.run_group_retries import _agent_indices
from ge_api.services.run_outputs import LaneOutputStorage
from ge_api.services.runs import config_agent_entries
from ge_core.human_review import EffectiveHumanReview
from ge_core.ports.identity import Principal
from ge_core.ports.runner import RunStatus
from ge_core.ports.secrets import SecretStore
from ge_core.ports.storage import ObjectStorage
from ge_core.scrubber import scrub_structure


class _CohortRefused(Exception):
    """Candidates that can never form a review, recorded so the panel can say why."""

    def __init__(self, reason: str) -> None:
        """Keep the public coverage reason every slot records."""
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class _UnavailableSlot:
    """Carry a single public coverage reason without changing cohort state."""

    reason: str


@dataclass(frozen=True)
class _SlotCandidate:
    """Keep authorized execution identity and its scrubbed configuration together."""

    trial_id: UUID
    configuration: dict[str, Any]
    configuration_digest: str
    scrubber: Callable[[str], str]


async def _match_slot(
    session: AsyncSession,
    principal: Principal,
    slot: RunGroupAttemptSlot,
    current: RunGroupAttemptCurrentExecution,
    job: JobSubmission,
    target: RunGroupTarget,
    trials: list[Trial],
    receipt_count: int,
    executed_digest: str,
    secrets: SecretStore | None,
) -> _SlotCandidate | _UnavailableSlot:
    """Resolve one native target coordinate and authorize its exact task evidence."""
    entries = config_agent_entries(job.harbor_job_config)
    target_index = slot.target_ordinal if current.attempt_number == 0 else 0
    job_trials = [trial for trial in trials if trial.job_id == job.job_id]
    matches = [
        trial
        for trial in job_trials
        if _agent_indices(
            (trial.harbor_payload.get("config") or {}).get("agent"), entries
        )
        == [target_index]
    ]
    if job.purged_at is not None or job.status == RunStatus.CANCELLED:
        return _UnavailableSlot("purged" if job.purged_at is not None else "cancelled")
    if job.status == RunStatus.FAILED:
        return _UnavailableSlot("execution_failed")
    if not matches:
        if receipt_count > 0 and len(job_trials) == receipt_count:
            return _UnavailableSlot("invalid_execution_mapping")
        # Ingestion commits with the terminal status and skips an invalid trial on
        # purpose, so a succeeded slot with no trial here never gets one.
        return _UnavailableSlot(
            "missing_output"
            if job.status == RunStatus.SUCCEEDED
            else "execution_failed"
        )
    if len(matches) != 1 or matches[0].task_digest != executed_digest:
        raise _CohortRefused("ambiguous_execution")
    trial = matches[0]
    if not await _visible_trial_ids(session, principal, [trial.trial_id]):
        raise HumanReviewNotFound("review evidence is unavailable")
    scrubber = await review_scrubber(session, secrets, job.job_id)
    config = scrub_structure(
        {
            "harness": target.harness,
            "harness_version": target.harness_version,
            "model_name": target.model_name,
            "model_provider": trial.model_provider,
            "resolved_model_name": trial.resolved_model_name,
            "evaluation_config": trial.evaluation_config,
            "evaluation_config_digest": trial.evaluation_config_digest,
            "launch_agent": entries[target_index],
        },
        scrubber,
    )
    return _SlotCandidate(trial.trial_id, config, _digest(config), scrubber)


def _check_cohort_original(
    prepared: PreparedReviewArtifacts,
    baseline: str | None,
    original_display: str | None,
) -> tuple[str, str]:
    """Require identical raw and rendered Originals across the cohort."""
    if baseline is not None and baseline != prepared.baseline_sha256:
        raise _CohortRefused("original_mismatch")
    current_original = prepared.document_sha256["original"]
    if original_display is not None and original_display != current_original:
        raise _CohortRefused("original_mismatch")
    return prepared.baseline_sha256, current_original


async def _store_prepared(
    storage: ObjectStorage, prepared: PreparedReviewArtifacts
) -> dict[str, Any]:
    """Store each document as its own CAS object and return the sample's columns."""
    # A cohort that aborts later leaves these objects for the sweep, which keeps them.
    # Accepted: each is rendered from a run its submitter already stored, and preparing
    # again writes the same digest, so this adds at most one document set per run.
    columns: dict[str, Any] = {}
    for kind, document in prepared.documents.items():
        stored = await storage.put_bytes(
            document.encode(), content_type="text/plain; charset=utf-8"
        )
        columns[f"{kind}_digest"] = stored.digest
        columns[f"{kind}_size"] = stored.size_bytes
    details = await storage.put_bytes(
        _json(
            {
                "changes": prepared.changes,
                "provenance": prepared.provenance,
                "completion": prepared.completion,
            }
        ),
        content_type="application/json",
    )
    return dict(
        columns,
        prepared_digest=details.digest,
        prepared_size=details.size_bytes,
        evidence=prepared.model_dump(
            mode="json", exclude={"documents", "changes", "provenance", "completion"}
        ),
    )


async def _prepare_cohort(
    session: AsyncSession,
    principal: Principal,
    task: RunGroupTask,
    rows: list[_InventoryRow],
    trials: list[Trial],
    storage: ObjectStorage,
    *,
    original_storage: ObjectStorage | None,
    lane_output_storage: LaneOutputStorage | None,
    secrets: SecretStore | None,
) -> tuple[str, list[dict[str, Any]], list[dict[str, Any]]]:
    """Render every current slot, returning its state, samples and coverage."""
    snapshot = task.review_snapshot
    assert snapshot is not None
    contract = EffectiveHumanReview.model_validate(snapshot["contract"])
    if contract.digest() != snapshot["digest"]:
        raise _CohortRefused("invalid_contract")
    executed_digest = snapshot.get("executed_task_digest", task.task_digest)
    eligible: list[dict[str, Any]] = []
    coverage: list[dict[str, Any]] = []
    waiting = False
    configurations: set[str] = set()
    baseline: str | None = None
    original_display: str | None = None
    receipt_counts = {
        job_id: count
        for job_id, count in await session.execute(
            sa.select(Job.job_id, Job.n_total_trials).where(
                Job.job_id.in_({row.job.job_id for row in rows})
            )
        )
    }
    for row in rows:
        candidate = await _match_slot(
            session,
            principal,
            row.slot,
            row.current_execution,
            row.job,
            row.target,
            trials,
            receipt_counts.get(row.job.job_id, 0),
            executed_digest,
            secrets,
        )
        entry: dict[str, Any] = {
            "slot_id": str(row.slot.slot_id),
            "state": "unavailable",
        }
        coverage.append(entry)
        if isinstance(candidate, _UnavailableSlot):
            entry["reason"] = candidate.reason
            waiting = waiting or candidate.reason in _WAITING_ARTIFACT_CODES
            continue
        if candidate.configuration_digest in configurations:
            raise _CohortRefused("duplicate_configuration")
        configurations.add(candidate.configuration_digest)
        try:
            prepared = await human_review_artifacts.prepare_trial_review_artifacts(
                session,
                principal,
                candidate.trial_id,
                contract.descriptor,
                scrubber=candidate.scrubber,
                storage=storage,
                original_storage=original_storage,
                lane_output_storage=lane_output_storage,
            )
        except ReviewArtifactError as exc:
            entry["reason"] = exc.code
            waiting = waiting or exc.code in _WAITING_ARTIFACT_CODES
            continue
        if prepared is None:
            entry["reason"] = "waiting_for_artifacts"
            waiting = True
            continue
        baseline, original_display = _check_cohort_original(
            prepared, baseline, original_display
        )
        eligible.append(
            dict(
                sample_id=uuid4(),
                slot_id=row.slot.slot_id,
                trial_id=candidate.trial_id,
                job_id=row.job.job_id,
                attempt_number=row.current_execution.attempt_number,
                configuration=candidate.configuration,
                configuration_digest=candidate.configuration_digest,
                **await _store_prepared(storage, prepared),
            )
        )
        entry["state"] = "eligible"
    state = (
        "waiting_for_artifacts"
        if waiting
        else "insufficient_eligible_outputs"
        if len(eligible) < 2
        else "ready"
    )
    return state, eligible, coverage


async def _prepare_human_review(
    session: AsyncSession,
    principal: Principal,
    group_id: UUID,
    task_id: UUID,
    storage: ObjectStorage,
    *,
    original_storage: ObjectStorage | None = None,
    lane_output_storage: LaneOutputStorage | None = None,
    secrets: SecretStore | None = None,
) -> HumanReviewRead:
    """Prepare CAS displays outside locks, then freeze the complete compatible set."""
    group, _ = await _authorize(session, principal, group_id, task_id, write=True)
    existing = await _collection(session, group_id, task_id)
    if existing is not None and existing.state == "ready":
        return await read_human_review(session, principal, group_id, task_id)
    task, rows, trials, identity = await _inventory(session, group, task_id)
    if not _settled(group, rows):
        return await _record_preparation(
            session, principal, group, task, identity, "collecting_runs", [], []
        )
    try:
        state, eligible, coverage = await _prepare_cohort(
            session,
            principal,
            task,
            rows,
            trials,
            storage,
            original_storage=original_storage,
            lane_output_storage=lane_output_storage,
            secrets=secrets,
        )
    except _CohortRefused as refused:
        state, eligible = "insufficient_eligible_outputs", []
        coverage = [
            {
                "slot_id": str(row.slot.slot_id),
                "state": "unavailable",
                "reason": refused.reason,
            }
            for row in rows
        ]
    return await _record_preparation(
        session, principal, group, task, identity, state, eligible, coverage
    )


async def _record_preparation(
    session: AsyncSession,
    principal: Principal,
    group: RunGroup,
    task: RunGroupTask,
    identity: str,
    state: str,
    eligible: list[dict[str, Any]],
    coverage: list[dict[str, Any]],
) -> HumanReviewRead:
    """Serialize on the group, then freeze unless membership moved during I/O."""
    group_id, task_id = group.group_id, task.task_id
    await session.close()
    locked, _ = await _authorize(
        session, principal, group_id, task_id, lock=True, write=True
    )
    collection = await _collection(session, group_id, task_id)
    if collection is not None and collection.state == "ready":
        return await read_human_review(session, principal, group_id, task_id)
    latest_task, _, _, latest_identity = await _inventory(session, locked, task_id)
    if latest_identity != identity:
        raise HumanReviewConflict(
            "execution membership changed during preparation; prepare again"
        )
    snapshot = latest_task.review_snapshot
    assert snapshot is not None
    members = [
        {
            key: str(value) if isinstance(value, UUID) else value
            for key, value in member.items()
        }
        for member in eligible
    ]
    if collection is None:
        collection = HumanReviewCollection(
            collection_id=uuid4(),
            group_id=group_id,
            task_id=task_id,
            task_digest=snapshot.get("executed_task_digest", latest_task.task_digest),
            contract_digest=snapshot["digest"],
            contract_snapshot=snapshot,
            membership_digest=_digest(members),
            intended_count=locked.target_count,
            renderer_policy_version=POLICY_VERSION,
            state=state,
            coverage=coverage,
        )
        session.add(collection)
    else:
        collection.updated_at = datetime.now(UTC)
        collection.state = state
        collection.coverage = coverage
        collection.membership_digest = _digest(members)
    await session.flush()
    if state == "ready":
        session.add_all(
            HumanReviewSample(collection_id=collection.collection_id, **member)
            for member in eligible
        )
        await session.flush()
    await _touch_review_events(session, group_id)
    return await read_human_review(session, principal, group_id, task_id)


async def prepare_human_review(
    session: AsyncSession,
    principal: Principal,
    group_id: UUID,
    task_id: UUID,
    storage: ObjectStorage,
    *,
    original_storage: ObjectStorage | None = None,
    lane_output_storage: LaneOutputStorage | None = None,
    secrets: SecretStore | None = None,
) -> HumanReviewRead:
    """Freeze one comparison; concurrent callers settle on the first committed row."""
    try:
        result = await _prepare_human_review(
            session,
            principal,
            group_id,
            task_id,
            storage,
            original_storage=original_storage,
            lane_output_storage=lane_output_storage,
            secrets=secrets,
        )
        await session.commit()
        return result
    except BaseException:
        await session.rollback()
        raise
