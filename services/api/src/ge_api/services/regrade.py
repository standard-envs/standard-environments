"""Shared eligibility policy for Harbor grader-only retries."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased
from tomlkit.exceptions import TOMLKitError

from ge_api.db.base import text_array, uuid_array
from ge_api.db.tables.gateway_routes import JobGatewayRoute
from ge_api.db.tables.harbor import Job, Trial
from ge_api.db.tables.jobs import JobSubmission, RunnerHandle
from ge_api.db.tables.tasks import Task
from ge_api.services.bundles import restored_package_digest
from ge_api.services.task_runtime import verifier_environment_mode
from ge_api.services.task_storage import TaskStorageUnreachable, task_storage_reachable
from ge_api.services.visibility import runnable_to, visible_to
from ge_cli_core.harbor.pin import running_harbor_commit
from ge_cli_core.models.model_shapes import (
    is_cheaperinference_judge_route,
    is_self_hosted_judge_route,
)
from ge_core.bundle import read_bundle_files, task_reference_digest
from ge_core.gcp_batch.handle import GcpBatchHandle
from ge_core.gcp_batch.manifest import BatchPhase
from ge_core.gcp_batch.start_sh import START_SH_KEY
from ge_core.harbor.attempt_outcome import (
    AGENT_ENVIRONMENT_ERROR,
    AttemptFailure,
    classify_agent_record,
    classify_step_failures,
    recorded_agent_failure,
)
from ge_core.harbor.batch_evidence import attested_agent_trial, load_phase_tree
from ge_core.harbor.error_policy import reward_counts
from ge_core.harbor.evidence import strip_reserved_fields
from ge_core.harbor.launcher_inputs import FrozenLauncherInputs
from ge_core.harbor.regrade_policy import (
    SOURCE_AGENT_OUTCOME_UNKNOWN,
    agent_outputs_recorded,
    harbor_regrade_refusal,
    recorded_regrade_refusal,
    source_agent_failure_refusal,
    source_agent_refusal,
    source_gateway_requests,
)
from ge_core.layer_manifest import LayerManifestError
from ge_core.ports.identity import Principal
from ge_core.ports.storage import ObjectStorage
from ge_core.retry_policy import REGRADE_ERROR
from ge_core.storage_stream import TooLarge
from ge_core.task_tree import NotFetched, StoredTreeCorrupt


class RegradeEligibilityUnavailable(RuntimeError):
    """Stored task eligibility could not be determined right now."""


def provenance_failure(provenance: Mapping[str, Any] | None) -> AttemptFailure | None:
    """Resolve a recorded source outcome, refusing invalid and unknown records."""
    if not isinstance(provenance, Mapping) or set(provenance) != {
        "outcome",
        "trial_id",
    }:
        return unknown_source_agent_failure()
    outcome = provenance.get("outcome")
    trial_id = provenance.get("trial_id")
    try:
        UUID(str(trial_id))
    except (TypeError, ValueError):
        return unknown_source_agent_failure()
    if outcome == "succeeded":
        return None
    if outcome == "failed":
        return AttemptFailure("agent", AGENT_ENVIRONMENT_ERROR, None, False)
    return unknown_source_agent_failure()


def has_provenance_decision(provenance: Mapping[str, Any] | None) -> bool:
    """Use existing source evidence for a well-formed unknown or absent record."""
    # Review: unknown follows the no-record path, including unattested Docker trials;
    # requiring attestation would withhold those existing regrades (#2472).
    if provenance is None:
        return False
    if (
        isinstance(provenance, Mapping)
        and set(provenance) == {"outcome", "trial_id"}
        and provenance.get("outcome") == "unknown"
    ):
        trial_id = provenance.get("trial_id")
        if trial_id is None:
            return False
        try:
            UUID(str(trial_id))
            return False
        except (ValueError, TypeError):
            pass
    return True


def proven_source_identity(
    job_id: UUID | None, provenance: Mapping[str, Any] | None
) -> tuple[UUID, UUID] | None:
    """Name the source trial bound by a successful provenance record."""
    if job_id is None or provenance is None or provenance_failure(provenance):
        return None
    return job_id, UUID(str(provenance["trial_id"]))


async def recorded_source_failures(
    session: AsyncSession,
    identities: Collection[tuple[UUID, UUID]],
    *,
    cleared: Collection[UUID] = (),
) -> dict[tuple[UUID, UUID], AttemptFailure]:
    """Read explicit failures on source trials or their linked Batch grader trials,
    except on the *cleared* trials, whose failures the rescore pass removes."""
    if not identities:
        return {}
    wanted = set(identities)
    wanted_strings = {
        (job_id, str(trial_id)): (job_id, trial_id) for job_id, trial_id in wanted
    }
    # Review: a CAS replacement runs no agent, so its grader's marker cannot disprove
    # verified source evidence; recheck the source's trial and linked grader instead.
    jobs = {job_id for job_id, _ in wanted}
    trials = {trial_id for _, trial_id in wanted}
    rows = await session.execute(
        sa.select(Trial.job_id, Trial.trial_id, Trial.harbor_payload).where(
            Trial.job_id == sa.any_(uuid_array(jobs)),
            sa.or_(
                Trial.trial_id == sa.any_(uuid_array(trials)),
                Trial.harbor_payload["config"]["source_trial"]["trial_id"].astext
                == sa.any_(text_array(str(trial_id) for trial_id in trials)),
            ),
            *([~(Trial.trial_id == sa.any_(uuid_array(cleared)))] if cleared else []),
        )
    )
    failures: dict[tuple[UUID, UUID], AttemptFailure] = {}
    for job_id, trial_id, payload in rows:
        if job_id is None or not (failure := recorded_agent_failure(payload)):
            continue
        candidates = {(job_id, trial_id)}
        config = payload.get("config")
        source = config.get("source_trial") if isinstance(config, Mapping) else None
        if isinstance(source, Mapping):
            linked = wanted_strings.get((job_id, str(source.get("trial_id"))))
            if linked is not None:
                candidates.add(linked)
        for identity in candidates & wanted:
            failures[identity] = failure
    return failures


def agent_phase_failure(payload: Mapping[str, Any]) -> AttemptFailure | None:
    """Defer reward-counting exceptions until the grader supplies evidence."""
    pending = False

    def without_countable_exception(record: Mapping[str, Any]) -> Mapping[str, Any]:
        """Remove an exception whose reward may count from the failure check."""
        nonlocal pending
        info = record.get("exception_info")
        kind = info.get("exception_type") if isinstance(info, Mapping) else None
        if isinstance(kind, str) and reward_counts(kind):
            pending = True
            return {**record, "exception_info": None}
        return record

    checked = dict(without_countable_exception(payload))
    steps = checked.get("step_results")
    if isinstance(steps, list):
        checked["step_results"] = [
            without_countable_exception(step) if isinstance(step, Mapping) else step
            for step in steps
        ]
    failure = classify_agent_record(checked) or classify_step_failures(checked)
    if failure is not None:
        # Review: retryability can help a new agent run; this retained answer failed.
        return failure
    if pending:
        return unknown_source_agent_failure()
    return source_agent_trial_failure([payload])


@dataclass(frozen=True, slots=True)
class PackageCopySpec:
    """Frozen inputs that reconstruct a `start_sh` job's disposable task copy."""

    valid: bool
    archive_digest: str | None = None
    task_ref_digest: str | None = None
    members_json: str | None = None
    task_id: UUID | None = None
    launcher_inputs_json: str | None = None

    def members(self) -> dict[str, dict[str, Any]]:
        """Decode the frozen member edits in their original key order."""
        if not self.members_json:
            return {}
        loaded = json.loads(self.members_json)
        return loaded if isinstance(loaded, dict) else {}


