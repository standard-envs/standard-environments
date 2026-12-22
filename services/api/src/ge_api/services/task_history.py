"""Project historical Harbor output from a private upload or connected repository."""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass, replace
from pathlib import PurePosixPath
from typing import Any
from uuid import NAMESPACE_URL, UUID, uuid5

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import JobSubmission, Task, Trial, TrialOutcome
from ge_api.schemas import ImportedAttemptRead
from ge_api.services.cli_run_import import (
    _one_trial_job_payload,
    _set_one_trial_stats,
    _status,
    _submission,
)
from ge_api.services.evaluation_config import public_evaluation_configuration_digest
from ge_api.services.history_score import history_score
from ge_api.services.leaderboard_scoring import binary_pass_at_k
from ge_api.services.results import _TrialCandidate, _TrialEvidence, ingest_job_result
from ge_api.services.runs import HARBOR_RUN_KIND
from ge_cli_core.job_history import job_trials
from ge_cli_core.scrubber import scrub
from ge_core.bundle import task_reference
from ge_core.harbor.verifier_details import MAX_DETAILS_BYTES
from ge_core.layer_manifest import (
    CONTENT_TYPE,
    LayerEntry,
    digest_bytes,
    encode_layer_manifest,
)
from ge_core.models.market import CredentialSource
from ge_core.ports.identity import Principal
from ge_core.ports.storage import ObjectStorage


def _tree(entries: Sequence[LayerEntry], prefix: str) -> list[LayerEntry]:
    """Rebase regular files and reconstruct the canonical directory entries."""
    files = {
        e.path[len(prefix) :]: replace(e, path=e.path[len(prefix) :])
        for e in entries
        if e.digest and e.path.startswith(prefix)
    }
    for name in list(files):
        for parent in PurePosixPath(name).parents:
            if parent.parts:
                files.setdefault(str(parent), LayerEntry(str(parent), directory=True))
    return sorted(files.values(), key=lambda e: PurePosixPath(e.path))


def _object(value: Any) -> dict[str, Any]:
    """Optional JSON objects in older Harbor output may be null."""
    return value if isinstance(value, dict) else {}


def _identity(owner: str, task: Task, source: str) -> UUID:
    """Scope client-supplied identities to their owner and task family."""
    return uuid5(
        NAMESPACE_URL, json.dumps(["se/history", owner, task.org, task.name, source])
    )


@dataclass
class Attempt:
    """A trial projection and the content addresses of its original files."""

    payload: dict[str, Any]
    evidence: _TrialEvidence
    provenance: dict[str, Any]
    manifest: bytes


def _regrade_source(lock: dict[str, Any]) -> dict[str, Any]:
    """Only a regrade depends on a previously imported trial."""
    origin = _object(lock.get("source_trial"))
    return origin if origin.get("action") == "regrade" else {}


async def _document(storage: ObjectStorage, entry: LayerEntry | None) -> Any:
    """Verify each selected document against its listed digest."""
    if not entry or not entry.digest or entry.size is None:
        return None
    if entry.size > MAX_DETAILS_BYTES:
        raise ValueError("history metadata exceeds the Harbor details reader budget")
    raw = await storage.get_prefix(entry.digest, entry.size + 1)
    if len(raw) != entry.size or digest_bytes(raw) != entry.digest:
        raise ValueError("history document changed")
    return json.loads(raw)


