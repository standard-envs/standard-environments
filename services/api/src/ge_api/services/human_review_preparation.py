"""Freeze one task's comparison from complete retained outputs."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from types import MappingProxyType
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
    ReviewRoute,
    TaskFamily,
    _authorize,
    _collection,
    _digest,
    _executed_digest,
    _final,
    _intended,
    _inventory,
    _InventoryRow,
    _json,
    _lock_scope,
    _newest_revisions,
    _samples,
    _Scope,
    _task_family,
    _touch_review_events,
    _visible_trial_ids,
    lock_review_routes,
    review_routes,
)
from ge_api.services.human_review_artifacts import (
    POLICY_VERSION,
    PreparedReviewArtifacts,
    ReviewArtifactError,
    review_scrubber,
)
from ge_api.services.human_review_contract import NEVER_REVIEWED
from ge_api.services.human_review_reads import read_human_review
from ge_api.services.run_group_retries import _agent_indices
from ge_api.services.run_outputs import LaneOutputStorage
from ge_api.services.runs import config_agent_entries, slot_agent_index
from ge_cli_core.human_review import EffectiveHumanReview
from ge_cli_core.scrubber import scrub_structure
from ge_core.ports.identity import Principal
from ge_core.ports.runner import RunStatus
from ge_core.ports.secrets import SecretStore
from ge_core.ports.storage import ObjectStorage

_DOCUMENTS = ("prepared", "original", "revised", "redline")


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


async def _regraded_agent(
    session: AsyncSession, job: JobSubmission
) -> tuple[int, list[dict[str, Any]]]:
    """The agent entries of the run that left a regrade's trial, and the one that trial
    ran; -1 when the trial or one matching entry is missing."""
    regraded = await session.get(Trial, job.retry_of_trial_id)
    source = await session.get(JobSubmission, regraded.job_id) if regraded else None
    entries = config_agent_entries(source.harbor_job_config if source else None)
    agent = (
        (regraded.harbor_payload.get("config") or {}).get("agent") if regraded else None
    )
    found = _agent_indices(agent, entries)
    return (found[0] if len(found) == 1 else -1), entries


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
    target_index = slot_agent_index(
        entries, slot.target_ordinal, current.attempt_number
    )
    job_trials = [trial for trial in trials if trial.job_id == job.job_id]
    regrade = bool(job.replaces_grade and job.retry_of_trial_id)
    grader_only = regrade and not entries
    if grader_only:
        # A grader-only regrade stores no `agents` (Batch drops them) and grades only
        # the trial it names, so that trial's own run names the slot's agent.
        target_index, entries = await _regraded_agent(session, job)
    matches = [
        trial
        for trial in job_trials
        if grader_only
        or _agent_indices(
            (trial.harbor_payload.get("config") or {}).get("agent"), entries
        )
        == [target_index]
    ]
    if job.purged_at is not None:
        return _UnavailableSlot("purged")
    if job.status in NEVER_REVIEWED:
        cancelled = job.status == RunStatus.CANCELLED
        return _UnavailableSlot("cancelled" if cancelled else "execution_failed")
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
    # One run's own evidence problem leaves that run out, never the other groups' runs.
    if len(matches) != 1 or target_index < 0:
        return _UnavailableSlot("ambiguous_execution")
    trial = matches[0]
    ran = trial.task_digest
    # A regrade on a newer version copies the regraded trial's agent output, so
    # the version that agent ran is the one this slot's review compares.
    if ran != executed_digest and regrade:
        # Review finding shown invalid: one hop is the lineage root, since
        # `retry_grading_job` swaps a regrade for its root and
        # `_build_version_regrade_retry` copies it; production held no chained
        # regrade (read-only count, 2026-11-27).
        regraded = await session.get(Trial, job.retry_of_trial_id)
        ran = regraded.task_digest if regraded is not None else None
    if ran != executed_digest:
        return _UnavailableSlot("ambiguous_execution")
    # A run the preparer cannot see stays in coverage only as its slot id, a key no
    # route accepts, so an export names no output, model or trial of it; no review
    # scope in production holds a generated task either (0 of 4 groups, 2026-11-01).
    if not await _visible_trial_ids(session, principal, [trial.trial_id]):
        return _UnavailableSlot("not_visible")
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
    prepared: PreparedReviewArtifacts, first: tuple[str, str] | None
) -> tuple[str, str]:
    """Require identical raw and rendered Originals across one version's runs; each
    candidate shows its own, so versions that changed the input still compare."""
    current = (prepared.baseline_sha256, prepared.document_sha256["original"])
    if first is not None and first != current:
        raise _CohortRefused("original_mismatch")
    return current


def _comparison_digest(task: RunGroupTask) -> str | None:
    """What a launch's candidates render under, or None for an invalid capture."""
    snapshot = task.review_snapshot or {}
    try:
        contract = EffectiveHumanReview.model_validate(snapshot.get("contract"))
    except ValueError:
        return None
    if contract.digest() != snapshot.get("digest"):
        return None
    return contract.comparison_digest()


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
    contract_task: RunGroupTask,
    rows: list[_InventoryRow],
    trials: list[Trial],
    storage: ObjectStorage,
    *,
    revisions: dict[UUID, str],
    original_storage: ObjectStorage | None,
    lane_output_storage: LaneOutputStorage | None,
    secrets: SecretStore | None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], bool]:
    """Render every finished slot, returning its samples, coverage and whether any
    output is still being published."""
    snapshot = contract_task.review_snapshot
    assert snapshot is not None
    contract = EffectiveHumanReview.model_validate(snapshot["contract"])
    if contract.digest() != snapshot["digest"]:
        raise _CohortRefused("invalid_contract")
    eligible: list[dict[str, Any]] = []
    coverage: list[dict[str, Any]] = []
    waiting = False
    settings = contract.comparison_digest()
    originals: dict[str, tuple[str, str]] = {}
    receipt_counts = {
        job_id: count
        for job_id, count in await session.execute(
            sa.select(Job.job_id, Job.n_total_trials).where(
                Job.job_id.in_({row.job.job_id for row in rows})
            )
        )
    }
    for row in rows:
        entry: dict[str, Any] = {
            "slot_id": str(row.slot.slot_id),
            "state": "unavailable",
        }
        coverage.append(entry)
        executed = _executed_digest(row.task)
        # Every version compares, each run checked against its own launch's task; a
        # launch under other settings, or of a draft revision since replaced, stays out.
        if (
            _comparison_digest(row.task) != settings
            or executed != revisions[row.task.task_id]
        ):
            entry["reason"] = "contract_changed"
            continue
        candidate = await _match_slot(
            session,
            principal,
            row.slot,
            row.current_execution,
            row.job,
            row.target,
            trials,
            receipt_counts.get(row.job.job_id, 0),
            executed,
            secrets,
        )
        if isinstance(candidate, _UnavailableSlot):
            entry["reason"] = candidate.reason
            waiting = waiting or candidate.reason in _WAITING_ARTIFACT_CODES
            continue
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
        originals[executed] = _check_cohort_original(prepared, originals.get(executed))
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
    return eligible, coverage, waiting