def source_package_copy(
    task_digest: str | None,
    archive_digest: str | None,
    config: Mapping[str, Any] | None,
    *,
    task_id: UUID | None = None,
) -> PackageCopySpec | None:
    """Return None for ordinary jobs, or a frozen package-copy spec for `start_sh`."""
    if not isinstance(config, Mapping) or config.get(START_SH_KEY) is None:
        return None
    chosen = config.get(START_SH_KEY)
    tasks = config.get("tasks")
    ref_digest = (
        task_reference_digest(tasks[0]["path"])
        if isinstance(tasks, list)
        and len(tasks) == 1
        and isinstance(tasks[0], Mapping)
        and isinstance(tasks[0].get("path"), str)
        else None
    )
    if (
        not isinstance(chosen, Mapping)
        or task_digest is None
        or not isinstance(archive_digest, str)
        or not archive_digest
        or ref_digest != archive_digest
    ):
        return PackageCopySpec(False, archive_digest, ref_digest)
    raw_members = chosen.get("members")
    if raw_members is None:
        raw_members = {}
    if not isinstance(raw_members, Mapping) or any(
        not isinstance(member, str)
        or not isinstance(fields, Mapping)
        or any(not isinstance(field, str) for field in fields)
        for member, fields in raw_members.items()
    ):
        return PackageCopySpec(False, archive_digest, ref_digest)
    try:
        # Preserve insertion/JSONB key order: `tomlkit` appends new keys in order.
        encoded = json.dumps(
            raw_members, sort_keys=False, allow_nan=False, separators=(",", ":")
        )
        if "launcher_inputs" not in chosen:
            return PackageCopySpec(True, archive_digest, ref_digest, encoded)
        native = json.dumps(
            chosen["launcher_inputs"], allow_nan=False, separators=(",", ":")
        )
    except (TypeError, ValueError, RecursionError):
        return PackageCopySpec(False, archive_digest, ref_digest)
    return PackageCopySpec(True, archive_digest, ref_digest, encoded, task_id, native)