async def read_attempt(
    storage: ObjectStorage,
    entries: Sequence[LayerEntry],
    job: str,
    name: str,
    siblings: tuple[str, ...],
    *,
    lock: dict[str, Any] | None = None,
) -> Attempt:
    """Read only result, lineage, usage and rubric metadata, leaving traces in CAS."""
    files = _tree(entries, f"jobs/{job}/")
    trial = _tree(files, f"{name}/")
    by_path = {e.path: e for e in trial if e.digest}
    fingerprint = digest_bytes(encode_layer_manifest(trial))
    snapshot = [
        e
        for e in files
        if e.path.partition("/")[0] not in siblings or e.path.partition("/")[0] == name
    ]

    async def document(path: str) -> Any:
        """Read a file relative to this trial."""
        return await _document(storage, by_path.get(path))

    result = _object(await document("result.json"))
    if lock is None:
        lock = _object(await document("lock.json"))
    origin = _regrade_source(lock)
    parent = str(UUID(origin["trial_id"])) if origin else None
    source = str(UUID(str(result["id"]))) if result.get("id") else fingerprint
    grader = _object(lock.get("task")).get("digest")
    executed = _object(origin.get("task")).get("digest") if parent else grader
    for digest in (executed, grader):
        if digest is not None and (
            not isinstance(digest, str)
            or len(digest) != 71
            or not digest.startswith("sha256:")
            or any(c not in "0123456789abcdef" for c in digest[7:])
        ):
            raise ValueError("invalid task lock digest")
    agent = _object(result.get("agent_info"))
    agent_result = _object(result.get("agent_result"))
    seats = _object(
        _object(_object(agent_result.get("metadata")).get("team")).get("seats")
    )
    roster = {
        seat: {
            key: scrub(str(value))
            for key, value in _object(data).items()
            if key in {"role", "cli", "model", "effort", "version", "reasoning_effort"}
        }
        for seat, data in seats.items()
    }
    model = _object(agent.get("model_info"))
    configuration = None
    if (
        executed
        and grader
        and agent.get("name")
        and agent.get("version")
        and lock.get("agent")
        and lock.get("verifier")
        and (
            all(seat.get("cli") and seat.get("model") for seat in roster.values())
            if roster
            else model.get("name")
        )
    ):
        configuration = public_evaluation_configuration_digest(
            {
                "historical_agent": [agent["name"], agent["version"]],
                "model": [model.get("provider"), model.get("name")],
                "lock": {
                    key: lock[key]
                    for key in (
                        "agent",
                        "environment",
                        "skills",
                        "bridge_inputs",
                        "timeout_multiplier",
                        "verifier",
                        "override_error_policy",
                    )
                    if key in lock
                },
                "roster": roster,
            }
        )
    usage = _object(await document("agent/hub/usage.json")) if not parent else {}
    total = _object(usage.get("total"))
    details = _object(await document("verifier/reward-details.json"))
    criteria = await document("verifier/criteria.json")
    values = _object(_object(result.get("verifier_result")).get("rewards"))
    sidecar = _object(await document("verifier/reward.json"))
    errors = _object(await document("verifier/reward-errors.json"))
    partial = not result.get("id") or not result.get("finished_at")
    withheld = (
        result.get("reward_valid") is False
        or bool(errors)
        or (bool(result) and not values)
        or (bool(values) and bool(sidecar) and values != sidecar)
    )
    rewards = {} if withheld else dict(values or sidecar)
    points = history_score(rewards, details, criteria)
    # Only a complete, consistent regrade can supersede its source. The
    # snapshot retains every file, even when the projection has no grade.
    if parent and (partial or points is None):
        rewards = {}
    elif points is None:
        rewards.pop("reward", None)
    elif "reward" not in rewards:
        rewards["reward"] = points.earned / points.available
    if criteria and not details:
        for row in criteria:
            group = row["group"]
            details.setdefault(group, {"score": rewards.get(group), "criteria": []})[
                "criteria"
            ].append(row)
    metadata = {
        "job": scrub(job),
        "source": source,
        "parent": parent,
        "fingerprint": fingerprint,
        "executed": executed,
        "grader": grader,
        "roster": roster,
        "configuration": configuration,
        "control": agent.get("name") in {"nop", "oracle"},
        "partial": partial,
        "earned": points.earned if points else None,
        "available": points.available if points else None,
        "usage": {
            k: total[k]
            for k in ("usd", "requests", "unpriced")
            if type(total.get(k)) in (int, float)
        },
        "source_job": str(UUID(str(_object(result.get("config"))["job_id"])))
        if _object(result.get("config")).get("job_id")
        else None,
    }
    payload = {
        key: result[key]
        for key in (
            "started_at",
            "finished_at",
            "task_checksum",
            "exception_info",
            "step_results",
            "reward_valid",
            "agent_info",
            "agent_execution",
            "verifier",
        )
        if key in result
    }
    payload.update(
        trial_name=name,
        _lock_task_digest=executed,
        agent_result=None if parent else agent_result,
        verifier_result={"rewards": rewards} if rewards else None,
    )
    if parent and isinstance(payload.get("step_results"), list):
        for step in payload["step_results"]:
            if isinstance(step, dict):
                step.pop("agent_result", None)
    if "agent_info" in payload:
        payload["agent_info"] = {
            k: v for k, v in agent.items() if k in {"name", "version", "model_info"}
        }
    if not agent:
        payload["agent_info"] = {
            "name": "team-harness"
            if any(
                p.startswith("agent/")
                and p.endswith("/trajectory.json")
                and p.count("/") == 2
                for p in by_path
            )
            else "unknown"
        }
    # A history upload carries rubric data but cannot confer grader authority.
    evidence = replace(
        _TrialEvidence(),
        reward_details=details,
        reward_details_present=bool(details),
        reward_errors=errors,
    )
    return Attempt(payload, evidence, metadata, encode_layer_manifest(snapshot))