@dataclass(frozen=True)
class HumanReviewPreparationReceipt:
    """Internal preparation proof of the scope, family, owners and routes settled."""

    read: HumanReviewRead
    scope_key: str
    family: TaskFamily
    covered_owners: frozenset[tuple[UUID, UUID]]
    inventory_digest: str
    owner_deployments: Mapping[tuple[UUID, UUID], frozenset[str]]
    routes: frozenset[ReviewRoute] = frozenset()


async def _render_routes(
    session: AsyncSession, rows: list[_InventoryRow]
) -> frozenset[ReviewRoute]:
    """Keep the exact slots rendered plus all launch and retained predecessor routes."""
    current = frozenset(
        ReviewRoute(
            (row.group.group_id, row.task.task_id),
            row.job.job_id,
            row.job.deployment,
            row.job.review_route_token,
            row.slot.slot_id,
            row.current_execution.attempt_number,
            True,
        )
        for row in rows
    )
    routes = await review_routes(session, {r.owner for r in current})
    if current != frozenset(r for r in routes if r.current):
        raise HumanReviewConflict("execution membership changed during preparation")
    return routes


async def fence_preparation(
    session: AsyncSession,
    group_id: UUID,
    task_id: UUID,
    receipt: HumanReviewPreparationReceipt,
) -> None:
    """Hold source rows through commit and verify fresh inventory."""
    await lock_review_routes(session, receipt.routes, receipt.family)
    group = await session.get(RunGroup, group_id, populate_existing=True)
    task = await session.get(Task, task_id, populate_existing=True)
    if group is None or task is None or (task.org, task.name) != receipt.family:
        raise HumanReviewConflict("review group or family changed")
    scope, _, rows, identity = await _inventory(session, group, task_id)
    if (
        scope.key != receipt.scope_key
        or identity != receipt.inventory_digest
        or await _render_routes(session, rows) != receipt.routes
    ):
        raise HumanReviewConflict("execution membership changed during preparation")