type _DigestKey = tuple[asyncio.AbstractEventLoop, int, str, PackageCopySpec]
type PackageDigests = dict[_DigestKey, str | None]
_inflight_package_digests: dict[_DigestKey, asyncio.Task[str | None]] = {}


async def expected_source_task_digest(
    task_digest: str | None,
    package_copy: PackageCopySpec | None,
    storage: ObjectStorage | None,
    *,
    package_digests: PackageDigests | None = None,
) -> str | None:
    """Expected agent lock digest: published for ordinary runs,
    or rebuilt from the pinned archive for `start_sh`."""
    if package_copy is None:
        return task_digest
    if (
        task_digest is None
        or storage is None
        or not package_copy.valid
        or package_copy.archive_digest is None
    ):
        return None
    key = (asyncio.get_running_loop(), id(storage), task_digest, package_copy)
    if package_digests is not None and key in package_digests:
        return package_digests[key]
    task = _inflight_package_digests.get(key)
    try:
        with task_storage_reachable(storage):
            if task is None or task.done():
                native = None
                if package_copy.launcher_inputs_json is not None:
                    native = FrozenLauncherInputs.model_validate_json(
                        package_copy.launcher_inputs_json
                    )
                    if (
                        native.task_id != package_copy.task_id
                        or native.declaration.task_id != package_copy.task_id
                        or native.declaration.archive_digest
                        != package_copy.archive_digest
                    ):
                        return None
                task = asyncio.create_task(
                    restored_package_digest(
                        storage,
                        package_copy.archive_digest,
                        expected_stored_digest=task_digest,
                        members=package_copy.members(),
                        launcher_inputs=native,
                    )
                )
                _inflight_package_digests[key] = task

                def forget(finished: asyncio.Task[str | None]) -> None:
                    """Release the rebuild even if every waiter has left."""
                    if _inflight_package_digests.get(key) is finished:
                        del _inflight_package_digests[key]
                    if not finished.cancelled():
                        finished.exception()

                task.add_done_callback(forget)
            digest = await asyncio.shield(task)
    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        RecursionError,
        NotFetched,
        StoredTreeCorrupt,
        LayerManifestError,
        TooLarge,
        TOMLKitError,
    ):
        digest = None
    if package_digests is not None:
        package_digests[key] = digest
    return digest


async def source_agent_provenance(
    session: AsyncSession, source: JobSubmission, storage: ObjectStorage | None
) -> dict[str, Any] | None:
    """Classify an original source once; copy a replacement's existing record."""
    # Review: both evidence paths classify one source into the same record;
    # the repository has no method-length rule requiring an extraction.
    if source.source_agent_job_id is not None or source.retry_of_trial_id is not None:
        return source.source_agent_provenance
    trials = list(
        await session.scalars(sa.select(Trial).where(Trial.job_id == source.job_id))
    )
    if len(trials) == 1:
        trial = trials[0]
        payload = trial.harbor_payload
        # Review: platform Docker cannot write host-attestation files (#2472);
        # its trials use the unknown path. Batch in-place tests cover this branch.
        if payload.get("_ge_evidence_authority") in {"host_attested", "batch_attested"}:
            counts = await source_job_trial_counts(session, [source.job_id])
            failure = source_agent_trial_failure(
                [payload],
                gateway_requests=source_agent_requests(
                    payload, counts.get(source.job_id)
                ),
            )
            outcome = (
                "succeeded"
                if failure is None
                else (
                    "unknown"
                    if failure.code == SOURCE_AGENT_OUTCOME_UNKNOWN
                    else "failed"
                )
            )
            return {"outcome": outcome, "trial_id": str(trial.trial_id)}
        return {"outcome": "unknown", "trial_id": str(trial.trial_id)}
    if trials or storage is None or source.environment != "gcpbatch":
        return {"outcome": "unknown", "trial_id": None}
    handle_row = await session.get(RunnerHandle, source.job_id)
    task = (
        await session.get(Task, source.task_id) if source.task_id is not None else None
    )
    return await retained_agent_provenance(
        source.job_id,
        source.retained_output_ref,
        (handle_row.provider, handle_row.handle) if handle_row is not None else None,
        task.digest if task is not None else None,
        storage,
        package_copy=source_package_copy(
            task.digest if task is not None else None,
            task.archive_digest if task is not None else None,
            source.harbor_job_config,
            task_id=source.task_id,
        ),
    )


