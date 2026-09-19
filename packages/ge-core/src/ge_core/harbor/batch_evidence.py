"""`batch_attested`: the evidence conjunction for a GCP Batch run (121).

A Batch run is one the worker never watched. `host_attested` is a claim about
a host that ran Harbor and observed its process tree, so it cannot be granted
here and is not widened: the local predicates never see a Batch tree by
construction (the grader output's grandparent is `grader/`, not the job id).
This module is the separate conjunction, every term of which is checkable
from what came back over the wire:

  * both Batch jobs terminal SUCCEEDED, and Harbor itself SUCCEEDED in each
  * each materialised phase tree re-hashes to the digest the VM reported
  * the shim ran in each phase (its state dir: launch key + child exit proof)
  * every grader trial names an agent trial of this job as its regrade
    source, with equal task digest and byte-equal artifact manifest

Predicates of the local chain that cannot hold remotely, each with the reason
string it would carry if anyone ever tried to apply it (see
`UNCARRIED_PREDICATES`): rotation receipts compare inode identity of the
worker's own verifier dir; private-state checks assert 0600 ownership on the
worker's filesystem; launch binding compares a nonce the worker minted. None
of those describes a tree that was materialised from object storage.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Iterable
from pathlib import Path
from typing import Any, Literal
from uuid import UUID

from ge_core.aws_batch.handle import AwsBatchHandle
from ge_core.gcp_batch.handle import GcpBatchHandle
from ge_core.gcp_batch.manifest import BatchPhase
from ge_core.harbor.evidence import (
    LOCAL_EVIDENCE_SUBDIR,
    LOCAL_JOBS_SUBDIR,
    EvidenceInvalidReason,
    FilesystemEvidence,
)
from ge_core.layer_manifest import (
    LayerEntry,
    LayerManifestError,
    decode_layer_manifest,
    digest_bytes,
    encode_layer_manifest,
    tree_entries,
)
from ge_core.ports.runner import RunStatus

logger = logging.getLogger(__name__)

BATCH_INVALID_REASONS: tuple[EvidenceInvalidReason, ...] = (
    "batch_handle_missing",
    "batch_phase_not_succeeded",
    "batch_output_digest_mismatch",
    "batch_shim_state_missing",
    "batch_source_trial_mismatch",
    "batch_task_digest_mismatch",
    "batch_grader_incomplete",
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
]


def batch_job_dir(output_dir: Path) -> Path | None:
    """`<job_dir>` when `output_dir` is `<job_dir>/grader/jobs/<job_id>`, else None."""
    output = Path(output_dir)
    grader = output.parent.parent
    if (
        output.parent.name != LOCAL_JOBS_SUBDIR
        or grader.name != BatchPhase.GRADER.value
        or not (grader.parent / _HANDLE_FILE).is_file()
    ):
        return None
    return grader.parent


def read_batch_handle(job_dir: Path) -> GcpBatchHandle | AwsBatchHandle | None:
    try:
        raw = (job_dir / _HANDLE_FILE).read_text()
        payload = json.loads(raw)
        if not isinstance(payload, dict):
            return None
        if payload.get("provider") == "awsbatch":
            return AwsBatchHandle.model_validate(payload)
        if payload.get("provider") not in {None, "gcpbatch"}:
            return None
        return GcpBatchHandle.model_validate(payload)
    except (OSError, ValueError):
        return None


#: 445 D6: the worker ingests results, never outputs. A trial's `artifacts/` files over
#: this size stay in the bucket, where the API serves them from.
INGEST_ARTIFACT_MAX_BYTES = 8 * 1024 * 1024
_OUTPUTS_DIR = "artifacts"


def ingest_slice(entry: LayerEntry) -> bool:
    """What of a shipped phase tree a worker extracts; the attestation below lets
    exactly the rest be absent. Layout: `jobs/<job>/<trial>/artifacts/...`."""
    parts = entry.path.split("/")
    is_output = (
        len(parts) > 4 and parts[0] == LOCAL_JOBS_SUBDIR and parts[3] == _OUTPUTS_DIR
    )
    return (
        entry.directory
        or not is_output
        or (entry.size or 0) <= INGEST_ARTIFACT_MAX_BYTES
    )


def manifest_receipt(phase_root: Path) -> Path:
    """Where the shipped manifest is kept beside a sliced phase tree."""
    return phase_root.with_name(f".{phase_root.name}.manifest")


def attested_tree(phase_root: Path, digest: str) -> bool:
    """The local tree is the shipped one: whole and re-hashed to *digest*, or a slice
    whose every file is an entry of the manifest that hashes to *digest* (445 D6)."""
    try:
        raw = manifest_receipt(phase_root).read_bytes()
    except FileNotFoundError:
        return tree_digest(phase_root) == digest
    except OSError:
        return False
    try:
        if digest_bytes(raw) != digest:
            return False
        shipped = {entry.path: entry for entry in decode_layer_manifest(raw)}
        local = {entry.path: entry for entry in tree_entries(phase_root)}
    except (OSError, LayerManifestError):
        return False
    if any(shipped.get(path) != entry for path, entry in local.items()):
        return False
    # Only what the slice skips may be missing; a deleted result is a mismatch.
    return not any(
        ingest_slice(entry) for path, entry in shipped.items() if path not in local
    )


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
) -> str:
    entries = tree_entries(
        root,
        max_bytes=max_bytes,
        max_entries=max_entries,
        max_manifest_bytes=max_manifest_bytes,
    )
    return digest_bytes(encode_layer_manifest(entries))


def _shim_state_dir(phase_root: Path) -> Path | None:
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


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        value = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def _trial_dirs(job_output: Path) -> dict[UUID, Path]:
    found: dict[UUID, Path] = {}
    for result_path in sorted(job_output.glob("*/result.json")):
        payload = _read_json(result_path)
        if payload is None:
            continue
        try:
            found[UUID(str(payload.get("id")))] = result_path.parent
        except ValueError:
            continue
    return found


_AGENT_WINDOW_FIELDS = ("started_at", "finished_at", "agent_setup", "agent_execution")


def agent_phase_trial_dir(grader_trial: Path) -> Path | None:
    """The agent-phase source trial directory for a regrade trial, or None."""
    job_dir = batch_job_dir(grader_trial.parent)
    lock = _read_json(grader_trial / "lock.json")
    if job_dir is None or lock is None:
        return None
    source = lock.get("source_trial")
    if not isinstance(source, dict):
        return None
    try:
        source_id = UUID(str(source.get("trial_id")))
    except ValueError:
        return None
    agent_out = job_dir / BatchPhase.AGENT.value / LOCAL_JOBS_SUBDIR / job_dir.name
    agent_trial = _trial_dirs(agent_out).get(source_id)
    if agent_trial is None:
        return None
    return agent_trial


def agent_phase_result(grader_trial: Path) -> dict[str, Any] | None:
    """The agent-phase source trial's `result.json` for a regrade trial, or None."""
    agent_trial = agent_phase_trial_dir(grader_trial)
    return _read_json(agent_trial / "result.json") if agent_trial is not None else None