def _inventory_evidence(
    rows: list[_InventoryRow],
) -> tuple[
    frozenset[tuple[UUID, UUID]],
    Mapping[tuple[UUID, UUID], frozenset[str]],
]:
    """Collect covered (group, task) owners and each owner's job deployments."""
    by_owner: dict[tuple[UUID, UUID], set[str]] = {}
    for row in rows:
        by_owner.setdefault((row.group.group_id, row.task.task_id), set()).add(
            row.job.deployment
        )
    owner_deployments = MappingProxyType(
        {owner: frozenset(deps) for owner, deps in by_owner.items()}
    )
    return frozenset(owner_deployments), owner_deployments


def _build_receipt(
    read: HumanReviewRead,
    scope: _Scope,
    family: TaskFamily,
    covered_owners: frozenset[tuple[UUID, UUID]],
    identity: str,
    owner_deployments: Mapping[tuple[UUID, UUID], frozenset[str]],
    routes: frozenset[ReviewRoute],
) -> HumanReviewPreparationReceipt:
    """Bundle the public read with the verified scope, family and owner evidence."""
    # A retained predecessor can owe a retry on another deployment.
    deployments = dict(owner_deployments)
    for route in routes:
        if route.owner in covered_owners:
            deployments[route.owner] |= frozenset({route.deployment})
    return HumanReviewPreparationReceipt(
        read=read,
        scope_key=scope.key,
        family=family,
        covered_owners=covered_owners,
        inventory_digest=identity,
        owner_deployments=MappingProxyType(deployments),
        routes=routes,
    )