async def retained_agent_provenance(
    job_id: UUID,
    ref: str | None,
    handle_row: tuple[str, str] | None,
    task_digest: str | None,
    storage: ObjectStorage,
    *,
    package_copy: PackageCopySpec | None = None,
    package_digests: PackageDigests | None = None,
) -> dict[str, Any]:
    """Classify a no-Trial Batch source's agent phase from storage alone, so a caller
    can read its rows, end the transaction, then wait on the tree."""
    if handle_row is None or handle_row[0] != "gcpbatch" or task_digest is None:
        return {"outcome": "unknown", "trial_id": None}
    try:
        handle = GcpBatchHandle.model_validate_json(handle_row[1])
        ref = ref or ""
        digest, _, owner = ref.removeprefix("cas:").rpartition(":")
        if (
            not ref.startswith("cas:")
            or owner != str(job_id)
            or handle.agent.output_digest != digest
        ):
            return {"outcome": "unknown", "trial_id": None}
        expected_digest = await expected_source_task_digest(
            task_digest, package_copy, storage, package_digests=package_digests
        )
        if expected_digest is None:
            return {"outcome": "unknown", "trial_id": None}
        with task_storage_reachable(storage):
            tree = await load_phase_tree(
                job_id, [(BatchPhase.AGENT, storage, digest)], handle_row[1]
            )
            result = await asyncio.to_thread(
                attested_agent_trial, tree.root / str(job_id), job_id, expected_digest
            )
        if result is None:
            return {"outcome": "unknown", "trial_id": None}
        trial_id, raw = result
        sanitized = strip_reserved_fields(raw)
        if not isinstance(sanitized, Mapping):
            return {"outcome": "unknown", "trial_id": str(trial_id)}
        failure = agent_phase_failure(sanitized)
        outcome = (
            "succeeded"
            if failure is None
            else (
                "unknown" if failure.code == SOURCE_AGENT_OUTCOME_UNKNOWN else "failed"
            )
        )
        return {"outcome": outcome, "trial_id": str(trial_id)}
    except (
        OSError,
        ValueError,
        TypeError,
        RecursionError,
        NotFetched,
        StoredTreeCorrupt,
    ):
        return {"outcome": "unknown", "trial_id": None}


async def source_agent_trial_payloads(
    session: AsyncSession, job_ids: Collection[UUID]
) -> dict[UUID, list[Mapping[str, Any]]]:
    """Read source-trial evidence once per source job, including ambiguity."""
    if not job_ids:
        return {}
    records: dict[UUID, list[Mapping[str, Any]]] = {}
    rows = await session.execute(
        sa.select(Trial.job_id, Trial.harbor_payload).where(
            Trial.job_id == sa.any_(uuid_array(job_ids))
        )
    )
    for job_id, payload in rows:
        if job_id is not None:
            records.setdefault(job_id, []).append(payload)
    return records


# A quarantined trial's savepoint rolls its row back, so the count is admitted trials;
# a job whose judge shares the agent's gateway is left out of the count.
async def source_job_trial_counts(
    session: AsyncSession, job_ids: Collection[UUID]
) -> dict[UUID, int]:
    """How many admitted trials each of *job_ids* has, in one batched query."""
    if not job_ids:
        return {}
    rows = await session.execute(
        sa.select(Trial.job_id, sa.func.count())
        .where(Trial.job_id == sa.any_(uuid_array(job_ids)))
        .group_by(Trial.job_id)
    )
    counts = {job_id: int(count) for job_id, count in rows if job_id is not None}
    planned = {
        job_id: int(total)
        for job_id, total in await session.execute(
            sa.select(Job.job_id, Job.n_total_trials).where(
                Job.job_id == sa.any_(uuid_array(job_ids))
            )
        )
        if job_id is not None
    }
    routes = await session.execute(
        sa.select(JobGatewayRoute.job_id, JobGatewayRoute.judge_model).where(
            JobGatewayRoute.job_id == sa.any_(uuid_array(job_ids))
        )
    )
    shared = {
        job_id
        for job_id, judge_model in routes
        if isinstance(judge_model, str) and _judge_shares_the_agent_gateway(judge_model)
    }
    return {
        job_id: count
        for job_id, count in counts.items()
        if job_id not in shared and planned.get(job_id) in (None, 1)
    }


def _judge_shares_the_agent_gateway(judge_model: str) -> bool:
    """A stored judge alias on the agent's own gateway; the stored shape drops litellm's
    `openai/` wrapper, so both are matched."""
    return any(
        is_self_hosted_judge_route(value) or is_cheaperinference_judge_route(value)
        for value in (judge_model, f"openai/{judge_model}")
    )