def agent_phase_window(grader_trial: Path) -> dict[str, Any] | None:
    """The agent-phase trial's timing fields for a regrade trial, or None.

    A regrade trial's own window is just the grading; the run people mean by
    "the trial" happened in the source trial on the agent VM.
    """
    result = agent_phase_result(grader_trial)
    if result is None:
        return None
    return {k: result.get(k) for k in _AGENT_WINDOW_FIELDS if k in result}


def _job_reason(
    handle: GcpBatchHandle | AwsBatchHandle, job_dir: Path
) -> _Reason | None:
    grader = handle.grader
    if (
        handle.phase is not BatchPhase.GRADER
        or grader is None
        or handle.agent.state != "SUCCEEDED"
        or grader.state != "SUCCEEDED"
        or handle.agent.harbor_status != RunStatus.SUCCEEDED.value
        or grader.harbor_status != RunStatus.SUCCEEDED.value
    ):
        return "batch_phase_not_succeeded"
    for phase, record in (
        (BatchPhase.AGENT, handle.agent),
        (BatchPhase.GRADER, grader),
    ):
        root = job_dir / phase.value
        if record.output_digest is None or not attested_tree(
            root, record.output_digest
        ):
            return "batch_output_digest_mismatch"
    for phase in BatchPhase:
        if _shim_state_dir(job_dir / phase.value) is None:
            return "batch_shim_state_missing"
    return None