@dataclass(frozen=True)
class _Prepared:
    """One preparation's outcome, recorded only if its inventory has not moved."""

    identity: str
    state: str
    eligible: list[dict[str, Any]]
    coverage: list[dict[str, Any]]
    waiting: bool
    intended: int
    covered_owners: frozenset[tuple[UUID, UUID]] = frozenset()
    owner_deployments: Mapping[tuple[UUID, UUID], frozenset[str]] = field(
        default_factory=lambda: MappingProxyType({})
    )
    routes: frozenset[ReviewRoute] = frozenset()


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
) -> HumanReviewPreparationReceipt:
    """Render the scope's finished runs outside locks, then record what changed."""
    group, _ = await _authorize(session, principal, group_id, task_id, write=True)
    family = await _task_family(session, task_id)
    scope, contract_task, rows, identity = await _inventory(session, group, task_id)
    covered_owners, owner_deployments = _inventory_evidence(rows)
    routes = await _render_routes(session, rows)
    latest = await _collection(session, scope, family)
    if not rows or _unchanged(latest, identity):
        await _lock_scope(session, scope, family, principal)
        if rows and not _unchanged(await _collection(session, scope, family), identity):
            raise HumanReviewConflict("review changed during preparation")
        read = await read_human_review(session, principal, group_id, task_id)
        return _build_receipt(
            read, scope, family, covered_owners, identity, owner_deployments, routes
        )
    final = [row for row in rows if _final(row)]
    trials = list(
        await session.scalars(
            sa.select(Trial)
            .where(Trial.job_id.in_({row.job.job_id for row in final}))
            .order_by(Trial.trial_id)
            .execution_options(populate_existing=True)
        )
    )
    # Each slot scans these trials for its own job; production's largest review covers
    # 4 runs of a task (2026-11-01), so a per-job index waits for a measured need.
    try:
        eligible, coverage, waiting = await _prepare_cohort(
            session,
            principal,
            contract_task,
            final,
            trials,
            storage,
            revisions=_newest_revisions(rows),
            original_storage=original_storage,
            lane_output_storage=lane_output_storage,
            secrets=secrets,
        )
    except _CohortRefused as refused:
        eligible, waiting = [], False
        coverage = [
            {
                "slot_id": str(row.slot.slot_id),
                "state": "unavailable",
                "reason": refused.reason,
            }
            for row in final
        ]
    running = len(rows) - len(final)
    coverage += [
        {"slot_id": str(row.slot.slot_id), "state": "running"}
        for row in rows
        if not _final(row)
    ]
    if len(eligible) >= 2:
        state = "ready"
    elif waiting:
        state = "waiting_for_artifacts"
    elif running:
        state = "collecting_runs"
    else:
        state = "insufficient_eligible_outputs"
    prepared = _Prepared(
        identity,
        state,
        eligible,
        coverage,
        waiting,
        _intended(rows),
        covered_owners,
        owner_deployments,
        routes,
    )
    return await _record_preparation(
        session, principal, group_id, task_id, scope, family, prepared
    )


def _round_fields(task: RunGroupTask, prepared: _Prepared) -> dict[str, Any]:
    """The columns a working round takes from the newest launch's contract."""
    snapshot = task.review_snapshot
    assert snapshot is not None
    return {
        "task_id": task.task_id,
        "renderer_policy_version": POLICY_VERSION,
        "state": prepared.state,
        "membership_digest": _membership(prepared.eligible),
        "contract_digest": snapshot["digest"],
        "contract_snapshot": snapshot,
        "task_digest": _executed_digest(task),
    }


def _moving_fields(prepared: _Prepared) -> dict[str, Any]:
    """The columns that still move on a ready round; its samples stay frozen."""
    return {
        "coverage": prepared.coverage,
        "inventory_digest": prepared.identity,
        "artifacts_pending": prepared.waiting,
        "intended_count": prepared.intended,
    }


def _new_round(
    scope: _Scope,
    family: TaskFamily,
    task: RunGroupTask,
    number: int,
    prepared: _Prepared,
) -> HumanReviewCollection:
    """Open round *number* of the comparison from the newest launch's contract."""
    return HumanReviewCollection(
        collection_id=uuid4(),
        custom_benchmark_id=scope.benchmark_id,
        owner_id=scope.owner_id,
        scope_key=scope.key,
        task_org=family[0],
        task_name=family[1],
        round_number=number,
        **_round_fields(task, prepared),
        **_moving_fields(prepared),
    )


def _unchanged(latest: HumanReviewCollection | None, identity: str) -> bool:
    """Nothing to prepare: same finished runs, and no output still being published."""
    # An output's files can land with no row changing, so a pending round re-reads them.
    return (
        latest is not None
        and latest.inventory_digest == identity
        and not latest.artifacts_pending
    )


def _membership(eligible: list[dict[str, Any]]) -> str:
    """Digest which runs' displays a round holds, independent of new sample ids."""
    return _digest(
        sorted(
            [str(member["trial_id"]), member["configuration_digest"]]
            + [member[f"{kind}_digest"] for kind in _DOCUMENTS]
            for member in eligible
        )
    )