def source_agent_requests(
    payload: Mapping[str, Any], trial_count: int | None
) -> int | None:
    """The source's answered gateway calls, only when its job ran exactly one trial:
    a multi-trial job's calls are shared and prove nothing about one trial."""
    return source_gateway_requests(payload) if trial_count == 1 else None


def source_agent_trial_refusal(
    payloads: Sequence[Mapping[str, Any]], gateway_requests: int | None = None
) -> str | None:
    """Refuse an unknown, ambiguous or failed source agent before regrading; the caller
    supplies *gateway_requests* only from a validated one-trial count."""
    return source_agent_failure_refusal(
        source_agent_trial_failure(payloads, gateway_requests=gateway_requests)
    )


def source_agent_trial_failure(
    payloads: Sequence[Mapping[str, Any]],
    *,
    gateway_requests: int | None = None,
    agent_record: Mapping[str, Any] | None = None,
    require_output: bool = True,
) -> AttemptFailure | None:
    """Resolve a source failure, allowing ingest's retained record as fallback; the
    caller supplies *gateway_requests* only when the source job ran one trial."""
    if len(payloads) == 1:
        payload = payloads[0]
        if failure := recorded_agent_failure(payload):
            return failure
        if not source_agent_refusal(payload, gateway_requests) and (
            not require_output or agent_outputs_recorded(payload)
        ):
            return None
    elif agent_record is not None and agent_outputs_recorded(agent_record):
        return None
    return unknown_source_agent_failure()


def unknown_source_agent_failure() -> AttemptFailure:
    """The withheld grade's failure when its source outcome is unavailable."""
    return AttemptFailure(
        "agent",
        SOURCE_AGENT_OUTCOME_UNKNOWN,
        "retained source agent outcome is unavailable; grade withheld",
        False,
    )


@dataclass(frozen=True, slots=True)
class RegradeRoot:
    """A lineage root and the outcome of its retained source agent."""

    trial: Trial
    source_agent_job_id: UUID | None
    source_failure: AttemptFailure | None = None
    cyclic: bool = False
    trial_count: int | None = None  # its job's `source_job_trial_counts`, when checked
    source_trial_count: int | None = None  # its source agent job's, when checked
    #: The agent failures recorded on the trials strictly between the start and this
    #: root, the nearest first; a trial that recorded none adds nothing.
    # Review finding shown invalid: this holds failure fields (a few short strings),
    # never a row or payload, and claims no measured memory saving.
    between: tuple[AttemptFailure, ...] = ()
    #: `source_failure` was read from the root's own trial, because its source passed.
    own_failure: bool = False

    @property
    def whole(self) -> AttemptFailure | None:
        """The failure the lineage stores: its source agent's, else the root's own."""
        return self.source_failure or recorded_agent_failure(
            self.trial.harbor_payload or {}
        )

    @property
    def whole_is_own(self) -> bool:
        """The root's own run made `whole`: it ran the agent or its source passed."""
        return (
            self.source_agent_job_id is None
            or self.own_failure
            or self.source_failure is None
        )