def _trial_reason(grader_trial: Path, agent_trials: dict[UUID, Path]) -> _Reason | None:
    result = _read_json(grader_trial / "result.json")
    if (
        result is None
        or result.get("exception_info")
        or not isinstance(result.get("verifier_result"), dict)
    ):
        # A grader trial that raised, or never produced a verifier result, has
        # no reward to attest; the tree may be honest and still be incomplete.
        return "batch_grader_incomplete"
    lock = _read_json(grader_trial / "lock.json")
    if lock is None:
        return "batch_source_trial_mismatch"
    source = lock.get("source_trial")
    if not isinstance(source, dict):
        return "batch_source_trial_mismatch"
    try:
        source_id = UUID(str(source.get("trial_id")))
    except ValueError:
        return "batch_source_trial_mismatch"
    agent_trial = agent_trials.get(source_id)
    if agent_trial is None:
        return "batch_source_trial_mismatch"
    agent_lock = _read_json(agent_trial / "lock.json")
    if agent_lock is None:
        return "batch_task_digest_mismatch"
    grader_digest = (lock.get("task") or {}).get("digest")
    agent_digest = (agent_lock.get("task") or {}).get("digest")
    source_digest = (source.get("task") or {}).get("digest")
    if (
        not grader_digest
        or grader_digest != agent_digest
        or source_digest != agent_digest
    ):
        return "batch_task_digest_mismatch"
    try:
        grader_manifest = (grader_trial / "artifacts" / "manifest.json").read_bytes()
        agent_manifest = (agent_trial / "artifacts" / "manifest.json").read_bytes()
    except OSError:
        return "batch_source_trial_mismatch"
    if grader_manifest != agent_manifest:
        return "batch_source_trial_mismatch"
    return None


def inspect_batch_runs(
    output_dir: Path | str,
    *,
    expected_platform_job_id: UUID | None,
    trial_ids: Iterable[UUID | None],
) -> dict[UUID | None, FilesystemEvidence]:
    """Classify the grader-phase trials of one Batch run."""
    output = Path(output_dir)
    ids = tuple(dict.fromkeys(trial_ids))
    job_dir = batch_job_dir(output)
    handle = read_batch_handle(job_dir) if job_dir is not None else None

    def refuse(reason: _Reason) -> dict[UUID | None, FilesystemEvidence]:
        return {
            trial_id: FilesystemEvidence("invalid", reason, False) for trial_id in ids
        }

    if job_dir is None or handle is None:
        return refuse("batch_handle_missing")
    if (
        expected_platform_job_id is not None
        and handle.job_id != expected_platform_job_id
    ):
        return refuse("batch_handle_missing")
    if output.name != str(handle.job_id):
        return refuse("batch_handle_missing")

    job_reason = _job_reason(handle, job_dir)
    if job_reason is not None:
        return refuse(job_reason)

    agent_trials = _trial_dirs(
        job_dir / BatchPhase.AGENT.value / LOCAL_JOBS_SUBDIR / str(handle.job_id)
    )
    grader_trials = _trial_dirs(output)
    grader_state = _shim_state_dir(job_dir / BatchPhase.GRADER.value)
    assert grader_state is not None and handle.grader is not None
    receipt_digest = handle.grader.output_digest

    classified: dict[UUID | None, FilesystemEvidence] = {}
    for trial_id in ids:
        if trial_id is None:
            classified[trial_id] = FilesystemEvidence(
                "invalid", "batch_source_trial_mismatch", False
            )
            continue
        cancellation = grader_state / f"{_CANCELLATION_PREFIX}{trial_id}.json"
        try:
            if cancellation.read_bytes() == _CANCELLATION_PAYLOAD:
                classified[trial_id] = FilesystemEvidence(
                    "absent", "trial_cancelled", False
                )
                continue
        except OSError:
            pass
        trial_dir = grader_trials.get(trial_id)
        if trial_dir is None:
            classified[trial_id] = FilesystemEvidence(
                "invalid", "batch_source_trial_mismatch", False
            )
            continue
        reason = _trial_reason(trial_dir, agent_trials)
        if reason is not None:
            classified[trial_id] = FilesystemEvidence("invalid", reason, False)
            continue
        classified[trial_id] = FilesystemEvidence(
            "batch_attested", None, True, receipt_digest
        )
    return classified