async def _project(
    session: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    task: Task,
    attempt: Attempt,
    revision: str | None,
) -> str:
    """Reconcile one immutable execution or grade under the owning task lock."""
    meta = attempt.provenance
    owner = principal.user_id
    trial_id = _identity(owner, task, meta["source"])
    job_id = uuid5(trial_id, "job")
    old = await session.get(JobSubmission, job_id)
    if old:
        saved = old.imported_history or {}
        if old.submitted_by != owner or saved.get("fingerprint") != meta["fingerprint"]:
            return "conflicting"
        if revision and not saved.get("revision"):
            old.imported_history = {**saved, "revision": revision}
        return "reused"
    parent = _identity(owner, task, meta["parent"]) if meta["parent"] else None
    if parent:
        source = await session.get(JobSubmission, uuid5(parent, "job"))
        if (
            not source
            or not source.imported_history
            or source.submitted_by != owner
            or source.imported_history.get("parent")
        ):
            return "incomplete"
        if source.imported_history["executed"] != meta["executed"]:
            return "conflicting"
    version = (
        await session.scalar(
            sa.select(Task).where(
                Task.org == task.org,
                Task.name == task.name,
                Task.contributor_id == owner,
                Task.digest == meta["executed"],
            )
        )
        if meta["executed"]
        else None
    )
    target = version or task
    payload = attempt.payload
    payload.update(id=str(trial_id), task_name=f"{target.org}/{target.name}")
    status = _status(payload, evidence=attempt.evidence)
    submission = _submission(
        job_id=job_id,
        kind=HARBOR_RUN_KIND,
        task_id=target.task_id,
        payload=payload,
        principal=principal,
        status=status,
    )
    submission.last_error = None
    submission.retry_of_trial_id = parent
    submission.harbor_job_config = {**submission.harbor_job_config, "owner_only": True}
    submission.imported_history = {
        **meta,
        "revision": revision,
        "version": version.version if version else None,
        "comparable": bool(
            version
            and not meta["control"]
            and not meta["partial"]
            and meta["earned"] is not None
        ),
    }
    snapshot = await storage.put_bytes(attempt.manifest, content_type=CONTENT_TYPE)
    submission.output_dir = str(task_reference(snapshot.digest))
    session.add(submission)
    await session.flush()
    summary = await ingest_job_result(
        session,
        job_id,
        _one_trial_job_payload({}, status=status),
        submitted_by=owner,
        credential_source=CredentialSource.UNKNOWN,
        resolve_task_by_digest=False,
        _trial_candidates=[_TrialCandidate(payload, attempt.evidence)],
        _record_harbor_job_id=False,
        _task_id_overrides={trial_id: target.task_id},
    )
    if summary.n_trials != 1 or summary.n_quarantined:
        raise ValueError("historical trial could not be projected")
    trial = await session.get_one(Trial, trial_id)
    trial.artifacts_digest = meta["fingerprint"]
    if parent:
        submission.imported_history = {
            **submission.imported_history,
            "source_trial_id": str(parent),
        }
    await _set_one_trial_stats(session, job_id, submission.status, trial_id)
    await session.flush()
    return "incomplete" if meta["partial"] else "imported"