async def resolve_regrade_roots(
    session: AsyncSession,
    trials: Sequence[Trial],
    *,
    check_source: bool = True,
    agent_records: Mapping[UUID, Mapping[str, Any]] | None = None,
) -> dict[UUID, RegradeRoot]:
    """Walk lineages in batches and check any source-only root's agent."""
    frontier = {trial.trial_id: trial for trial in trials}
    seen = {trial_id: {trial_id} for trial_id in frontier}
    passed: dict[UUID, list[AttemptFailure]] = {trial_id: [] for trial_id in frontier}
    resolved: dict[UUID, RegradeRoot] = {}
    while frontier:
        job_ids = {
            trial.job_id for trial in frontier.values() if trial.job_id is not None
        }
        jobs = (
            {
                job.job_id: job
                for job in await session.scalars(
                    sa.select(JobSubmission).where(
                        JobSubmission.job_id == sa.any_(uuid_array(job_ids))
                    )
                )
            }
            if job_ids
            else {}
        )
        parent_ids = {
            job.retry_of_trial_id
            for job in jobs.values()
            if job.retry_of_trial_id is not None
        }
        parents = (
            {
                trial.trial_id: trial
                for trial in await session.scalars(
                    sa.select(Trial).where(
                        Trial.trial_id == sa.any_(uuid_array(parent_ids))
                    )
                )
            }
            if parent_ids
            else {}
        )
        next_frontier: dict[UUID, Trial] = {}
        for start_id, trial in frontier.items():
            job = jobs.get(trial.job_id) if trial.job_id is not None else None
            parent_id = job.retry_of_trial_id if job is not None else None
            source_id = job.source_agent_job_id if job is not None else None
            if parent_id is None or (
                parent_id == trial.trial_id and source_id is not None
            ):
                resolved[start_id] = RegradeRoot(
                    trial, source_id, between=tuple(passed[start_id])
                )
            elif parent_id in seen[start_id]:
                resolved[start_id] = RegradeRoot(
                    trial, source_id, cyclic=True, between=tuple(passed[start_id])
                )
            elif parent_id not in parents:
                resolved[start_id] = RegradeRoot(
                    trial, source_id, between=tuple(passed[start_id])
                )
            else:
                seen[start_id].add(parent_id)
                if trial.trial_id != start_id and (
                    own := recorded_agent_failure(trial.harbor_payload or {})
                ):
                    passed[start_id].append(own)
                next_frontier[start_id] = parents[parent_id]
        frontier = next_frontier
    if check_source:
        source_ids = {
            root.source_agent_job_id
            for root in resolved.values()
            if root.source_agent_job_id is not None and not root.cyclic
        }
        payloads = await source_agent_trial_payloads(session, source_ids)
        root_job_ids = {
            root.trial.job_id
            for root in resolved.values()
            if root.source_agent_job_id is not None
            and not root.cyclic
            and root.trial.job_id is not None
        }
        root_jobs = (
            {
                job.job_id: job
                for job in await session.scalars(
                    sa.select(JobSubmission).where(
                        JobSubmission.job_id == sa.any_(uuid_array(root_job_ids))
                    )
                )
            }
            if root_job_ids
            else {}
        )
        identities = {
            identity
            for root in resolved.values()
            if not root.cyclic
            and root.trial.job_id is not None
            and (job := root_jobs.get(root.trial.job_id)) is not None
            and (
                identity := proven_source_identity(
                    root.source_agent_job_id, job.source_agent_provenance
                )
            )
            is not None
        }
        source_failures = await recorded_source_failures(session, identities)
        root_counts = await source_job_trial_counts(
            session,
            {
                job_id
                for root in resolved.values()
                if not root.cyclic
                for job_id in (root.trial.job_id, root.source_agent_job_id)
                if job_id is not None
            },
        )
        for start_id, root in resolved.items():
            root_requests = source_agent_requests(
                root.trial.harbor_payload,
                root_counts.get(root.trial.job_id)
                if root.trial.job_id is not None
                else None,
            )
            if root.source_agent_job_id is None and not root.cyclic:
                failure = source_agent_trial_failure(
                    [root.trial.harbor_payload],
                    gateway_requests=root_requests,
                    require_output=False,
                )
                if failure is not None:
                    resolved[start_id] = replace(
                        root, source_agent_job_id=None, source_failure=failure
                    )
                continue
            if root.source_agent_job_id is not None and not root.cyclic:
                root_job = (
                    root_jobs.get(root.trial.job_id)
                    if root.trial.job_id is not None
                    else None
                )
                provenance = (
                    root_job.source_agent_provenance if root_job is not None else None
                )
                if has_provenance_decision(provenance):
                    identity = proven_source_identity(
                        root.source_agent_job_id, provenance
                    )
                    resolved[start_id] = replace(
                        root,
                        source_failure=provenance_failure(provenance)
                        or (source_failures.get(identity) if identity else None),
                    )
                    continue
                record = (
                    agent_records.get(start_id) if agent_records is not None else None
                )
                source_payloads = payloads.get(root.source_agent_job_id, [])
                failure = source_agent_trial_failure(
                    source_payloads,
                    gateway_requests=source_agent_requests(
                        source_payloads[0],
                        root_counts.get(root.source_agent_job_id),
                    )
                    if len(source_payloads) == 1
                    else None,
                    agent_record=record,
                )
                # This runs only after the source passes, so it can add a failure
                # from the retained trial but cannot clear a source failure.
                from_root = failure is None
                if from_root:
                    failure = source_agent_trial_failure(
                        [root.trial.harbor_payload],
                        gateway_requests=root_requests,
                        require_output=False,
                    )
                resolved[start_id] = replace(
                    root, source_failure=failure, own_failure=from_root
                )
        # Each root keeps the count read above, so a caller reads no count of its own.
        resolved = {
            start_id: replace(
                root,
                trial_count=root_counts.get(root.trial.job_id)
                if root.trial.job_id is not None
                else None,
                # Review finding shown invalid (source count untested): a source-only
                # regrade's walk stops at its own trial, whose job names the source, so
                # the regrade evidence count reads this field; set to None, the source
                # job's count drops (STA-107 deleted the test that caught it).
                source_trial_count=root_counts.get(root.source_agent_job_id)
                if root.source_agent_job_id is not None
                else None,
            )
            for start_id, root in resolved.items()
        }
    return resolved


