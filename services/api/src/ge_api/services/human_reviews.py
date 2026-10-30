"""Group-scoped frozen comparisons and authenticated personal decisions."""

from __future__ import annotations

import asyncio
import hashlib
import json
import secrets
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
    Task,
    Trial,
    TrialReward,
)
from ge_api.db.tables.custom_benchmarks import CustomBenchmark
from ge_api.db.tables.human_reviews import (
    HumanReviewCandidate,
    HumanReviewCollection,
    HumanReviewDecision,
    HumanReviewPresentation,
    HumanReviewSample,
)
from ge_api.db.tables.run_groups import (
    RunGroupAttemptCurrentExecution,
    RunGroupAttemptExecution,
    RunGroupAttemptSlot,
)
from ge_api.human_review_schemas import (
    HumanReviewCandidateRead,
    HumanReviewDecisionRead,
    HumanReviewRead,
    HumanReviewSave,
)
from ge_api.services.benchmark_access import benchmark_grant
from ge_api.services.run_groups import can_see_run_group
from ge_api.services.runs import config_agent_entries
from ge_api.services.visibility import trial_visible_to, visible_to
from ge_core.human_review import EffectiveHumanReview
from ge_core.ports.identity import Principal
from ge_core.ports.runner import RunStatus
from ge_core.ports.storage import ObjectStorage
from ge_core.scrubber import scrub, scrub_structure

MAX_REVIEW_CANDIDATES = 32
PRESENTATION_POLICY = "ge-blind-html-v1"
_TERMINAL = {RunStatus.SUCCEEDED, RunStatus.FAILED, RunStatus.CANCELLED}

_WAITING_ARTIFACT_CODES = frozenset(
    {
        "missing_artifacts",
        "incomplete_execution",
        "waiting_for_artifacts",
        "unavailable",
        "unavailable_artifacts",
    }
)


class HumanReviewNotFound(LookupError):
    """A review or any of its evidence is outside the caller's current access."""


class HumanReviewConflict(ValueError):
    """Readiness, frozen identity or expected revision prevents the command."""


class HumanReviewReadOnly(PermissionError):
    """A View recipient may inspect but cannot record a personal outcome."""


def _display_policy() -> dict[str, str]:
    """Name the renderer and scrubber that jointly define served display bytes."""
    from ge_api.services.human_review_artifacts import (
        POLICY_VERSION,
        scrub_policy_version,
    )

    return {"renderer": POLICY_VERSION, "scrub": scrub_policy_version()}


def renderer_policy_version() -> str:
    """Address both policies so scrubber changes also create a new collection."""
    return _digest(_display_policy())


def _matches_display_policy(renderer: str | None, scrubber: str | None) -> bool:
    """Refuse cached bytes prepared under either obsolete display policy."""
    return _display_policy() == {"renderer": renderer, "scrub": scrubber}


def _digest(value: Any) -> str:
    """Hash canonical public snapshots without depending on object insertion order."""
    return "sha256:" + hashlib.sha256(_json(value)).hexdigest()


def _json(value: Any) -> bytes:
    """Serialize one immutable snapshot deterministically."""
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode()


def _label(ordinal: int) -> str:
    """Name arbitrary candidate counts with spreadsheet-style opaque letters."""
    result = ""
    while ordinal >= 0:
        result = chr(65 + ordinal % 26) + result
        ordinal = ordinal // 26 - 1
    return result