async def import_history(
    session: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    task: Task,
    entries: Sequence[LayerEntry],
    revision: str | None = None,
) -> dict[str, int]:
    """Import originals before regrades. Isolate each projection failure."""
    counts = dict(imported=0, reused=0, incomplete=0, conflicting=0)
    if task.contributor_id != principal.user_id:
        raise ValueError("history target must belong to the uploader")
    await session.execute(
        sa.select(Task.task_id)
        .where(
            Task.org == task.org,
            Task.name == task.name,
            Task.contributor_id == principal.user_id,
        )
        .order_by(Task.task_id)
        .with_for_update()
    )
    jobs = job_trials(e.path for e in entries if e.digest)
    locks = {e.path: e for e in entries if e.digest and e.path.endswith("/lock.json")}
    deferred: list[tuple[str, str]] = []

    async def process(job: str, name: str, *, defer_grades: bool) -> None:
        """Keep only paths until originals are saved. Read each result once."""
        try:
            lock = _object(
                await _document(storage, locks.get(f"jobs/{job}/{name}/lock.json"))
            )
            if defer_grades and _regrade_source(lock):
                deferred.append((job, name))
                return
            attempt = await read_attempt(
                storage, entries, job, name, jobs[job], lock=lock
            )
        except (
            ValueError,
            TypeError,
            KeyError,
            AttributeError,
            OverflowError,
            RecursionError,
        ):
            counts["incomplete"] += 1
            return
        try:
            async with session.begin_nested():
                outcome = await _project(
                    session, storage, principal, task, attempt, revision
                )
            counts[outcome] += 1
        except ValueError:
            counts["conflicting"] += 1

    for job, names in jobs.items():
        for name in names:
            await process(job, name, defer_grades=True)
    for job, name in deferred:
        await process(job, name, defer_grades=False)
    return counts


async def history_rows(
    session: AsyncSession, principal: Principal, task_id: UUID
) -> list[ImportedAttemptRead]:
    """Read owner summaries without fetching payloads, logs or storage manifests."""
    task = await session.get(Task, task_id)
    if task is None or task.contributor_id != principal.user_id:
        return []
    rows = await session.execute(
        sa.select(
            Trial.trial_id,
            Trial.job_id,
            Trial.agent_name,
            Trial.model_name,
            Trial.started_at,
            Trial.cost_usd,
            JobSubmission.status,
            JobSubmission.imported_history,
            JobSubmission.retry_of_trial_id,
            TrialOutcome.authoritative,
            TrialOutcome.outcome_class,
            TrialOutcome.score_reward,
            TrialOutcome.solved,
            TrialOutcome.evaluation_config_digest,
        )
        .select_from(Task)
        .join(Trial, Trial.task_id == Task.task_id)
        .join(JobSubmission, JobSubmission.job_id == Trial.job_id)
        .outerjoin(TrialOutcome, TrialOutcome.trial_id == Trial.trial_id)
        .where(
            Task.org == task.org,
            Task.name == task.name,
            Task.contributor_id == principal.user_id,
            JobSubmission.submitted_by == principal.user_id,
            JobSubmission.imported_history.is_not(None),
            JobSubmission.purged_at.is_(None),
        )
        .order_by(Trial.started_at.desc().nulls_last(), Trial.trial_id)
    )
    attempts = []
    samples: dict[str, list[bool]] = {}
    for row in rows:
        meta = row.imported_history
        roster = meta["roster"]
        models = sorted({s["model"] for s in roster.values() if s.get("model")})
        comparison = None
        config = row.evaluation_config_digest or meta.get("configuration")
        # Platform eligibility needs credential provenance. Private comparisons
        # use the recorded lock and the same authoritative scored outcome.
        if (
            row.authoritative
            and row.outcome_class == "scored"
            and row.score_reward is not None
            and row.status.value == "succeeded"
            and meta["comparable"]
            and config
            and row.solved is not None
        ):
            comparison = public_evaluation_configuration_digest(
                {
                    "config": config,
                    "seats": roster,
                    "executed": meta["executed"],
                    "grader": meta["grader"],
                }
            )
            samples.setdefault(comparison, []).append(row.solved)
        status = row.status.value
        if meta["control"]:
            status = "control"
        elif meta["partial"]:
            status = "partial"
        elif row.retry_of_trial_id:
            status = "regrade"
        elif meta["earned"] is None and status == "succeeded":
            status = "ungraded"
        usage = meta["usage"]
        attempts.append(
            ImportedAttemptRead(
                trial_id=row.trial_id,
                job_id=row.job_id,
                source_trial_id=row.retry_of_trial_id,
                version=meta["version"],
                executed=meta["executed"],
                grader=meta["grader"],
                revision=meta["revision"],
                status=status,
                agent=row.agent_name or "unknown",
                models=models or ([row.model_name] if row.model_name else []),
                started_at=row.started_at,
                earned=meta["earned"],
                available=meta["available"],
                cost_usd=row.cost_usd if row.cost_usd is not None else usage.get("usd"),
                unpriced=usage.get("unpriced"),
                comparison=comparison,
                pass_at_k={},
            )
        )
    totals = {
        key: binary_pass_at_k([values], include_pass_at_1=True)
        for key, values in samples.items()
    }
    for item in attempts:
        if item.comparison:
            item.pass_at_k = totals[item.comparison]
    return attempts