def config_regrade_reasons(config: Mapping[str, Any]) -> list[str]:
    """Why Harbor cannot regrade a task whose parsed task.toml is *config*."""
    return regrade_reasons(
        has_explicit_steps=bool(config.get("steps")),
        verifier_environment_mode=verifier_environment_mode(config),
    )


def regrade_reasons(
    *, has_explicit_steps: bool, verifier_environment_mode: str | None
) -> list[str]:
    """Why a gcpbatch launch grades this task in place instead of in a grader phase;
    grading retries use Harbor's own rule (`stored_task_regrade_reasons`)."""
    reasons: list[str] = []
    if has_explicit_steps:
        reasons.append("task has [[steps]]; a launch grades each step in place")
    if verifier_environment_mode != "separate":
        reasons.append(
            "task verifier resolves to shared mode; the grader phase needs "
            '[verifier] environment_mode = "separate" so it can grade from '
            "recorded artifacts"
        )
    return reasons


async def stored_task_toml(task: Task, *, storage: ObjectStorage) -> str | None:
    """The immutable task's task.toml text, or None when it has no bundle or none;
    an unreadable bundle raises, an outage as `TaskStorageUnreachable`."""
    if task.archive_digest is None:
        return None
    try:
        with task_storage_reachable(storage):
            files = await read_bundle_files(storage, task.archive_digest, ["task.toml"])
        raw = files.get("task.toml")
        return raw.decode("utf-8") if raw is not None else None
    except TaskStorageUnreachable:
        # An outage, not an ineligible task: a submit answers 503 to retry.
        raise
    except Exception as exc:
        raise RegradeEligibilityUnavailable(
            "stored task regrade eligibility is unavailable"
        ) from exc


async def regrade_refusals(
    session: AsyncSession, trial_ids: Collection[UUID]
) -> dict[UUID, list[Trial]]:
    """Each of *trial_ids*' regrades whose trial recorded Harbor's RegradeError, by the
    trial they regraded: the refused record is that trial's, not the regrade's."""
    refusals: dict[UUID, list[Trial]] = {}
    if not trial_ids:
        return refusals
    rows = await session.execute(
        sa.select(JobSubmission.retry_of_trial_id, Trial)
        .join(Trial, Trial.job_id == JobSubmission.job_id)
        .where(
            JobSubmission.retry_of_trial_id == sa.any_(uuid_array(trial_ids)),
            # Review (2026-10-27): Harbor writes RegradeError only to the trial's own
            # exception_info, multi-step included (trial/regrade.py at the pinned
            # commit), never to a step; production holds 44 top-level and 0 step ones.
            Trial.exception_type == REGRADE_ERROR,
        )
    )
    for regraded, refused in rows.tuples():
        assert regraded is not None
        refusals.setdefault(regraded, []).append(refused)
    return refusals


def recorded_version_refusal(
    task_id: UUID | None, trial: Trial, regrades: Sequence[Trial] = ()
) -> str | None:
    """Harbor's recorded refusal of *trial*'s record for version *task_id*, by its own
    grading or one of *regrades*; another version or another Harbor decides anew."""
    running = running_harbor_commit()
    for graded in (trial, *regrades):
        refusal = recorded_regrade_refusal(graded.harbor_payload, running)
        if refusal is not None and graded.task_id == task_id:
            return refusal
    return None


#: The press's per-version reason for a task whose bundle was never stored or is gone.
NO_STORED_BUNDLE = "task has no stored bundle"


async def task_toml_regrade_reasons(
    task: Task,
    task_toml: str | None,
    trial: Trial | None = None,
    regrades: Sequence[Trial] = (),
) -> list[str]:
    """Harbor's regrade rule for *task*'s stored task.toml, over *trial*'s record when
    given, which Harbor's recorded refusals bind per version; checked in a thread."""
    if task.archive_digest is None:
        return [NO_STORED_BUNDLE]
    if task_toml is None:
        return ["task bundle has no task.toml"]
    if trial is None:
        refusal = await asyncio.to_thread(harbor_regrade_refusal, task_toml)
        return [refusal] if refusal is not None else []
    recorded = trial.harbor_payload
    version = recorded_version_refusal(task.task_id, trial, regrades)
    reasons = [
        await asyncio.to_thread(harbor_regrade_refusal, task_toml, recorded),
        version,
    ]
    return [reason for reason in reasons if reason is not None]


