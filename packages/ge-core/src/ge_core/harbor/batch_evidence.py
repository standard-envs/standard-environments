"""`batch_attested`: a GCP Batch run's evidence conjunction (121), every term read from
the stored phase manifests; local-only predicates are in `UNCARRIED_PREDICATES`."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from operator import attrgetter
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal
from uuid import UUID

from ge_cli_core.harbor.reward_errors import REWARD_ERRORS_FILE
from ge_cli_core.harbor.safe_read import (
    MAX_INGEST_JSON_BYTES,
    ConfinedReadRefusedError,
    open_confined_bytes,
    read_confined_bytes,
    read_confined_text,
    resolve_chosen_root,
)
from ge_core.gcp_batch.handle import GcpBatchHandle, PhaseRecord
from ge_core.gcp_batch.manifest import BatchPhase
from ge_core.harbor.attempt_outcome import ungraded_agent_error
from ge_core.harbor.evidence import (
    LOCAL_EVIDENCE_SUBDIR,
    LOCAL_JOBS_SUBDIR,
    EvidenceInvalidReason,
    FilesystemEvidence,
    holds_rewards,
)
from ge_core.harbor.regrade_policy import agent_outputs_recorded, artifact_manifests
from ge_core.harbor.verifier_details import VERIFIER_DETAIL_FORMATS
from ge_core.layer_manifest import (
    MAX_LAYER_MANIFEST_BYTES,
    LayerEntry,
    LayerManifestError,
    decode_layer_manifest,
    digest_bytes,
    encode_layer_manifest,
    read_layer_manifest,
    tree_entries,
)
from ge_core.ports.runner import RunStatus
from ge_core.task_tree import (
    FileTooLarge,
    LazyFiles,
    ManifestPath,
    ManifestTree,
    TaskPath,
)

if TYPE_CHECKING:
    from ge_core.ports.storage import ObjectStorage

logger = logging.getLogger(__name__)

BATCH_INVALID_REASONS: tuple[EvidenceInvalidReason, ...] = (
    "batch_handle_missing",
    "batch_phase_not_succeeded",
    "batch_output_digest_mismatch",
    "batch_shim_state_missing",
    "batch_source_trial_mismatch",
    "batch_task_digest_mismatch",
    "batch_grader_incomplete",
    "batch_regrade_agent_elsewhere",
)

#: Local-chain predicates that are meaningless for a materialised tree, and the
#: reason each would name. Declared, not raised: a Batch run is refused on the
#: terms above, never diverted by a locality check it could never satisfy.
UNCARRIED_PREDICATES: dict[str, str] = {
    "_confirms_rotation": "rotation_receipt_not_portable",
    "_confirms_private_state": "private_state_not_observed",
    "_discover_local_state": "launch_binding_remote",
}

_HANDLE_FILE = "handle.json"
_CANCELLATION_PREFIX = "cancellation-status-"
_CANCELLATION_PAYLOAD = b'{"authority":"absent","reason":"trial_cancelled"}\n'
#: What the shipped runner leaves in its state dir for a split phase: the
#: shim key written at launch and the runtime's kernel-backed exit proof.
_STATE_FILES = ("hmac.key", "child-exit.json")

_Reason = Literal[
    "batch_handle_missing",
    "batch_phase_not_succeeded",
    "batch_output_digest_mismatch",
    "batch_shim_state_missing",
    "batch_source_trial_mismatch",
    "batch_task_digest_mismatch",
    "batch_grader_incomplete",
    "batch_regrade_agent_elsewhere",
]


def batch_job_dir[P: TaskPath](output_dir: P) -> P | None:
    """`<job_dir>` when `output_dir` is `<job_dir>/<phase>/jobs/<job_id>`, else None;
    `inspect_batch_runs` checks the phase is the one the handle grades in."""
    output = output_dir
    phase = output.parent.parent
    if (
        output.parent.name != LOCAL_JOBS_SUBDIR
        or phase.name not in {BatchPhase.AGENT.value, BatchPhase.GRADER.value}
        or not (phase.parent / _HANDLE_FILE).is_file()
    ):
        return None
    return phase.parent


def read_batch_handle(job_dir: TaskPath) -> GcpBatchHandle | None:
    """The GCP Batch handle a job dir records, or None (other provider, unreadable)."""
    try:
        resolved = (
            resolve_chosen_root(job_dir) if isinstance(job_dir, Path) else job_dir
        )
        return parse_batch_handle(
            read_confined_text(resolved / _HANDLE_FILE, root=resolved)
        )
    except (OSError, ValueError):
        return None


def parse_batch_handle(raw: str) -> GcpBatchHandle | None:
    """A stored handle's text as a GCP Batch handle, or None for another provider's;
    unreadable text raises `ValueError`."""
    payload = json.loads(raw)
    if not isinstance(payload, dict):
        return None
    # Equality, not set membership: a list or object here is another provider, no crash.
    provider = payload.get("provider")
    if provider is not None and provider != "gcpbatch":
        return None
    return GcpBatchHandle.model_validate(payload)


# The handle fields `attested_agent_trial` reads; `test_regrade_source_provenance`
# fails when it reads any other.
ATTESTED_HANDLE_FIELDS = (
    "job_id",
    "regrade_source_job_id",
    "agent.state",
    "agent.harbor_status",
    "agent.output_digest",
)


def attested_handle_key(raw: str) -> tuple[object, ...] | None:
    """What `attested_agent_trial` reads from a stored handle's text, or None when it
    reads no Batch handle there (#2485)."""
    try:
        handle = parse_batch_handle(raw)
    except (ValueError, RecursionError):
        return None
    return None if handle is None else attrgetter(*ATTESTED_HANDLE_FIELDS)(handle)


#: Remote ingest (SN-U11): bytes kept across readers.
INGEST_KEEP_BYTES = 64 * 1024 * 1024
#: Shared 32 MiB layer-manifest bound (`layer_manifest.MAX_LAYER_MANIFEST_BYTES`).
MAX_PHASE_MANIFEST_BYTES = MAX_LAYER_MANIFEST_BYTES


@dataclass
class PhaseTree(ManifestTree):
    """A Batch job's shipped phase trees under `<job_id>/agent` and `.../grader`
    with its handle beside them: the job dir ingest read from disk before SN-U11."""

    #: `<job_id>/<phase>` -> (its store, its manifest digest, its entries).
    phases: dict[str, tuple[ObjectStorage, str, tuple[LayerEntry, ...]]] = field(
        default_factory=dict
    )


async def load_phase_tree(
    job_id: UUID,
    phases: Iterable[tuple[BatchPhase, ObjectStorage, str]],
    handle_json: str,
) -> PhaseTree:
    """The job's phase trees read from their verified manifests; file bytes are
    fetched only when a reader asks."""
    entries = [LayerEntry(path=str(job_id), directory=True)]
    sources: dict[str, tuple[ObjectStorage, LayerEntry]] = {}
    kept: dict[str, tuple[ObjectStorage, str, tuple[LayerEntry, ...]]] = {}
    for phase, storage, digest in phases:
        raw = await read_layer_manifest(
            storage, digest, max_bytes=MAX_PHASE_MANIFEST_BYTES
        )
        shipped = tuple(await asyncio.to_thread(decode_layer_manifest, raw))
        prefix = f"{job_id}/{phase.value}"
        kept[prefix] = (storage, digest, shipped)
        entries.append(LayerEntry(path=prefix, directory=True))
        for entry in shipped:
            placed = replace(entry, path=f"{prefix}/{entry.path}")
            entries.append(placed)
            if not placed.directory:
                sources[placed.path] = (storage, placed)
    files = LazyFiles(sources, max_read=None, budget=INGEST_KEEP_BYTES)
    return PhaseTree(
        tuple(entries),
        files,
        edits={f"{job_id}/{_HANDLE_FILE}": handle_json.encode()},
        phases=kept,
    )


def attested_tree(phase_root: TaskPath, digest: str) -> bool:
    """The tree is the shipped one: read from the manifest stored under *digest*
    (SN-U11), or a whole tree on disk that re-hashes to it."""
    if isinstance(phase_root, ManifestPath):
        # Built from the manifest stored under its digest; reads verify each file.
        tree = phase_root.tree
        stored = (
            tree.phases.get(phase_root.as_posix())
            if isinstance(tree, PhaseTree)
            else None
        )
        return stored is not None and stored[1] == digest
    assert isinstance(phase_root, Path)
    return tree_digest(phase_root) == digest


def tree_digest(root: Path) -> str | None:
    try:
        return strict_tree_digest(root)
    except (OSError, LayerManifestError):
        return None


def strict_tree_digest(
    root: Path,
    *,
    max_bytes: int | None = None,
    max_entries: int | None = None,
    max_manifest_bytes: int | None = None,
    internal_symlinks: bool = False,
) -> str:
    """Digest of *root*'s canonical layer manifest; `tree_entries` sets the rules."""
    entries = tree_entries(
        root,
        max_bytes=max_bytes,
        max_entries=max_entries,
        max_manifest_bytes=max_manifest_bytes,
        internal_symlinks=internal_symlinks,
    )
    return digest_bytes(encode_layer_manifest(entries))


def _shim_state_dir[P: TaskPath](phase_root: P) -> P | None:
    """The shim's `.harbor-state-*` dir under the phase's evidence dir, or None."""
    evidence = phase_root / LOCAL_EVIDENCE_SUBDIR
    if not evidence.is_dir():
        return None
    for child in sorted(evidence.iterdir()):
        if (
            child.is_dir()
            and child.name.startswith(".harbor-state-")
            and all((child / name).is_file() for name in _STATE_FILES)
        ):
            return child
    return None


def _bounded_manifest_digest(path: TaskPath, *, root: TaskPath) -> bytes:
    """SHA-256 of an artifact manifest within `MAX_INGEST_JSON_BYTES`."""
    if not isinstance(path, Path) and path.stat().st_size > MAX_INGEST_JSON_BYTES:
        raise FileTooLarge(f"{path} exceeds {MAX_INGEST_JSON_BYTES} bytes")
    digest = hashlib.sha256()
    seen = 0
    with open_confined_bytes(path, root=root) as stream:
        if (
            isinstance(path, Path)
            and os.fstat(stream.fileno()).st_size > MAX_INGEST_JSON_BYTES
        ):
            raise FileTooLarge(f"{path} exceeds {MAX_INGEST_JSON_BYTES} bytes")
        while chunk := stream.read(min(65536, MAX_INGEST_JSON_BYTES - seen + 1)):
            seen += len(chunk)
            if seen > MAX_INGEST_JSON_BYTES:
                raise FileTooLarge(f"{path} exceeds {MAX_INGEST_JSON_BYTES} bytes")
            digest.update(chunk)
    return digest.digest()


def _read_json(path: TaskPath, *, root: TaskPath | None) -> dict[str, Any] | None:
    """The JSON object at *path*, or None when unreadable or not an object."""
    try:
        value = json.loads(read_confined_text(path, root=root))
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def _read_present_json(
    path: TaskPath, *, root: TaskPath | None
) -> dict[str, Any] | None:
    """As `_read_json`, but a storage error other than a missing or refused file
    propagates so an outage stays retryable while a symlink or FIFO is final."""
    try:
        value = json.loads(read_confined_text(path, root=root))
    except (FileNotFoundError, ConfinedReadRefusedError, IsADirectoryError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def _trial_dirs[P: TaskPath](job_output: P) -> dict[UUID, P]:
    """Each trial dir under *job_output*, by the id its `result.json` records."""
    found: dict[UUID, P] = {}
    for result_path in sorted(job_output.glob("*/result.json")):
        payload = _read_json(result_path, root=job_output)
        if payload is None:
            continue
        try:
            found[UUID(str(payload.get("id")))] = result_path.parent
        except ValueError:
            continue
    return found


_AGENT_WINDOW_FIELDS = ("started_at", "finished_at", "agent_setup", "agent_execution")


def agent_phase_trial_dir[P: TaskPath](grader_trial: P) -> P | None:
    """The agent-phase source trial directory for a regrade trial, or None."""
    job_dir = batch_job_dir(grader_trial.parent)
    lock = _read_json(grader_trial / "lock.json", root=grader_trial)
    if job_dir is None or lock is None:
        return None
    source = lock.get("source_trial")
    if not isinstance(source, dict):
        return None
    try:
        source_id = UUID(str(source.get("trial_id")))
    except ValueError:
        return None
    # A regrade-only job mounts its source's agent digest, laid out under that job's id.
    handle = read_batch_handle(job_dir)
    owner = handle.regrade_source_job_id if handle is not None else None
    agent_out = (
        job_dir
        / BatchPhase.AGENT.value
        / LOCAL_JOBS_SUBDIR
        / str(owner or job_dir.name)
    )
    agent_trial = _trial_dirs(agent_out).get(source_id)
    if agent_trial is None:
        return None
    return agent_trial


def agent_phase_result(grader_trial: TaskPath) -> dict[str, Any] | None:
    """The agent-phase source trial's `result.json` for a regrade trial, or None."""
    agent_trial = agent_phase_trial_dir(grader_trial)
    return (
        _read_json(agent_trial / "result.json", root=agent_trial)
        if agent_trial is not None
        else None
    )


def agent_phase_window(grader_trial: TaskPath) -> dict[str, Any] | None:
    """The agent-phase trial's timing fields for a regrade trial, or None.

    A regrade trial's own window is just the grading; the run people mean by
    "the trial" happened in the source trial on the agent VM.
    """
    result = agent_phase_result(grader_trial)
    if result is None:
        return None
    return {k: result.get(k) for k in _AGENT_WINDOW_FIELDS if k in result}


def _phases_reason(
    phases: list[tuple[BatchPhase, PhaseRecord]], job_dir: TaskPath
) -> _Reason | None:
    """Why these recorded phases cannot attest their shipped trees."""
    for _, record in phases:
        if (
            record.state != "SUCCEEDED"
            or record.harbor_status != RunStatus.SUCCEEDED.value
        ):
            return "batch_phase_not_succeeded"
    for phase, record in phases:
        root = job_dir / phase.value
        if record.output_digest is None or not attested_tree(
            root, record.output_digest
        ):
            return "batch_output_digest_mismatch"
    for phase, _ in phases:
        if _shim_state_dir(job_dir / phase.value) is None:
            return "batch_shim_state_missing"
    return None


def _job_reason(handle: GcpBatchHandle, job_dir: TaskPath) -> _Reason | None:
    """Why a Batch job's recorded phases are not attested."""
    if handle.phase is not handle.grading_phase() or (
        handle.agent_only and handle.grader is not None
    ):
        return "batch_phase_not_succeeded"
    regrade = handle.regrade_source_job_id is not None
    phases = [] if regrade else [(BatchPhase.AGENT, handle.agent)]
    if not handle.agent_only:
        if handle.grader is None:
            return "batch_phase_not_succeeded"
        phases.append((BatchPhase.GRADER, handle.grader))
    if reason := _phases_reason(phases, job_dir):
        return reason
    return "batch_regrade_agent_elsewhere" if regrade else None


def attested_agent_trial(
    job_dir: TaskPath, job_id: UUID, task_digest: str
) -> tuple[UUID, dict[str, Any]] | None:
    """Read the unique source trial when its Batch agent phase is attested."""
    handle = read_batch_handle(job_dir)
    if (
        handle is None
        or handle.job_id != job_id
        or handle.regrade_source_job_id is not None
        or _phases_reason([(BatchPhase.AGENT, handle.agent)], job_dir)
    ):
        return None
    output = job_dir / BatchPhase.AGENT.value / LOCAL_JOBS_SUBDIR / str(job_id)
    paths = iter(output.glob("*/result.json"))
    path = next(paths, None)
    if path is None or next(paths, None) is not None:
        return None
    payload = _read_present_json(path, root=output)
    lock = _read_present_json(path.parent / "lock.json", root=output)
    task = lock.get("task") if lock is not None else None
    if (
        payload is None
        or not isinstance(task, dict)
        or task.get("digest") != task_digest
    ):
        return None
    try:
        return UUID(str(payload.get("id"))), payload
    except ValueError:
        return None


def _grader_raised(
    result: Mapping[str, Any], agent_record: Mapping[str, Any] | None
) -> bool:
    """Whether a grader trial's error is its own: Harbor's regrade copies the agent's
    onto a finished grade, with the type and time *agent_record* holds (STA-1564)."""
    error = result.get("exception_info")
    if not error:
        return False
    source = agent_record.get("exception_info") if agent_record is not None else None
    # Whether a copied error's reward counts is `graded_agent_error`'s answer, not this.
    return not (
        isinstance(error, Mapping)
        and isinstance(source, Mapping)
        and error.get("occurred_at") is not None
        and error.get("occurred_at") == source.get("occurred_at")
        and error.get("exception_type") == source.get("exception_type")
    )


def _finished_grade(
    result: dict[str, Any] | None, agent_record: Mapping[str, Any] | None = None
) -> bool:
    """Whether a grader trial's record holds a grade: it raised nothing of its own and
    has rewards; the tree may be honest and still be incomplete."""
    # Review (PR 1299): this also gates ordinary grader trials, and no error sidecar is
    # lost: none of 6,726 stored trials with rewards has them empty (2026-10-30). An
    # empty result scored nothing, as `holds_rewards` holds for every other reader.
    return (
        result is not None
        and not _grader_raised(result, agent_record)
        and holds_rewards(result.get("verifier_result"))
    )


_AGENT_ONLY_REWARD_FILES = (
    "reward.json",
    "reward.txt",
    REWARD_ERRORS_FILE,
    *(row.filename for row in VERIFIER_DETAIL_FORMATS),
)


def _trial_records(payload: Mapping[str, Any]) -> tuple[Mapping[str, Any], ...]:
    """Trial record followed by any step mappings in `step_results`."""
    steps = payload.get("step_results")
    candidates = [payload, *(steps if isinstance(steps, list) else ())]
    return tuple(record for record in candidates if isinstance(record, Mapping))


def has_any_rewards(payload: Mapping[str, Any]) -> bool:
    """True when top-level `verifier_result` or any step entry carries rewards."""
    return any(
        holds_rewards(record.get("verifier_result"))
        for record in _trial_records(payload)
    )


def _has_verifier_reward_files(trial: TaskPath) -> bool:
    """True when the trial or any step folder holds a verifier reward or detail file."""
    steps = trial / "steps"
    verifiers = [trial / "verifier"]
    if steps.is_dir():
        verifiers.extend(
            child / "verifier" for child in sorted(steps.iterdir()) if child.is_dir()
        )
    return any(
        (verifier / filename).is_file()
        for verifier in verifiers
        for filename in _AGENT_ONLY_REWARD_FILES
    )


def _has_started_verifier(payload: Mapping[str, Any]) -> bool:
    """True when the trial or any step records a started verifier phase."""
    return any(
        isinstance(verifier := record.get("verifier"), Mapping)
        and verifier.get("started_at") is not None
        for record in _trial_records(payload)
    )


def _has_exception(payload: Mapping[str, Any]) -> bool:
    """True when the trial or any step carries a non-empty `exception_type`."""
    return any(
        isinstance(info := record.get("exception_info"), Mapping)
        and isinstance(kind := info.get("exception_type"), str)
        and bool(kind.strip())
        for record in _trial_records(payload)
    )


def _agent_only_reason(trial: TaskPath, handle: GcpBatchHandle) -> _Reason | None:
    """Why an agent-only trial is unattested; settled jobs attest only failures."""
    payload = _read_json(trial / "result.json", root=trial)
    if payload is None:
        return "batch_grader_incomplete"
    # A null or empty `exception_type` is refused below. A failure that names another
    # job's trial id rests on the trial write keying on the UUID alone: ruled out by
    # the principal (2026-11-20, #2397 closed) since each run has its own sandbox and
    # fresh trial IDs.
    if (
        handle.settled_at_agent
        and not handle.graded_in_place
        and (
            not _has_exception(payload)
            or agent_outputs_recorded(payload)
            or has_any_rewards(payload)
            or _has_verifier_reward_files(trial)
            or _has_started_verifier(payload)
        )
    ):
        return "batch_grader_incomplete"
    return None


def _source_trial_dir[P: TaskPath](
    grader_trial: P, agent_trials: dict[UUID, P]
) -> P | None:
    """The trial of *agent_trials* that *grader_trial*'s lock names as its source."""
    lock = _read_json(grader_trial / "lock.json", root=grader_trial)
    source = lock.get("source_trial") if lock is not None else None
    if not isinstance(source, dict):
        return None
    try:
        return agent_trials.get(UUID(str(source.get("trial_id"))))
    except ValueError:
        return None


def _trial_reason[P: TaskPath](
    grader_trial: P,
    agent_trials: dict[UUID, P],
    expected_task_digests: frozenset[str] | None = None,
) -> _Reason | None:
    """Why *grader_trial* regrades none of *agent_trials*, or None when it does."""
    result = _read_json(grader_trial / "result.json", root=grader_trial)
    agent_trial = _source_trial_dir(grader_trial, agent_trials)
    agent_record = (
        _read_json(agent_trial / "result.json", root=agent_trial)
        if agent_trial is not None
        else None
    )
    graded = _finished_grade(result, agent_record)
    if not graded and (
        result is None
        or _grader_raised(result, agent_record)
        or not _has_started_verifier(result)
    ):
        return "batch_grader_incomplete"
    lock = _read_json(grader_trial / "lock.json", root=grader_trial)
    if lock is None or agent_trial is None:
        return "batch_source_trial_mismatch"
    agent_lock = _read_json(agent_trial / "lock.json", root=agent_trial)
    if agent_lock is None:
        return "batch_task_digest_mismatch"
    grader_digest = (lock.get("task") or {}).get("digest")
    agent_digest = (agent_lock.get("task") or {}).get("digest")
    source_digest = (lock["source_trial"].get("task") or {}).get("digest")
    # The grader may run another version the job configured (2026-10-15); without
    # those versions it must run the agent's. Its source is always the agent's run.
    if not isinstance(grader_digest, str):
        return "batch_task_digest_mismatch"
    grader_bound = (
        grader_digest in expected_task_digests
        if expected_task_digests is not None
        else grader_digest == agent_digest
    )
    if not grader_digest or not grader_bound or source_digest != agent_digest:
        return "batch_task_digest_mismatch"
    agent_manifests = artifact_manifests(agent_trial)
    grader_manifests = artifact_manifests(grader_trial)
    if not agent_manifests or agent_manifests.keys() != grader_manifests.keys():
        return "batch_source_trial_mismatch"
    for relative, agent_manifest in agent_manifests.items():
        try:
            same = _bounded_manifest_digest(
                grader_manifests[relative], root=grader_trial
            ) == _bounded_manifest_digest(agent_manifest, root=agent_trial)
        except OSError:
            return "batch_source_trial_mismatch"
        if not same:
            return "batch_source_trial_mismatch"
    if not graded and (
        result is None
        or agent_record is None
        or not ungraded_agent_error(result, agent_record=agent_record)
    ):
        return "batch_grader_incomplete"
    return None


def inspect_batch_runs(
    output_dir: TaskPath | str,
    *,
    expected_platform_job_id: UUID | None,
    trial_ids: Iterable[UUID | None],
    expected_task_digests: frozenset[str] | None = None,
) -> dict[UUID | None, FilesystemEvidence]:
    """Classify the grader-phase trials of one Batch run; *expected_task_digests*
    (the task versions the job configured) bind each grader's task."""
    ids = tuple(dict.fromkeys(trial_ids))

    def refuse(reason: _Reason) -> dict[UUID | None, FilesystemEvidence]:
        return {
            trial_id: FilesystemEvidence("invalid", reason, False) for trial_id in ids
        }

    # Review finding shown invalid: output_dir comes from our own job row and
    # batch_job_dir walks up from it, so a task cannot plant either path;
    # resolving it allows an operator-moved or linked jobs folder to still read.
    try:
        output: TaskPath = (
            resolve_chosen_root(Path(output_dir))
            if isinstance(output_dir, (str, Path))
            else output_dir
        )
    except OSError:
        return refuse("batch_handle_missing")
    job_dir = batch_job_dir(output)
    handle = read_batch_handle(job_dir) if job_dir is not None else None

    if job_dir is None or handle is None:
        return refuse("batch_handle_missing")
    if (
        expected_platform_job_id is not None
        and handle.job_id != expected_platform_job_id
    ):
        return refuse("batch_handle_missing")
    if output.name != str(handle.job_id):
        return refuse("batch_handle_missing")
    grading = handle.grading_phase()
    if output.parent.parent.name != grading.value:
        # Only the grading phase's tree is the job's result.
        return refuse("batch_handle_missing")

    job_reason = _job_reason(handle, job_dir)
    regrade = job_reason == "batch_regrade_agent_elsewhere"
    if job_reason is not None and not regrade:
        return refuse(job_reason)

    agent_trials = _trial_dirs(
        job_dir
        / BatchPhase.AGENT.value
        / LOCAL_JOBS_SUBDIR
        / str(handle.regrade_source_job_id or handle.job_id)
    )
    output_trials = _trial_dirs(output)
    grader_state = _shim_state_dir(job_dir / grading.value)
    grading_record = handle.agent if handle.agent_only else handle.grader
    assert grader_state is not None and grading_record is not None
    receipt_digest = grading_record.output_digest

    classified: dict[UUID | None, FilesystemEvidence] = {}
    for trial_id in ids:
        if trial_id is None:
            classified[trial_id] = FilesystemEvidence(
                "invalid", "batch_source_trial_mismatch", False
            )
            continue
        cancellation = grader_state / f"{_CANCELLATION_PREFIX}{trial_id}.json"
        try:
            if (
                read_confined_bytes(cancellation, root=grader_state)
                == _CANCELLATION_PAYLOAD
            ):
                classified[trial_id] = FilesystemEvidence(
                    "absent", "trial_cancelled", False
                )
                continue
        except OSError:
            pass
        trial_dir = output_trials.get(trial_id)
        if trial_dir is None:
            classified[trial_id] = FilesystemEvidence(
                "invalid", "batch_source_trial_mismatch", False
            )
            continue
        if regrade:
            # Nothing here can vouch for the source job's agent phase, but a finished
            # grade is this job's own, so its files are read and the reason says so.
            result = _read_json(trial_dir / "result.json", root=trial_dir)
            source_dir = _source_trial_dir(trial_dir, agent_trials)
            source_record = (
                _read_json(source_dir / "result.json", root=source_dir)
                if source_dir is not None
                else None
            )
            readable = _finished_grade(result, source_record) or (
                result is not None
                and source_record is not None
                and not _grader_raised(result, source_record)
                and ungraded_agent_error(result, agent_record=source_record)
            )
            classified[trial_id] = FilesystemEvidence(
                "invalid",
                "batch_regrade_agent_elsewhere",
                readable,
            )
            continue
        reason = (
            _agent_only_reason(trial_dir, handle)
            if handle.agent_only
            else _trial_reason(trial_dir, agent_trials, expected_task_digests)
        )
        if reason is not None:
            classified[trial_id] = FilesystemEvidence("invalid", reason, False)
            continue
        classified[trial_id] = FilesystemEvidence(
            "batch_attested", None, True, receipt_digest
        )
    return classified
