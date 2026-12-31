"""Project historical Harbor output from a private upload or connected repository."""

from __future__ import annotations

import asyncio
import io
import json
from collections.abc import AsyncIterator, Iterator, Sequence
from dataclasses import dataclass, replace
from pathlib import PurePosixPath
from typing import Any, BinaryIO
from uuid import NAMESPACE_URL, UUID, uuid5

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    CostAttribution,
    JobSubmission,
    RunListAsk,
    Task,
    Trial,
    TrialTeamMember,
)
from ge_api.services.bundles import authored_hashes, stored_checksum
from ge_api.services.cli_run_import import (
    _one_trial_job_payload,
    _set_one_trial_stats,
    _status,
    _submission,
)
from ge_api.services.cost_metrics_backfill import sync_cost_attribution
from ge_api.services.evaluation_config import (
    public_evaluation_configuration_digest,
    team_lineup,
)
from ge_api.services.evaluation_config_lineage import (
    MEMBER_FACTS,
    member_seat_config_map,
)
from ge_api.services.history_score import history_score
from ge_api.services.payload_patch import patch_payload
from ge_api.services.results import (
    _is_team_payload,
    _scrub_team_member_rows,
    _TrialCandidate,
    _TrialEvidence,
    ingest_job_result,
    reread_team_tokens,
    stored_roster,
)
from ge_api.services.runs import HARBOR_RUN_KIND
from ge_cli_core.harbor.safe_read import MAX_INGEST_JSON_BYTES
from ge_cli_core.job_history import job_trials
from ge_cli_core.scrubber import scrub
from ge_cli_core.team import TEAM_HARNESS, is_seat_trace
from ge_core.bundle import task_reference
from ge_core.harbor.step_agents import agent_skipped
from ge_core.harbor.team_evidence import (
    PlannedSeatSpec,
    TeamEvidence,
    TeamMemberEvidence,
    merge_team_member_evidence,
    parse_team_evidence,
    step_records,
)
from ge_core.harbor.trajectory_metrics import RETAINED_METRICS_KEY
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
from ge_core.task_tree import LazyFiles, ManifestTree, StoredTreeCorrupt

#: What `seat_tokens` and `seat_recorded_cost` pick together for one seat.
_SEAT_FIGURES = (
    "n_input_tokens",
    "n_cache_tokens",
    "n_output_tokens",
    "cost_usd",
    "unpriced_requests",
)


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


class _TrialFiles(LazyFiles):
    """A trial's stored files, each read when the parser opens it and then let go."""

    failed: OSError | None = None

    def stream(self, path: str) -> BinaryIO:
        """One file's verified bytes; a failed read is kept for the caller to raise."""
        # Review finding shown invalid: `_read_json` gets these bytes back uncopied, and
        # parsing sets the peak: 435 MiB of RSS on a 60 MiB trace, 432 MiB with
        # `LazyFiles.stream()`. The momentary second copy in `read_exactly` is below it.
        try:
            return io.BytesIO(self[path])
        except OSError as exc:
            self.failed = exc
            raise


async def _team_evidence(
    storage: ObjectStorage, trial: list[LayerEntry], result: dict[str, Any]
) -> TeamEvidence:
    """Parse a team trial's uploaded hub files and seat traces, as run ingest does."""
    # One file at a time: the API and worker share an 8 GB VM with no memory limit.
    files = _TrialFiles(
        {e.path: (storage, e) for e in trial if not e.directory},
        max_read=MAX_INGEST_JSON_BYTES,
        budget=0,
    )
    root = ManifestTree(tuple(trial), files).root
    # Review finding shown invalid: an unreadable file fails here as in `_document`
    # (corrupt: trial incomplete; storage error: import fails), so no gap is stored.
    try:
        team = await asyncio.to_thread(parse_team_evidence, root, result)
    except StoredTreeCorrupt as exc:
        raise ValueError(str(exc)) from exc
    if files.failed:
        raise files.failed  # the parser read it as a missing file
    return team