async def stored_task_regrade_reasons(
    task: Task,
    *,
    storage: ObjectStorage,
    trial: Trial | None = None,
    regrades: Sequence[Trial] = (),
) -> list[str]:
    """Read the immutable task's task.toml and apply Harbor's regrade rule to *trial*'s
    record when given."""
    return await task_toml_regrade_reasons(
        task, await stored_task_toml(task, storage=storage), trial, regrades
    )


def task_regrade_refusal_reason(reasons: list[str]) -> str | None:
    """Render one stable refusal shared by projections and mutations."""
    return "task cannot be regraded: " + "; ".join(reasons) if reasons else None


@dataclass(frozen=True, slots=True)
class RegradeTaskChoice:
    """One version of a trial's task a grading retry may target, and why not."""

    task: Task
    refusal: str | None


async def regrade_task_choices(
    session: AsyncSession,
    trial: Trial,
    *,
    principal: Principal,
    storage: ObjectStorage,
    before_io: Callable[[], Awaitable[None]] | None = None,
) -> list[RegradeTaskChoice]:
    """Every version of the trial's task the principal can see, newest first, each with
    Harbor's reason it cannot be regraded; *before_io* runs before the bundle reads."""
    if trial.task_id is None:
        return []
    own = await session.get(Task, trial.task_id)
    if own is None:
        return []
    # Review (PR 958): no LIMIT or cache. Caps need a measured reason and in-memory
    # caches are not used here; versions are uploaded by hand, a handful per task.
    versions = list(
        await session.scalars(
            sa.select(Task)
            .where(Task.org == own.org, Task.name == own.name, visible_to(principal))
            .order_by(Task.version.desc())
        )
    )
    # Read before the bundle reads, which do not share the request session.
    regrades = (await regrade_refusals(session, [trial.trial_id])).get(
        trial.trial_id, []
    )
    if before_io is not None:
        await before_io()
    slots = asyncio.Semaphore(4)

    async def inspect(task: Task) -> RegradeTaskChoice:
        """Read immutable bundles concurrently without sharing the request session."""
        try:
            async with slots:
                reasons = await stored_task_regrade_reasons(
                    task, storage=storage, trial=trial, regrades=regrades
                )
        except RegradeEligibilityUnavailable:
            # The trial's own version answers as before; an unreadable sibling is
            # listed as such so the others still answer (review, PR regrade).
            if task.task_id == trial.task_id:
                raise
            reasons = ["eligibility is temporarily unavailable"]
        return RegradeTaskChoice(task, task_regrade_refusal_reason(reasons))

    tasks = [asyncio.create_task(inspect(task)) for task in versions]
    try:
        return await asyncio.gather(*tasks)
    finally:
        for pending in tasks:
            pending.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def latest_runnable_versions(
    session: AsyncSession, task_ids: Collection[UUID], principal: Principal
) -> dict[UUID, Task]:
    """The newest version of each given task's lineage the principal may run; a View
    grant reads a version but cannot run it, so that author's verifier stays out."""
    if not task_ids:
        return {}
    given = aliased(Task)
    rows = await session.execute(
        sa.select(given.task_id, Task)
        .join(Task, sa.and_(Task.org == given.org, Task.name == given.name))
        .where(given.task_id == sa.any_(uuid_array(task_ids)), runnable_to(principal))
        .order_by(given.task_id, Task.version.desc())
        .distinct(given.task_id)
    )
    return {task_id: task for task_id, task in rows.tuples()}


async def latest_task_versions(
    session: AsyncSession, tasks: Iterable[Task], principal: Principal
) -> dict[tuple[str, str], int]:
    """The newest version of each task the principal may run, by org and name."""
    # Review finding shown invalid: every caller passes stored rows (round completion
    # reads its tasks by joining `Trial.task_id`), and the View-grant rule is stated
    # once, on `latest_runnable_versions`.
    newest = await latest_runnable_versions(
        session, {task.task_id for task in tasks}, principal
    )
    return {(task.org, task.name): task.version for task in newest.values()}


async def latest_regrade_choice(
    session: AsyncSession, choices: Sequence[RegradeTaskChoice], principal: Principal
) -> RegradeTaskChoice | None:
    """The version a counted regrade grades against: the newest the principal may run,
    whose refusal stops the regrade, since it never falls back to an older version."""
    if not choices:
        return None
    task = choices[0].task
    # Review finding shown invalid: an admin may run any version, but only a task's
    # first author or an org member adds one, so a successor is by the author whose
    # verifier that admin already ran. Production has no family with two contributors
    # and no private version above a public one.
    newest = await latest_task_versions(session, [task], principal)
    version = newest.get((task.org, task.name))
    return next((choice for choice in choices if choice.task.version == version), None)