async def _record_preparation(
    session: AsyncSession,
    principal: Principal,
    group_id: UUID,
    task_id: UUID,
    scope: _Scope,
    family: TaskFamily,
    prepared: _Prepared,
) -> HumanReviewPreparationReceipt:
    """Serialize on the scope's task, then record unless scope or inventory moved."""
    await session.close()
    group, _ = await _authorize(session, principal, group_id, task_id, write=True)
    await _lock_scope(session, scope, family, principal)
    latest = await _collection(session, scope, family)
    current_family = await _task_family(session, task_id)
    current_scope, contract_task, current_rows, identity = await _inventory(
        session, group, task_id
    )
    covered_owners, owner_deployments = _inventory_evidence(current_rows)
    if (
        current_scope != scope
        or current_family != family
        or identity != prepared.identity
        or covered_owners != prepared.covered_owners
        or owner_deployments != prepared.owner_deployments
    ):
        raise HumanReviewConflict(
            "execution membership changed during preparation; prepare again"
        )
    routes = await _render_routes(session, current_rows)
    if routes != prepared.routes:
        raise HumanReviewConflict("execution membership changed during preparation")
    if _unchanged(latest, identity):
        read = await read_human_review(session, principal, group_id, task_id)
        return _build_receipt(
            read, scope, family, covered_owners, identity, owner_deployments, routes
        )
    if latest is None:
        collection = _new_round(scope, family, contract_task, 1, prepared)
        session.add(collection)
    elif (
        latest.state == "ready"
        and prepared.state == "ready"
        and {member["trial_id"] for member in prepared.eligible}
        != {sample.trial_id for sample in await _samples(session, latest.collection_id)}
    ):
        latest.artifacts_pending = False
        latest.updated_at = datetime.now(UTC)
        collection = _new_round(
            scope, family, contract_task, latest.round_number + 1, prepared
        )
        session.add(collection)
    else:
        # A frozen round keeps its outputs; only its coverage and inventory move.
        collection = latest
        changes = _moving_fields(prepared)
        if latest.state != "ready":
            changes |= _round_fields(contract_task, prepared)
        if all(getattr(latest, key) == value for key, value in changes.items()):
            read = await read_human_review(session, principal, group_id, task_id)
            return _build_receipt(
                read, scope, family, covered_owners, identity, owner_deployments, routes
            )
        for key, value in changes.items():
            setattr(latest, key, value)
        latest.updated_at = datetime.now(UTC)
    await session.flush()
    if collection.state == "ready" and not await _samples(
        session, collection.collection_id
    ):
        session.add_all(
            HumanReviewSample(collection_id=collection.collection_id, **member)
            for member in prepared.eligible
        )
        await session.flush()
    await _touch_review_events(session, scope, family)
    read = await read_human_review(session, principal, group_id, task_id)
    return _build_receipt(
        read, scope, family, covered_owners, identity, owner_deployments, routes
    )


async def prepare_human_review_with_receipt(
    session: AsyncSession,
    principal: Principal,
    group_id: UUID,
    task_id: UUID,
    storage: ObjectStorage,
    *,
    original_storage: ObjectStorage | None = None,
    lane_output_storage: LaneOutputStorage | None = None,
    secrets: SecretStore | None = None,
) -> HumanReviewPreparationReceipt:
    """Freeze one comparison and return internal scope and owner proof."""
    try:
        receipt = await _prepare_human_review(
            session,
            principal,
            group_id,
            task_id,
            storage,
            original_storage=original_storage,
            lane_output_storage=lane_output_storage,
            secrets=secrets,
        )
        await fence_preparation(session, group_id, task_id, receipt)
        await session.commit()
        return receipt
    except BaseException:
        await session.rollback()
        raise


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
    return (
        await prepare_human_review_with_receipt(
            session,
            principal,
            group_id,
            task_id,
            storage,
            original_storage=original_storage,
            lane_output_storage=lane_output_storage,
            secrets=secrets,
        )
    ).read
