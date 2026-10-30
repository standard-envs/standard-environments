"""Bounded collection preparation from complete retained evidence."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    Job,
    RunGroup,
    RunGroupTask,
    Trial,
)
from ge_api.db.tables.human_reviews import (
    HumanReviewCollection,
    HumanReviewSample,
)
from ge_api.human_review_schemas import (
    HumanReviewRead,
)
from ge_api.services.human_review_access import (
    _WAITING_ARTIFACT_CODES,
    HumanReviewConflict,
    HumanReviewNotFound,
    _authorize,
    _collection,
    _digest,
    _inventory,
    _json,
    _matches_display_policy,
    _samples,
    _samples_allowed,
    _settled,
    renderer_policy_version,
)
from ge_api.services.human_review_reads import read_human_review
from ge_api.services.runs import config_agent_entries
from ge_api.services.visibility import trial_visible_to
from ge_core.human_review import EffectiveHumanReview
from ge_core.ports.identity import Principal
from ge_core.ports.runner import RunStatus
from ge_core.ports.storage import ObjectStorage
from ge_core.scrubber import scrub, scrub_structure


async def _prepare_human_review(
    session: AsyncSession,
    principal: Principal,
    group_id: UUID,
    task_id: UUID,
    storage: ObjectStorage,
    **artifact_options: Any,
) -> HumanReviewRead:
    """Prepare CAS displays outside locks, then freeze the complete compatible set."""
    from ge_api.services.human_review_artifacts import (
        ReviewArtifactError,
        prepare_trial_review_artifacts,
    )

    group, _ = await _authorize(session, principal, group_id, task_id, write=True)
    existing = await _collection(session, group_id, task_id)
    if existing is not None and existing.state == "ready":
        return await read_human_review(session, principal, group_id, task_id)
    previous = await session.scalar(
        sa.select(HumanReviewCollection)
        .where(
            HumanReviewCollection.group_id == group_id,
            HumanReviewCollection.task_id == task_id,
            HumanReviewCollection.state == "ready",
            HumanReviewCollection.renderer_policy_version != renderer_policy_version(),
        )
        .order_by(HumanReviewCollection.created_at.desc())
        .limit(1)
    )
    if previous is not None:
        return await _prepare_policy_version(
            session, principal, group, previous, storage, **artifact_options
        )
    task, rows, trials, identity = await _inventory(session, group, task_id)
    if not _settled(group, rows):
        return await _record_preparation(
            session, principal, group, task, identity, "collecting_runs", [], []
        )
    snapshot = task.review_snapshot
    assert snapshot is not None
    contract = EffectiveHumanReview.model_validate(snapshot["contract"])
    if contract.digest() != snapshot["digest"]:
        raise HumanReviewConflict("captured review contract digest does not match")
    executed_digest = snapshot.get("executed_task_digest", task.task_digest)
    eligible: list[dict[str, Any]] = []
    coverage: list[dict[str, Any]] = []
    waiting = False
    configurations: set[str] = set()
    baseline: str | None = None
    receipt_counts = {
        job_id: count
        for job_id, count in await session.execute(
            sa.select(Job.job_id, Job.n_total_trials).where(
                Job.job_id.in_({row[3].job_id for row in rows})
            )
        )
    }
    for slot, current, _execution, job, target in rows:
        from ge_api.services.run_group_retries import _agent_indices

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
        entry: dict[str, Any] = {"slot_id": str(slot.slot_id), "state": "unavailable"}
        coverage.append(entry)
        if job.purged_at is not None or job.status == RunStatus.CANCELLED:
            entry["reason"] = "purged" if job.purged_at is not None else "cancelled"
            continue
        if not matches:
            complete_inventory = (
                receipt_counts.get(job.job_id, 0) > 0
                and len(job_trials) == receipt_counts[job.job_id]
            )
            if complete_inventory:
                entry["reason"] = "invalid_execution_mapping"
            else:
                entry["reason"] = (
                    "waiting_for_artifacts"
                    if job.status == RunStatus.SUCCEEDED
                    else "execution_failed"
                )
                waiting = waiting or job.status == RunStatus.SUCCEEDED
            continue
        if len(matches) != 1 or matches[0].task_digest != executed_digest:
            raise HumanReviewConflict(
                "slot evidence does not identify one exact executed task version"
            )
        trial = matches[0]
        if not await session.scalar(
            sa.select(
                sa.exists().where(
                    Trial.trial_id == trial.trial_id, trial_visible_to(principal)
                )
            )
        ):
            raise HumanReviewNotFound("review evidence is unavailable")
        config = {
            "harness": target.harness,
            "harness_version": target.harness_version,
            "model_name": target.model_name,
            "model_provider": trial.model_provider,
            "resolved_model_name": trial.resolved_model_name,
            "evaluation_config": trial.evaluation_config,
            "evaluation_config_digest": trial.evaluation_config_digest,
            "launch_agent": scrub_structure(entries[target_index], scrub),
        }
        config_digest = _digest(config)
        if config_digest in configurations:
            raise HumanReviewConflict(
                "duplicate target configurations cannot form an N-way review"
            )
        configurations.add(config_digest)
        try:
            prepared = await prepare_trial_review_artifacts(
                session,
                principal,
                trial.trial_id,
                contract.descriptor,
                storage=storage,
                **artifact_options,
            )
        except ReviewArtifactError as exc:
            if exc.code == "cohort_resource_limit":
                raise HumanReviewConflict(str(exc)) from exc
            entry["reason"] = exc.code
            waiting = waiting or exc.code in _WAITING_ARTIFACT_CODES
            continue
        if prepared is None:
            entry["reason"] = "waiting_for_artifacts"
            waiting = True
            continue
        if not _matches_display_policy(prepared.policy_version, prepared.scrub_version):
            raise HumanReviewConflict(
                "renderer policy changed during preparation; prepare again"
            )
        if baseline is not None and baseline != prepared.baseline_sha256:
            raise HumanReviewConflict(
                "candidate original documents do not have the same bytes"
            )
        baseline = prepared.baseline_sha256
        payload = prepared.model_dump(mode="json")
        stored = await storage.put_bytes(
            _json(payload), content_type="application/json"
        )
        evidence = {
            key: value
            for key, value in payload.items()
            if key not in {"documents", "changes", "provenance", "completion"}
        }
        eligible.append(
            dict(
                sample_id=uuid4(),
                slot_id=slot.slot_id,
                trial_id=trial.trial_id,
                job_id=job.job_id,
                attempt_number=current.attempt_number,
                configuration=config,
                configuration_digest=config_digest,
                prepared_digest=stored.digest,
                prepared_size=stored.size_bytes,
                evidence=evidence,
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
    return await _record_preparation(
        session, principal, group, task, identity, state, eligible, coverage
    )


async def _prepare_policy_version(
    session: AsyncSession,
    principal: Principal,
    group: RunGroup,
    source: HumanReviewCollection,
    storage: ObjectStorage,
    **artifact_options: Any,
) -> HumanReviewRead:
    """Prepare a new display version from the prior frozen execution membership."""
    from ge_api.services.human_review_artifacts import (
        ReviewArtifactError,
        prepare_trial_review_artifacts,
    )

    samples = await _samples(session, source.collection_id)
    await _samples_allowed(session, principal, samples)
    task = await session.scalar(
        sa.select(RunGroupTask).where(
            RunGroupTask.group_id == source.group_id,
            RunGroupTask.task_id == source.task_id,
        )
    )
    if task is None:
        raise HumanReviewNotFound("no human review task")
    contract = EffectiveHumanReview.model_validate(source.contract_snapshot["contract"])
    coverage = [dict(entry) for entry in source.coverage]
    eligible = []
    waiting = False
    for sample in samples:
        entry = next(
            item for item in coverage if item["slot_id"] == str(sample.slot_id)
        )
        try:
            prepared = await prepare_trial_review_artifacts(
                session,
                principal,
                sample.trial_id,
                contract.descriptor,
                storage=storage,
                **artifact_options,
            )
        except ReviewArtifactError as exc:
            if exc.code == "cohort_resource_limit":
                raise HumanReviewConflict(str(exc)) from exc
            entry.update(state="unavailable", reason=exc.code)
            waiting = waiting or exc.code in _WAITING_ARTIFACT_CODES
            continue
        if prepared is None:
            entry.update(state="unavailable", reason="waiting_for_artifacts")
            waiting = True
            continue
        if not _matches_display_policy(prepared.policy_version, prepared.scrub_version):
            raise HumanReviewConflict(
                "renderer policy changed during preparation; prepare again"
            )
        payload = prepared.model_dump(mode="json")
        previous = sample.evidence
        if (
            payload["baseline_sha256"] != previous.get("baseline_sha256")
            or payload["boundary_evidence"] != previous.get("boundary_evidence")
            or any(
                payload["files"].get(path, {}).get("raw_sha256")
                != evidence.get("raw_sha256")
                for path, evidence in previous.get("files", {}).items()
            )
        ):
            raise HumanReviewConflict(
                "retained raw evidence changed; saved comparisons cannot be rewritten"
            )
        stored = await storage.put_bytes(
            _json(payload), content_type="application/json"
        )
        eligible.append(
            dict(
                sample_id=uuid4(),
                slot_id=sample.slot_id,
                trial_id=sample.trial_id,
                job_id=sample.job_id,
                attempt_number=sample.attempt_number,
                configuration=sample.configuration,
                configuration_digest=sample.configuration_digest,
                prepared_digest=stored.digest,
                prepared_size=stored.size_bytes,
                evidence={
                    key: value
                    for key, value in payload.items()
                    if key not in {"documents", "changes", "provenance", "completion"}
                },
            )
        )
    state = (
        "waiting_for_artifacts"
        if waiting
        else "ready"
        if len(eligible) >= 2
        else "insufficient_eligible_outputs"
    )
    return await _record_preparation(
        session,
        principal,
        group,
        task,
        source.membership_digest,
        state,
        eligible,
        coverage,
        source=source,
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
    *,
    source: HumanReviewCollection | None = None,
) -> HumanReviewRead:
    """Serialize the final identity/ACL check after all artifact work has finished."""
    group_id, task_id = group.group_id, task.task_id
    await _authorize(session, principal, group_id, task_id, lock=True, write=True)
    collection = await _collection(session, group_id, task_id)
    if collection is not None and collection.state == "ready":
        return await read_human_review(session, principal, group_id, task_id)
    if source is None:
        latest_task, _, _, latest_identity = await _inventory(session, group, task_id)
        if latest_identity != identity:
            raise HumanReviewConflict(
                "execution membership changed during preparation; prepare again"
            )
        snapshot = latest_task.review_snapshot
    else:
        await _samples_allowed(
            session, principal, await _samples(session, source.collection_id), lock=True
        )
        snapshot = source.contract_snapshot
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
            task_digest=source.task_digest
            if source is not None
            else snapshot.get("executed_task_digest", task.task_digest),
            contract_digest=snapshot["digest"],
            contract_snapshot=snapshot,
            membership_digest=_digest(members),
            intended_count=source.intended_count
            if source is not None
            else group.target_count,
            renderer_policy_version=renderer_policy_version(),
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
        samples = [
            HumanReviewSample(collection_id=collection.collection_id, **member)
            for member in eligible
        ]
        session.add_all(samples)
        await session.flush()
        await _samples_allowed(session, principal, samples, lock=True)
    return await read_human_review(session, principal, group_id, task_id)


_IN_FLIGHT: dict[tuple[UUID, UUID, str], asyncio.Future[None]] = {}


async def prepare_human_review(
    session: AsyncSession,
    principal: Principal,
    group_id: UUID,
    task_id: UUID,
    storage: ObjectStorage,
    **artifact_options: Any,
) -> HumanReviewRead:
    """Coalesce authorized callers and reserve a cohort before artifact I/O."""
    from ge_api.services.human_review_admission import preparation_reservation
    from ge_api.services.human_review_execution import (
        PreparationBudget,
        preparation_budget,
    )

    await _authorize(session, principal, group_id, task_id, write=True)
    existing = await _collection(session, group_id, task_id)
    if existing is not None and existing.state == "ready":
        return await read_human_review(session, principal, group_id, task_id)
    key = group_id, task_id, renderer_policy_version()
    await session.close()
    pending = _IN_FLIGHT.get(key)
    if pending is not None:
        await asyncio.shield(pending)
        return await read_human_review(session, principal, group_id, task_id)
    future: asyncio.Future[None] = asyncio.get_running_loop().create_future()
    _IN_FLIGHT[key] = future
    try:
        async with preparation_reservation(
            session, principal.user_id, *key
        ) as admitted:
            if not admitted:
                return await read_human_review(session, principal, group_id, task_id)
            budget_token = preparation_budget.set(PreparationBudget())
            try:
                result = await _prepare_human_review(
                    session, principal, group_id, task_id, storage, **artifact_options
                )
                await session.commit()
                return result
            except BaseException:
                await session.rollback()
                raise
            finally:
                preparation_budget.reset(budget_token)
    finally:
        _IN_FLIGHT.pop(key, None)
        future.set_result(None)