async def _authorize(
    session: AsyncSession,
    principal: Principal,
    group_id: UUID,
    task_id: UUID | None,
    *,
    lock: bool = False,
    write: bool = False,
) -> tuple[RunGroup, bool]:
    """Serialize benchmark/task revocation before group and presentation row locks."""
    group = await session.get(RunGroup, group_id)
    if group is None:
        raise HumanReviewNotFound("no human review group")
    can_write = group.submitted_by == principal.user_id
    if group.custom_benchmark_id is not None:
        statement = sa.select(CustomBenchmark).where(
            CustomBenchmark.benchmark_id == group.custom_benchmark_id
        )
        if lock:
            statement = statement.with_for_update().execution_options(
                populate_existing=True
            )
        benchmark = await session.scalar(statement)
        grant = await session.scalar(
            sa.select(benchmark_grant(principal, group.custom_benchmark_id))
        )
        if benchmark is None or not (benchmark.owner_id == principal.user_id or grant):
            raise HumanReviewNotFound("no human review benchmark")
        can_write = benchmark.owner_id == principal.user_id or bool(
            await session.scalar(
                sa.select(benchmark_grant(principal, benchmark.benchmark_id, edit=True))
            )
        )
        if write and (
            benchmark.archived_at is not None
            or benchmark.deletion_started_at is not None
        ):
            raise HumanReviewReadOnly("this benchmark is read-only")
    task_query = (
        sa.select(Task)
        .join(RunGroupTask, RunGroupTask.task_id == Task.task_id)
        .where(RunGroupTask.group_id == group_id)
        .order_by(Task.task_id)
    )
    if task_id is not None:
        task_query = task_query.where(Task.task_id == task_id)
    if lock:
        task_query = task_query.with_for_update(of=Task, read=True).execution_options(
            populate_existing=True
        )
    tasks = list(await session.scalars(task_query))
    if not tasks or not await can_see_run_group(session, group, principal):
        raise HumanReviewNotFound("no human review group")
    visible = set(
        await session.scalars(
            sa.select(Task.task_id).where(
                Task.task_id.in_([task.task_id for task in tasks]),
                visible_to(principal),
            )
        )
    )
    if len(visible) != len(tasks):
        raise HumanReviewNotFound("no human review task")
    if lock:
        group = await session.scalar(
            sa.select(RunGroup)
            .where(RunGroup.group_id == group_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if group is None:
            raise HumanReviewNotFound("no human review group")
    if write and not can_write:
        raise HumanReviewReadOnly(
            "benchmark Edit access is required to record your review"
        )
    return group, can_write


async def _samples_allowed(
    session: AsyncSession,
    principal: Principal,
    samples: list[HumanReviewSample],
    *,
    lock: bool = False,
) -> None:
    """Require the intersection of every frozen sample's current evidence grants."""
    ids = {sample.trial_id for sample in samples}
    if not ids:
        return
    if lock:
        await session.execute(
            sa.select(JobSubmission.job_id)
            .where(JobSubmission.job_id.in_({sample.job_id for sample in samples}))
            .order_by(JobSubmission.job_id)
            .with_for_update(read=True)
        )
        await session.execute(
            sa.select(Trial.trial_id)
            .where(Trial.trial_id.in_(ids))
            .order_by(Trial.trial_id)
            .with_for_update(read=True)
        )
    allowed = set(
        await session.scalars(
            sa.select(Trial.trial_id).where(
                Trial.trial_id.in_(ids), trial_visible_to(principal)
            )
        )
    )
    if allowed != ids:
        raise HumanReviewNotFound("review evidence is unavailable")


async def _collection(
    session: AsyncSession,
    group_id: UUID,
    task_id: UUID,
    *,
    collection_id: UUID | None = None,
) -> HumanReviewCollection | None:
    """Find the frozen review child without introducing a second group hierarchy."""
    return await session.scalar(
        sa.select(HumanReviewCollection).where(
            HumanReviewCollection.group_id == group_id,
            HumanReviewCollection.task_id == task_id,
            HumanReviewCollection.collection_id == collection_id
            if collection_id is not None
            else HumanReviewCollection.renderer_policy_version
            == renderer_policy_version(),
        )
    )


async def _samples(
    session: AsyncSession, collection_id: UUID
) -> list[HumanReviewSample]:
    """Read the immutable eligible membership in a stable internal order."""
    return list(
        await session.scalars(
            sa.select(HumanReviewSample)
            .where(HumanReviewSample.collection_id == collection_id)
            .order_by(HumanReviewSample.sample_id)
        )
    )


async def _inventory(
    session: AsyncSession,
    group: RunGroup,
    task_id: UUID,
) -> tuple[RunGroupTask, list[Any], list[Trial], str]:
    """Resolve current physical slots once, keeping retries separate from regrades."""
    task = await session.scalar(
        sa.select(RunGroupTask)
        .where(RunGroupTask.group_id == group.group_id, RunGroupTask.task_id == task_id)
        .execution_options(populate_existing=True)
    )
    if task is None or task.review_snapshot is None:
        raise HumanReviewConflict("this launch has no captured human-review contract")
    if group.n_attempts != 1 or not 1 <= group.target_count <= MAX_REVIEW_CANDIDATES:
        raise HumanReviewConflict(
            "human review requires one attempt and 1 to 32 configurations"
        )
    rows = list(
        (
            await session.execute(
                sa.select(
                    RunGroupAttemptSlot,
                    RunGroupAttemptCurrentExecution,
                    RunGroupAttemptExecution,
                    JobSubmission,
                    RunGroupTarget,
                )
                .join(
                    RunGroupAttemptCurrentExecution,
                    RunGroupAttemptCurrentExecution.slot_id
                    == RunGroupAttemptSlot.slot_id,
                )
                .join(
                    RunGroupAttemptExecution,
                    sa.and_(
                        RunGroupAttemptExecution.slot_id
                        == RunGroupAttemptCurrentExecution.slot_id,
                        RunGroupAttemptExecution.attempt_number
                        == RunGroupAttemptCurrentExecution.attempt_number,
                    ),
                )
                .join(
                    JobSubmission,
                    JobSubmission.job_id == RunGroupAttemptCurrentExecution.job_id,
                )
                .join(
                    RunGroupTarget,
                    sa.and_(
                        RunGroupTarget.group_id == RunGroupAttemptSlot.group_id,
                        RunGroupTarget.ordinal == RunGroupAttemptSlot.target_ordinal,
                    ),
                )
                .where(
                    RunGroupAttemptSlot.group_id == group.group_id,
                    RunGroupAttemptSlot.task_id == task_id,
                )
                .order_by(RunGroupAttemptSlot.target_ordinal)
                .execution_options(populate_existing=True)
            )
        ).all()
    )
    trials = list(
        await session.scalars(
            sa.select(Trial)
            .where(Trial.job_id.in_({row[3].job_id for row in rows}))
            .order_by(Trial.trial_id)
            .execution_options(populate_existing=True)
        )
    )
    identity = _digest(
        [
            [
                str(row[0].slot_id),
                str(row[1].job_id),
                row[1].attempt_number,
                row[3].status.value,
                row[2].automatic_retry_decision,
                str(row[2].next_attempt_at),
            ]
            for row in rows
        ]
        + [
            [str(trial.trial_id), trial.task_digest, trial.artifacts_digest]
            for trial in trials
        ]
    )
    return task, rows, trials, identity


def _settled(group: RunGroup, rows: list[Any]) -> bool:
    """Wait for every intended slot and any pending automatic replacement decision."""
    return len(rows) == group.target_count and all(
        row[3].status in _TERMINAL
        and row[2].next_attempt_at is None
        and not (
            row[3].status == RunStatus.FAILED
            and group.retry_max_retries > 0
            and row[2].automatic_retry_decision is None
            and group.cancel_requested_at is None
        )
        for row in rows
    )


async def prepare_human_review(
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


def _blind_coverage(coverage: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Count availability without correlating labels with target positions."""
    counts: dict[tuple[str, str | None], int] = {}
    for item in coverage:
        key = item["state"], item.get("reason")
        counts[key] = counts.get(key, 0) + 1
    return [
        {"state": state, "reason": reason, "count": count}
        for (state, reason), count in sorted(
            counts.items(), key=lambda pair: str(pair[0])
        )
    ]


def _unavailable_count(coverage: list[dict[str, Any]]) -> int:
    """Count failed coverage separately from outputs still awaiting publication."""
    return sum(
        item["state"] == "unavailable"
        and item.get("reason") not in _WAITING_ARTIFACT_CODES
        for item in coverage
    )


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


async def open_human_review(
    session: AsyncSession,
    principal: Principal,
    group_id: UUID,
    task_id: UUID,
) -> HumanReviewRead:
    """Randomize once per reviewer and reuse that immutable opaque mapping forever."""
    await _authorize(session, principal, group_id, task_id, lock=True, write=True)
    collection = await _collection(session, group_id, task_id)
    if collection is None or collection.state != "ready":
        raise HumanReviewConflict("prepare the complete comparison before opening it")
    samples = await _samples(session, collection.collection_id)
    await _samples_allowed(session, principal, samples, lock=True)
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
    return await read_human_review(session, principal, group_id, task_id)


async def save_human_review(
    session: AsyncSession,
    principal: Principal,
    group_id: UUID,
    task_id: UUID,
    body: HumanReviewSave,
) -> HumanReviewRead:
    """Append a revision atomically, rejecting stale edits and changed-body replays."""
    await _authorize(session, principal, group_id, task_id, lock=True, write=True)
    collection = await _collection(session, group_id, task_id)
    if collection is None:
        raise HumanReviewConflict("no prepared comparison")
    await _samples_allowed(
        session, principal, await _samples(session, collection.collection_id), lock=True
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
        return await read_human_review(session, principal, group_id, task_id)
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
    return await read_human_review(session, principal, group_id, task_id)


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