async def read_attempt(
    storage: ObjectStorage,
    entries: Sequence[LayerEntry],
    job: str,
    name: str,
    siblings: tuple[str, ...],
    *,
    lock: dict[str, Any] | None = None,
) -> Attempt:
    """Read result, lineage, usage and rubric metadata, and a team run's seat files."""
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
    seats: dict[str, Any] = {}
    # A trial of several steps records each step's seats in that step's own result.
    for record in (result, *step_records(result).values()):
        ran = _object(_object(record.get("agent_result")).get("metadata"))
        seats |= _object(_object(ran.get("team")).get("seats"))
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
    ran_steps = [
        f"steps/{step}/agent"
        for step, record in step_records(result).items()
        if not agent_skipped(record)
    ]
    totals = [
        _object(_object(await document(f"{folder}/hub/usage.json")).get("total"))
        for folder in (ran_steps or ["agent"])
        if not parent
    ]
    details = _object(await document("verifier/reward-details.json"))
    criteria = await document("verifier/criteria.json")
    verifier = _object(result.get("verifier_result"))
    values = _object(verifier.get("rewards"))
    sidecar = _object(await document("verifier/reward.json"))
    errors = _object(await document("verifier/reward-errors.json"))
    partial = not result.get("id") or not result.get("finished_at")
    # Ingest reads Harbor's mark on the record or under its verifier, rebuilt below.
    mark = {"reward_valid": False} if verifier.get("reward_valid") is False else {}
    marked = result.get("reward_valid") is False or bool(mark)
    withheld = (
        marked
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
            k: sum(total[k] for total in totals)
            for k in ("usd", "requests", "unpriced")
            if totals and all(type(total.get(k)) in (int, float) for total in totals)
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
    # Ingest withholds a reward Harbor marked invalid, so it must see that reward.
    handed = values if marked else rewards
    payload.update(
        trial_name=name,
        _lock_task_digest=executed,
        agent_result=None if parent else agent_result,
        verifier_result={"rewards": handed, **mark} if handed else None,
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
            "name": "team-harness" if any(map(is_seat_trace, by_path)) else "unknown"
        }
    # A history upload carries rubric data but cannot confer grader authority.
    evidence = replace(
        _TrialEvidence(),
        reward_details=details,
        reward_details_present=bool(details),
        reward_errors=errors,
    )
    # A regrade keeps no seat rows: it omits its execution's copied usage (ADR-0076).
    # Review finding shown invalid: no seat limit here. Only the task's owner imports,
    # files are byte-bounded, and a cap needs a measured incident (Code rules 12, 14).
    if not parent and _is_team_payload(payload):
        team = await _team_evidence(storage, trial, result)
        evidence = replace(
            evidence,
            team_members=team.members,
            team_usage=team.usage,
            team_evidence_authoritative=team.has_artifact_evidence,
        )
    return Attempt(payload, evidence, metadata, encode_layer_manifest(snapshot))


async def _fill_team_seats(
    session: AsyncSession, trial_id: UUID, members: Sequence[TeamMemberEvidence]
) -> bool:
    """Add what an imported run's files hold to its seat rows, and say whether a seat or
    its CLI is new. New figures replace all of a seat's; nothing else is emptied."""
    stored = {
        row.seat_name: row
        for row in await session.scalars(
            sa.select(TrialTeamMember).where(TrialTeamMember.trial_id == trial_id)
        )
    }
    try:
        rows = _scrub_team_member_rows(trial_id, members, scrub=scrub)
    except ValueError:
        # Names that cannot be stored leave this reused trial's rows as they are.
        return False
    before = {name: seat.observed_cli for name, seat in stored.items()}
    for row in rows:
        seat = stored.get(row["seat_name"])
        if seat is None:
            stored[row["seat_name"]] = TrialTeamMember(**row)
            session.add(stored[row["seat_name"]])
            continue
        # Review finding shown invalid: a lone unpriced count of 0 would empty a stored
        # cost. These are the files read before (one fingerprint), and the hub lists a
        # seat only after a call of its own, so a 0 there comes with a cost.
        counted = any(row[column] is not None for column in _SEAT_FIGURES)
        for column, value in row.items():
            if column == "labels":
                if value:
                    seat.labels = {**(seat.labels or {}), **value}
                continue
            # "unknown" is stored only where nothing is, never over a stored value, and
            # the reasons for a seat's use go with the state they gave.
            told = row["activity_state"] if column == "activity_provenance" else value
            if (counted and column in _SEAT_FIGURES) or (
                value is not None
                and (told != "unknown" or getattr(seat, column) is None)
            ):
                setattr(seat, column, value)
    facts = [
        {column.key: getattr(seat, column.key) for column in MEMBER_FACTS}
        for seat in stored.values()
    ]
    if lineup := team_lineup(member_seat_config_map(facts)):
        trial = await session.get_one(Trial, trial_id)
        if trial.harbor_payload.get("lineup_digest") != lineup[1]:
            await patch_payload(session, trial, {"lineup_digest": lineup[1]})
    # Review finding (changed tokens or cost do not queue preparation) shown invalid:
    # `actor_metrics` reads only these two columns here, and takes its figures from the
    # files, which are the ones read before.
    after = {name: seat.observed_cli for name, seat in stored.items()}
    return after != before


async def _fill_team_totals(
    session: AsyncSession, job: JobSubmission, trial_id: UUID, attempt: Attempt
) -> None:
    """Give a stored team run the token totals a first import of its files stores: its
    trial, run and cost record. Nothing else of them changes."""
    usage = attempt.evidence.team_usage
    if usage is None:
        return
    trial = await session.get_one(Trial, trial_id)
    # Review finding shown invalid (this drops the first import's per-trajectory
    # entries): `read_attempt` sets no retained metrics, so a first import starts its
    # summary from `MISSING_INVENTORY` too and stores none to drop.
    tokens, summary = await reread_team_tokens(session, trial, attempt.payload, usage)
    stored = (trial.n_input_tokens, trial.n_cache_tokens, trial.n_output_tokens)
    # Any write of the summary has the trial's transcript and trace metrics read again.
    if tokens == stored and summary in (None, trial.retained_metrics):
        return
    trial.n_input_tokens, trial.n_cache_tokens, trial.n_output_tokens = tokens
    # Review finding shown invalid (a cost kept in the stored summary is lost): no
    # repair writes an uploaded team trial's summary, the stored cost goes in as it was,
    # whole or only known, and the run's partial-cost marker is its own payload key.
    if summary is not None:
        await patch_payload(session, trial, {RETAINED_METRICS_KEY: summary})
    # As in ingest, a trial with neither tokens nor a cost gets no cost record.
    recorded = await session.get(CostAttribution, trial_id) is not None
    if recorded or any(value is not None for value in (*tokens, trial.cost_usd)):
        await sync_cost_attribution(session, trial)
    await _set_one_trial_stats(session, job.job_id, job.status, trial_id)


class _Versions:
    """The stored versions of one owner's task, their files hashed once an import."""

    def __init__(
        self, session: AsyncSession, storage: ObjectStorage, task: Task
    ) -> None:
        """Read nothing until an attempt's lock names no stored version."""
        self._session = session
        self._storage = storage
        self._family = sa.select(Task).where(
            Task.org == task.org,
            Task.name == task.name,
            Task.contributor_id == task.contributor_id,
        )
        self._stored: dict[UUID, str | None] = {}
        self._hashed: list[tuple[Task, str, str]] = []
        self._unread: Iterator[Task] | None = None

    async def executed(
        self, attempt: Attempt, source: JobSubmission | None
    ) -> tuple[Task | None, bool]:
        """The version that ran and whether its files are proven the same: that of the
        run *source* it regrades, else a stored digest's, else one that hashes alike."""
        if source and (ran := source.imported_history or {}).get("version") is not None:
            version = await self._session.get(Task, source.task_id)
            # A record with no `exact` is an older one, which proved no files.
            return version, ran.get("exact", False)
        digest = attempt.provenance["executed"]
        # A regrade's own checksum is of the task that graded it, not the one that ran.
        regrade = attempt.provenance["parent"]
        checksum = None if regrade else attempt.payload.get("task_checksum")
        if digest and (
            stored := await self._session.scalar(
                self._family.where(Task.digest == digest)
            )
        ):
            return stored, await self._proven(stored, checksum)
        if not (digest or checksum):
            return None, False
        alike: list[tuple[Task, str]] = []
        async for version, authored, folder in self._hashes():
            if folder == checksum and digest in (None, authored):
                return version, True
            if authored == digest:
                alike.append((version, folder))
        # The digest leaves a plugin out, so versions that differ there share one.
        if len({folder for _, folder in alike}) == 1:
            return alike[0][0], False
        return None, False

    async def _proven(self, version: Task, checksum: str | None) -> bool:
        """Whether a run of *version*'s stored digest ran its files: a team also reads
        files that the digest leaves out, so its run needs the folder's *checksum*."""
        if TEAM_HARNESS not in version.tags:
            return True
        if checksum is None or version.archive_digest is None:
            return False
        if version.task_id not in self._stored:
            try:
                held = await stored_checksum(self._storage, version.archive_digest)
            except (ValueError, FileNotFoundError):
                held = None
            self._stored[version.task_id] = held
        return self._stored[version.task_id] == checksum

    async def _hashes(self) -> AsyncIterator[tuple[Task, str, str]]:
        """Each version, first to last, with its owner's digest and checksum, its files
        read when it is first reached; one whose files cannot be read is left out."""
        for hashed in self._hashed:
            yield hashed
        if self._unread is None:
            found = await self._session.scalars(self._family.order_by(Task.version))
            self._unread = iter(list(found))
        for version in self._unread:
            if version.archive_digest is None:
                continue
            try:
                hashes = await authored_hashes(self._storage, version.archive_digest)
            except (ValueError, FileNotFoundError):
                continue
            self._hashed.append((version, *hashes))
            yield self._hashed[-1]


def _ran(meta: dict[str, Any], version: Task | None, exact: bool) -> dict[str, Any]:
    """What an import stores of the version it ran. It is comparable only when it is a
    complete graded run of *exact* files whose lock names the task it executed."""
    return {
        "version": version.version if version else None,
        # Kept for a regrade: `comparable` is also false of a run nobody graded.
        "exact": exact,
        "comparable": bool(
            version
            and exact
            and meta["executed"]
            and not meta["control"]
            and not meta["partial"]
            and meta["earned"] is not None
        ),
    }


async def _fill_version(
    session: AsyncSession, job: JobSubmission, trial_id: UUID, ran: Task, exact: bool
) -> None:
    """File an older import under the version it *ran*, and ask for its list row, which
    no trigger does when only the record changes."""
    saved = job.imported_history or {}
    job.imported_history = {**saved, **_ran(saved, ran, exact)}
    trial = await session.get_one(Trial, trial_id)
    # Review finding shown invalid: the trigger that guards a trial's identity refuses a
    # new `task_id` alone only beside `calibration_points` rows, which no code writes.
    # Nor does `trial_outcomes` stay behind: on a scratch database (2026-12-25) it named
    # the new version after the push, as for a run filed right at once.
    job.task_id = trial.task_id = ran.task_id
    await session.execute(
        insert(RunListAsk).values(job_id=job.job_id).on_conflict_do_nothing()
    )


async def _roster(
    storage: ObjectStorage, attempt: Attempt, version: Task | None
) -> dict[str, PlannedSeatSpec]:
    """The matched version's roster for an imported team execution."""
    if (
        version is None
        or attempt.provenance["parent"]
        or not _is_team_payload(attempt.payload)
    ):
        return {}
    return await stored_roster(storage, version.archive_digest)


async def _project(
    session: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    task: Task,
    attempt: Attempt,
    revision: str | None,
    versions: _Versions,
) -> str:
    """Reconcile one immutable execution or grade under the owning task lock."""
    meta = attempt.provenance
    owner = principal.user_id
    trial_id = _identity(owner, task, meta["source"])
    job_id = uuid5(trial_id, "job")
    old = await session.get(JobSubmission, job_id)
    parent = _identity(owner, task, meta["parent"]) if meta["parent"] else None
    source = await session.get(JobSubmission, uuid5(parent, "job")) if parent else None
    if old:
        saved = old.imported_history or {}
        if old.submitted_by != owner or saved.get("fingerprint") != meta["fingerprint"]:
            return "conflicting"
        if revision and not saved.get("revision"):
            old.imported_history = {**saved, "revision": revision}
        # Importing the same files again is how an older import gains its version, the
        # proof of its files, its seats and its token totals.
        # Review finding shown invalid (guard each fill on its own): the caller's
        # savepoint undoes them together, so a failed push leaves the run as it was.
        if old.purged_at is None:
            if saved.get("version") is None or "exact" not in saved:
                version, exact = await versions.executed(attempt, source)
                if version:
                    await _fill_version(session, old, trial_id, version, exact)
            else:
                version = await session.get(Task, old.task_id)
            evidence = attempt.evidence
            members = evidence.team_members
            if roster := await _roster(storage, attempt, version):
                # As a first import adds the plan to what the run recorded.
                members = merge_team_member_evidence(
                    members if evidence.team_evidence_authoritative else (),
                    planned_seats=roster,
                    result_payload=attempt.payload,
                )
            seated = members and await _fill_team_seats(session, trial_id, members)
            await _fill_team_totals(session, old, trial_id, attempt)
            if seated:
                # `trial_display_enqueue` queues the run's metrics on any write of this.
                await session.execute(
                    sa.update(Trial)
                    .where(Trial.trial_id == trial_id)
                    .values(finished_at=Trial.finished_at)
                    .execution_options(synchronize_session=False)
                )
        return "reused"
    if parent:
        if (
            not source
            or not source.imported_history
            or source.submitted_by != owner
            or source.imported_history.get("parent")
        ):
            return "incomplete"
        if source.imported_history["executed"] != meta["executed"]:
            return "conflicting"
    version, exact = await versions.executed(attempt, source)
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
        **_ran(meta, version, exact),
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
        _roster=await _roster(storage, attempt, version),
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
    versions = _Versions(session, storage, task)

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
                    session, storage, principal, task, attempt, revision, versions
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
