"""R13: child-exit proof and receipt publication survive process loss."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import shutil
import stat
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from reference_receipt_stager import ReferenceRunBinding, stage_reference_run
from sqlalchemy.ext.asyncio import async_sessionmaker

from ge_api.db.tables import CostAttribution, Trial, TrialCriterionResult, TrialReward
from ge_api.services.results import _read_trial_results, ingest_job_result
from ge_core import harbor_runtime
from ge_core.adapters.factory import build_services
from ge_core.adapters.local_runner import LocalHarborRunner
from ge_core.config import Settings
from ge_core.harbor import evidence as harbor_evidence
from ge_core.harbor.evidence import (
    FilesystemEvidence,
    inspect_completed_run,
    reconcile_completed_runs,
)
from ge_core.ports.runner import JobSpec, RunHandle, RunStatus
from ge_worker import store
from ge_worker.service import JobService
from ge_worker.settings import WorkerSettings

FIXTURE = Path(__file__).parent / "data/harbor_criterion_judged_v1"
RECOVERY = FIXTURE / "recovery"
RECEIPT_FORMAT = "ge-platform-receipt-v1"
HANDOFF_FORMAT = "ge-harbor-state-handoff-v1"
AUTHORITY_KEY = "_ge_evidence_authority"
AUTHORITY_REASON_KEY = "_ge_evidence_reason"


def _json_bytes(value: object) -> bytes:
    return (
        json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n"
    ).encode()


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _stage(tmp_path: Path, platform_job_id: UUID):
    destination = tmp_path / "reference-stage"
    output = destination / "output"
    output.mkdir(parents=True)
    identity = output.stat()
    harbor_result = json.loads((RECOVERY / "result.json").read_text())
    binding = ReferenceRunBinding(
        platform_job_id=platform_job_id,
        harbor_job_id=UUID(harbor_result["id"]),
        output_device=identity.st_dev,
        output_inode=identity.st_ino,
        launch_nonce=uuid4(),
    )
    staged = stage_reference_run(
        capture=RECOVERY,
        destination=destination,
        binding=binding,
        hmac_key=bytes(range(32)),
    )
    trial_result = json.loads(next(staged.output_dir.glob("*/result.json")).read_text())
    return staged, binding, UUID(trial_result["id"])


def _refresh_child_digest(state: Path) -> None:
    envelope_path = state / "reference-envelope.json"
    envelope = json.loads(envelope_path.read_text())
    envelope["files"]["child-exit.json"] = _sha256(state / "child-exit.json")
    envelope_path.write_bytes(_json_bytes(envelope))


def _handoff_payload(job_id: UUID, state: Path, launch_nonce: UUID) -> bytes:
    identity = state.stat()
    return _json_bytes(
        {
            "format": HANDOFF_FORMAT,
            "platform_job_id": str(job_id),
            "launch_nonce": str(launch_nonce),
            "state_name": state.name,
            "state_device": identity.st_dev,
            "state_inode": identity.st_ino,
        }
    )


def _expected_receipt(staged, binding: ReferenceRunBinding) -> bytes:
    state = staged.child_exit_path.parent
    return _json_bytes(
        {
            "format": RECEIPT_FORMAT,
            "platform_job_id": str(binding.platform_job_id),
            "launch_nonce": str(binding.launch_nonce),
            "output_device": binding.output_device,
            "output_inode": binding.output_inode,
            "binding_sha256": _sha256(state / "run-binding.json"),
            "journal_sha256": _sha256(state / "end-observation.json"),
            "child_exit_sha256": _sha256(state / "child-exit.json"),
        }
    )


#: R4b activated the untampered control, so an untampered staged run that
#: classifies without refusing is now exactly this. Wherever a test below used
#: the pre-activation placeholder to mean "nothing refused", it asserts this
#: instead -- and asserts the whole triple rather than only the reason, because
#: after activation the authority is the part that carries the claim.
#:
#: ``_classify`` deliberately asserts no Harbor job id, so it still refuses: the
#: activation gate requires that identity to be *claimed*, not merely to be
#: absent from the reasons. That asymmetry is why the ``_classify`` assertions
#: in this file are unchanged while the ``_reconcile`` ones moved.
ATTESTED = FilesystemEvidence("host_attested", None, True)


def _classify(staged, trial_id: UUID) -> FilesystemEvidence:
    return inspect_completed_run(
        staged.output_dir,
        expected_platform_job_id=staged.platform_job_id,
        trial_id=trial_id,
    )


def _reconcile(staged, trial_id: UUID) -> FilesystemEvidence:
    harbor_result = json.loads((staged.output_dir / "result.json").read_text())
    return reconcile_completed_runs(
        staged.output_dir,
        expected_platform_job_id=staged.platform_job_id,
        expected_harbor_job_id=UUID(harbor_result["id"]),
        trial_ids=(trial_id,),
    )[trial_id]


def _write_production_state_harbor(path: Path, marker: Path) -> Path:
    path.write_text(
        f"""#!{sys.executable}
import hashlib
import hmac
import json
import os
import pathlib
import shutil
import sys
import yaml
capture = pathlib.Path({str(RECOVERY)!r})
marker = pathlib.Path({str(marker)!r})
args = sys.argv[1:]
config = yaml.safe_load(pathlib.Path(args[args.index("-c") + 1]).read_text())
output = pathlib.Path(config["jobs_dir"]) / config["job_name"]
shutil.copytree(capture, output)
state = pathlib.Path(args[args.index("--plugin-kwarg") + 1].split("=", 1)[1])
handoff_path = state.parent.parent / ".evidence-state.json"
if handoff_path.exists():
    handoff = json.loads(handoff_path.read_text())
    launch_nonce = handoff["launch_nonce"]
else:
    launch_nonce = json.loads(pathlib.Path("runtime.json").read_text())["run_id"]
key_path = state / "hmac.key"
if not key_path.exists():
    key_path.write_bytes((state / "private-state").read_bytes())
    os.chmod(key_path, 0o600)
key = key_path.read_bytes()
def canonical(value):
    return (json.dumps(value, sort_keys=True, separators=(",", ":")) + "\\n").encode()
def digest(target):
    return hashlib.sha256(target.read_bytes()).hexdigest()
def write_private(target, payload):
    target.write_bytes(payload)
    os.chmod(target, 0o600)
    with target.open("rb") as stream:
        os.fsync(stream.fileno())
def identity(metadata):
    return {{
        "device": metadata.st_dev, "inode": metadata.st_ino,
        "mode": metadata.st_mode, "links": metadata.st_nlink,
        "size": metadata.st_size, "mtime_ns": metadata.st_mtime_ns,
        "ctime_ns": metadata.st_ctime_ns,
    }}
def artifact_mac(relative, file_identity, payload):
    framed = (b"ge-a1a-end-v1\\0" + relative.encode() + b"\\0" +
              canonical(file_identity) + b"\\0" + payload)
    return hmac.new(key, framed, hashlib.sha256).hexdigest()
root_result = json.loads((output / "result.json").read_text())
output_identity = output.stat()
binding = {{
    "format": "ge-reference-harbor-envelope-v1",
    "platform_job_id": config["job_name"],
    "harbor_job_id": root_result["id"],
    "output_device": output_identity.st_dev,
    "output_inode": output_identity.st_ino,
    "launch_nonce": launch_nonce,
    "receipt_digest": None,
}}
write_private(state / "run-binding.json", canonical(binding))
observations = []
for result_path in sorted(output.glob("*/result.json")):
    trial = json.loads(result_path.read_text())
    trial_name = trial["trial_name"]
    artifacts = []
    for name in ("reward.json", "reward-details.json", "reward-errors.json"):
        artifact = output / trial_name / "verifier" / name
        if not artifact.exists():
            continue
        relative = artifact.relative_to(output).as_posix()
        file_identity = identity(artifact.lstat())
        payload = artifact.read_bytes()
        artifacts.append({{
            "relative_path": relative,
            "identity": file_identity,
            "hmac_sha256": artifact_mac(relative, file_identity, payload),
        }})
    observations.append({{
        "trial_id": trial["id"], "trial_name": trial_name,
        "scope": {{"ordinal": None, "step_name": None}},
        "result_sha256": digest(result_path),
        "lock_sha256": digest(result_path.parent / "lock.json"),
        "artifacts": artifacts,
    }})
    # What the shim writes on the rotation success path. This executable stands
    # in for a launched Harbor that rotated the verifier scope before grading.
    verifier_dir = output / trial_name / "verifier"
    if verifier_dir.is_dir():
        verifier_identity = verifier_dir.stat()
        write_private(
            state / ("rotation-status-" + trial["id"] + ".json"),
            canonical({{
                "format": "ge-harbor-verifier-rotation-v1",
                "trial_id": trial["id"],
                "trial_name": trial_name,
                "quarantine_name": "verifier-quarantine-" + trial["id"],
                "verifier_device": verifier_identity.st_dev,
                "verifier_inode": verifier_identity.st_ino,
            }}),
        )
journal = {{
    "format": "ge-reference-harbor-envelope-v1",
    "binding_sha256": digest(state / "run-binding.json"),
    "observations": observations,
}}
write_private(state / "end-observation.json", canonical(journal))
envelope = {{
    "format": "ge-reference-harbor-envelope-v1",
    "files": {{name: digest(state / name) for name in
              ("run-binding.json", "hmac.key", "end-observation.json")}},
}}
write_private(state / "reference-envelope.json", canonical(envelope))
with marker.open("a") as stream:
    stream.write("x")
"""
    )
    path.chmod(0o755)
    return path


async def _relational_counts(session) -> tuple[int, ...]:
    counts: list[int] = []
    for table in (Trial, TrialReward, TrialCriterionResult, CostAttribution):
        value = await session.scalar(sa.select(sa.func.count()).select_from(table))
        counts.append(int(value or 0))
    return tuple(counts)


def test_r13_kill_before_child_exit_proof_is_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A dead supervisor cannot turn an unproved exit into recoverable evidence."""
    monkeypatch.setattr(
        harbor_evidence._RealOps,  # noqa: SLF001 - deterministic provider absence
        "provider_session_state",
        lambda _self, _session_id: "absent",
    )
    staged, _, trial_id = _stage(tmp_path, uuid4())
    staged.child_exit_path.unlink()

    assert _classify(staged, trial_id) == FilesystemEvidence(
        "invalid", "child_exit_unproven", False
    )
    state = staged.child_exit_path.parent
    assert not (state / ".receipt.json.tmp").exists()
    assert not (state / "receipt.json").exists()


def test_r13_restart_after_proof_publishes_receipt_without_relaunch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Proof is sufficient durable input; recovery never needs another Harbor run."""
    monkeypatch.setattr(
        harbor_evidence._RealOps,  # noqa: SLF001 - deterministic provider absence
        "provider_session_state",
        lambda _self, _session_id: "absent",
    )
    staged, binding, trial_id = _stage(tmp_path, uuid4())
    state = staged.child_exit_path.parent

    assert _classify(staged, trial_id) == FilesystemEvidence(
        "invalid", "verifier_isolation_unproven", False
    )
    assert not (state / "receipt.json").exists()
    assert _reconcile(staged, trial_id) == ATTESTED
    assert (state / "receipt.json").read_bytes() == _expected_receipt(staged, binding)
    assert not (state / ".receipt.json.tmp").exists()


def test_r13_supervisor_proof_schema_is_consumable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        harbor_evidence._RealOps,  # noqa: SLF001 - deterministic provider absence
        "provider_session_state",
        lambda _self, _session_id: "absent",
    )
    staged, binding, trial_id = _stage(tmp_path, uuid4())
    state = staged.child_exit_path.parent
    staged.child_exit_path.unlink()
    monkeypatch.setattr(
        harbor_runtime,
        "read_runtime_record",
        lambda _path: harbor_runtime.RuntimeRecord(
            run_id=str(binding.launch_nonce),
            pid=4242,
            pgid=4242,
            start_identity="test-kernel-start-identity",
        ),
    )

    harbor_runtime.write_child_exit_proof(
        staged.child_exit_path,
        runtime_state_path=tmp_path / "runtime.json",
        run_id=str(binding.launch_nonce),
        platform_job_id=binding.platform_job_id,
        child_pid=4242,
        exit_code=0,
    )
    _refresh_child_digest(state)

    assert _reconcile(staged, trial_id) == ATTESTED
    assert (state / "receipt.json").is_file()


def test_r13_signal_killed_child_cannot_publish_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        harbor_evidence._RealOps,  # noqa: SLF001 - deterministic provider absence
        "provider_session_state",
        lambda _self, _session_id: "absent",
    )
    staged, _, trial_id = _stage(tmp_path, uuid4())
    state = staged.child_exit_path.parent
    key = (state / "hmac.key").read_bytes()
    proof = json.loads(staged.child_exit_path.read_text())
    proof["exit_code"] = -9
    unsigned = {
        field: value for field, value in proof.items() if field != "hmac_sha256"
    }
    proof["hmac_sha256"] = hmac.new(
        key, _json_bytes(unsigned), hashlib.sha256
    ).hexdigest()
    staged.child_exit_path.write_bytes(_json_bytes(proof))
    _refresh_child_digest(state)

    assert _reconcile(staged, trial_id) == FilesystemEvidence(
        "invalid", "child_exit_unproven", False
    )
    assert not (state / "receipt.json").exists()


@pytest.mark.parametrize("temp_state", ["fsynced", "partial"])
def test_r13_restart_after_receipt_temp_finishes_atomic_publish(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, temp_state: str
) -> None:
    """Complete and interrupted temp writes both converge without byte loss."""
    monkeypatch.setattr(
        harbor_evidence._RealOps,  # noqa: SLF001 - deterministic provider absence
        "provider_session_state",
        lambda _self, _session_id: "absent",
    )
    staged, binding, trial_id = _stage(tmp_path, uuid4())
    state = staged.child_exit_path.parent
    temporary = state / ".receipt.json.tmp"
    expected = _expected_receipt(staged, binding)
    staged_payload = expected if temp_state == "fsynced" else expected[:18]
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.write(descriptor, staged_payload)
        os.fsync(descriptor)
    finally:
        os.close(descriptor)

    assert _classify(staged, trial_id) == FilesystemEvidence(
        "invalid", "verifier_isolation_unproven", False
    )
    assert not (state / "receipt.json").exists()
    assert _reconcile(staged, trial_id) == ATTESTED
    assert (state / "receipt.json").read_bytes() == expected
    assert not temporary.exists()
    rejected = list(state.glob(".receipt.rejected-*"))
    assert [path.read_bytes() for path in rejected] == (
        [] if temp_state == "fsynced" else [staged_payload]
    )


def test_r17a_restart_repairs_no_replace_publish_link_without_overwrite(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        harbor_evidence._RealOps,  # noqa: SLF001 - deterministic provider absence
        "provider_session_state",
        lambda _self, _session_id: "absent",
    )
    staged, binding, trial_id = _stage(tmp_path, uuid4())
    state = staged.child_exit_path.parent
    expected = _expected_receipt(staged, binding)
    temporary = state / ".receipt.json.tmp"
    temporary.write_bytes(expected)
    os.chmod(temporary, 0o600)
    receipt = state / "receipt.json"
    os.link(temporary, receipt)
    assert receipt.stat().st_nlink == temporary.stat().st_nlink == 2

    evidence = _reconcile(staged, trial_id)
    assert (evidence.authority, evidence.reason) == ("host_attested", None)
    assert evidence.receipt_digest == hashlib.sha256(expected).hexdigest()

    assert receipt.read_bytes() == expected
    assert receipt.stat().st_nlink == 1
    assert not temporary.exists()

    monkeypatch.setattr(
        harbor_evidence._ObservationRotationCore,  # noqa: SLF001 - replay fault
        "_publish_receipt",
        lambda _self, _state, _payload: (None, "receipt_reconciliation_failed"),
    )
    failed_replay = _reconcile(staged, trial_id)
    assert failed_replay.reason == "receipt_reconciliation_failed"
    assert failed_replay.receipt_digest == hashlib.sha256(expected).hexdigest()


@pytest.mark.parametrize("temp_state", ["matching", "conflicting"])
def test_r13_published_receipt_settles_coexisting_temp_idempotently(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, temp_state: str
) -> None:
    monkeypatch.setattr(
        harbor_evidence._RealOps,  # noqa: SLF001 - deterministic provider absence
        "provider_session_state",
        lambda _self, _session_id: "absent",
    )
    staged, binding, trial_id = _stage(tmp_path, uuid4())
    state = staged.child_exit_path.parent
    expected = _expected_receipt(staged, binding)
    assert _reconcile(staged, trial_id) == ATTESTED
    receipt = state / "receipt.json"
    assert receipt.read_bytes() == expected
    temporary = state / ".receipt.json.tmp"
    temp_payload = expected if temp_state == "matching" else b"conflicting-temp\n"
    temporary.write_bytes(temp_payload)
    os.chmod(temporary, 0o600)

    # Read-only inspection claims no Harbor identity, so it refuses either way
    # and its reason is the pre-activation placeholder for the matching arm.
    expected_reason = (
        "verifier_isolation_unproven"
        if temp_state == "matching"
        else "receipt_temp_conflict"
    )
    # Reconciliation does claim it, so the matching arm is the activated control
    # and only the conflicting arm still refuses.
    expected_reconciled = (
        ATTESTED
        if temp_state == "matching"
        else FilesystemEvidence("invalid", "receipt_temp_conflict", False)
    )
    assert _classify(staged, trial_id).reason == expected_reason
    assert temporary.exists()  # read-only inspection never settles receipt state
    assert _reconcile(staged, trial_id) == expected_reconciled

    assert receipt.read_bytes() == expected
    assert temporary.exists() is (temp_state == "conflicting")
    if temporary.exists():
        assert temporary.read_bytes() == temp_payload
    assert not list(state.glob(".receipt.rejected-*"))

    assert _reconcile(staged, trial_id) == expected_reconciled
    assert receipt.read_bytes() == expected
    assert temporary.exists() is (temp_state == "conflicting")


def test_r13_published_receipt_without_temp_is_stable_across_state_mode_drift(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        harbor_evidence._RealOps,  # noqa: SLF001 - deterministic provider absence
        "provider_session_state",
        lambda _self, _session_id: "absent",
    )
    staged, _, trial_id = _stage(tmp_path, uuid4())
    state = staged.child_exit_path.parent
    assert _reconcile(staged, trial_id) == ATTESTED
    canonical = (state / "receipt.json").read_bytes()
    os.chmod(state, 0o750)

    # The published receipt is stable across the drift, but trust is not: a
    # state directory that stopped being owner-only can no longer vouch for the
    # key that signed the observations, so R4b's gate withholds attestation
    # while R13's canonical bytes stay exactly as published.
    assert _reconcile(staged, trial_id) == FilesystemEvidence(
        "invalid", "verifier_isolation_unproven", False
    )
    assert (state / "receipt.json").read_bytes() == canonical
    assert not (state / ".receipt.json.tmp").exists()


def test_r13_published_temp_fsync_failure_is_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        harbor_evidence._RealOps,  # noqa: SLF001 - deterministic provider absence
        "provider_session_state",
        lambda _self, _session_id: "absent",
    )
    staged, _, trial_id = _stage(tmp_path, uuid4())
    state = staged.child_exit_path.parent
    assert _reconcile(staged, trial_id) == ATTESTED
    canonical = (state / "receipt.json").read_bytes()
    temporary = state / ".receipt.json.tmp"
    temporary.write_bytes(canonical)
    os.chmod(temporary, 0o600)
    real_fsync = harbor_evidence.os.fsync

    def fail_directory_fsync(descriptor: int) -> None:
        if stat.S_ISDIR(os.fstat(descriptor).st_mode):
            raise OSError("scripted directory fsync failure")
        real_fsync(descriptor)

    monkeypatch.setattr(harbor_evidence.os, "fsync", fail_directory_fsync)

    assert _reconcile(staged, trial_id).reason == "receipt_reconciliation_failed"
    assert (state / "receipt.json").read_bytes() == canonical


def test_r13_unsafe_fifo_temp_is_opened_nonblocking_and_quarantined(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        harbor_evidence._RealOps,  # noqa: SLF001 - deterministic provider absence
        "provider_session_state",
        lambda _self, _session_id: "absent",
    )
    staged, _, trial_id = _stage(tmp_path, uuid4())
    state = staged.child_exit_path.parent
    assert _reconcile(staged, trial_id) == ATTESTED
    canonical = (state / "receipt.json").read_bytes()
    temporary = state / ".receipt.json.tmp"
    os.mkfifo(temporary, 0o600)
    real_open = harbor_evidence.os.open

    def require_nonblocking_temp(path, flags, *args, **kwargs):
        if path == ".receipt.json.tmp":
            assert flags & os.O_NONBLOCK
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(harbor_evidence.os, "open", require_nonblocking_temp)

    assert _reconcile(staged, trial_id) == ATTESTED
    assert (state / "receipt.json").read_bytes() == canonical
    assert not temporary.exists()
    [rejected] = state.glob(".receipt.rejected-*")
    assert stat.S_ISFIFO(rejected.lstat().st_mode)


async def test_r13_local_runner_private_state_publishes_and_reuses_receipt(
    session, users, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        harbor_evidence._RealOps,  # noqa: SLF001 - deterministic provider absence
        "provider_session_state",
        lambda _self, _session_id: "absent",
    )
    job = await store.enqueue(
        session,
        harbor_job_config={"agents": [{"name": "nop"}]},
        submitted_by="dev-contributor",
        environment="docker",
    )
    marker = tmp_path / "agent-attempts"
    harbor = _write_production_state_harbor(tmp_path / "harbor", marker)
    runner = LocalHarborRunner(tmp_path / "work", harbor_bin=str(harbor))
    handle = await runner.submit(
        JobSpec(
            job_id=job.job_id,
            harbor_job_config={"agents": [{"name": "nop"}]},
            environment="docker",
        )
    )
    deadline = asyncio.get_running_loop().time() + 10
    while True:
        terminal = await runner.status(handle)
        if terminal.status in (RunStatus.SUCCEEDED, RunStatus.FAILED):
            break
        assert asyncio.get_running_loop().time() < deadline
        await asyncio.sleep(0.02)

    assert terminal.status is RunStatus.SUCCEEDED
    assert terminal.output_dir is not None
    output = terminal.output_dir
    handoff_path = runner.job_dir(job.job_id) / ".evidence-state.json"
    handoff = json.loads(handoff_path.read_text())
    state = runner.job_dir(job.job_id) / "evidence" / handoff["state_name"]
    assert (state / "child-exit.json").is_file()
    assert not list(output.rglob("child-exit.json"))
    harbor_result = json.loads((output / "result.json").read_text())
    [read_only] = _read_trial_results(output).candidates
    assert read_only.evidence.authority == "invalid"
    assert read_only.evidence.reason == "verifier_isolation_unproven"
    assert read_only.evidence.reward_details is None
    assert not (state / "receipt.json").exists()

    first = await ingest_job_result(
        session,
        job.job_id,
        harbor_result,
        submitted_by=job.submitted_by,
        output_dir=output,
    )
    receipt = state / "receipt.json"
    receipt_bytes = receipt.read_bytes()
    counts = await _relational_counts(session)
    second = await ingest_job_result(
        session,
        job.job_id,
        harbor_result,
        submitted_by=job.submitted_by,
        output_dir=output,
    )

    assert first.n_trials == second.n_trials == 1
    assert first.quarantined == second.quarantined == ()
    assert marker.read_text() == "x"
    assert receipt.read_bytes() == receipt_bytes
    assert await _relational_counts(session) == counts
    trial = await session.scalar(sa.select(Trial).where(Trial.job_id == job.job_id))
    assert trial is not None
    assert trial.harbor_payload[AUTHORITY_KEY] == "host_attested"
    assert AUTHORITY_REASON_KEY not in trial.harbor_payload
    # The activated run is the one whose sidecars may be believed, so the rows
    # exist here -- and idempotent replay above already pinned that the second
    # ingest neither added nor changed any of them.
    assert list(
        await session.scalars(
            sa.select(TrialCriterionResult).where(
                TrialCriterionResult.trial_id == trial.trial_id
            )
        )
    )
    assert not list(output.rglob("receipt.json"))


@pytest.mark.parametrize(
    "state_variant",
    [
        "valid",
        "missing",
        "ambiguous",
        "symlink",
        "hardlink",
        "traversal",
        "identity",
        "nonce",
        "fifo",
    ],
)
async def test_r13_local_state_handoff_failure_is_aggregate_only_invalid(
    session,
    users,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    state_variant: str,
) -> None:
    job = await store.enqueue(
        session,
        harbor_job_config=json.loads((RECOVERY / "lock.json").read_text()),
        submitted_by="dev-contributor",
        environment="docker",
    )
    job_root = tmp_path / str(job.job_id)
    output = job_root / "jobs" / str(job.job_id)
    output.parent.mkdir(parents=True)
    shutil.copytree(RECOVERY, output)
    evidence = job_root / "evidence"
    evidence.mkdir(mode=0o700)
    state = evidence / (".harbor-state-" + "1" * 32)
    state.mkdir(mode=0o700)
    trial_id = UUID(json.loads(next(output.glob("*/result.json")).read_text())["id"])
    cancellation = state / f"cancellation-status-{trial_id}.json"
    cancellation.write_bytes(b'{"authority":"absent","reason":"trial_cancelled"}\n')
    os.chmod(cancellation, 0o600)
    handoff = job_root / ".evidence-state.json"
    payload = _handoff_payload(job.job_id, state, uuid4())
    if state_variant == "valid":
        handoff.write_bytes(payload)
        os.chmod(handoff, 0o600)
    elif state_variant == "ambiguous":
        (evidence / (".harbor-state-" + "2" * 32)).mkdir(mode=0o700)
    elif state_variant == "symlink":
        outside = tmp_path / "outside-handoff.json"
        outside.write_bytes(payload)
        handoff.symlink_to(outside)
    elif state_variant == "hardlink":
        handoff.write_bytes(payload)
        os.chmod(handoff, 0o600)
        os.link(handoff, tmp_path / "second-handoff-link")
    elif state_variant in {"traversal", "identity"}:
        value = json.loads(payload)
        if state_variant == "traversal":
            value["state_name"] = "../outside-state"
        else:
            value["state_inode"] += 1
        handoff.write_bytes(_json_bytes(value))
        os.chmod(handoff, 0o600)
    elif state_variant == "nonce":
        handoff.write_bytes(payload)
        os.chmod(handoff, 0o600)
        (state / "run-binding.json").write_bytes(
            _json_bytes({"launch_nonce": str(uuid4())})
        )
    elif state_variant == "fifo":
        os.mkfifo(handoff, 0o600)
        real_open = harbor_evidence.os.open

        def require_nonblocking(path, flags, *args, **kwargs):
            if path == handoff:
                assert flags & os.O_NONBLOCK
            return real_open(path, flags, *args, **kwargs)

        monkeypatch.setattr(harbor_evidence.os, "open", require_nonblocking)
    else:
        assert state_variant == "missing"

    harbor_result = json.loads((output / "result.json").read_text())
    summary = await ingest_job_result(
        session,
        job.job_id,
        harbor_result,
        submitted_by=job.submitted_by,
        output_dir=output,
    )

    assert summary.n_trials == 1
    assert summary.quarantined == ()
    trial = await session.scalar(sa.select(Trial).where(Trial.job_id == job.job_id))
    assert trial is not None
    expected_authority = "absent" if state_variant == "valid" else "invalid"
    expected_reason = (
        "trial_cancelled" if state_variant == "valid" else "verifier_isolation_unproven"
    )
    assert trial.harbor_payload[AUTHORITY_KEY] == expected_authority
    assert trial.harbor_payload[AUTHORITY_REASON_KEY] == expected_reason
    assert not list(
        await session.scalars(
            sa.select(TrialCriterionResult).where(
                TrialCriterionResult.trial_id == trial.trial_id
            )
        )
    )
    reward_dimensions = set(
        await session.scalars(
            sa.select(TrialReward.dimension).where(
                TrialReward.trial_id == trial.trial_id
            )
        )
    )
    assert reward_dimensions == (
        set() if state_variant == "valid" else {"quality", "real_zero"}
    )


@pytest.mark.parametrize("basis", ["rotated", "shared", "neither", "judged"])
async def test_a_docker_lane_zero_the_judge_never_scored_is_labelled_no_answer(
    session, users, tmp_path: Path, basis: str
) -> None:
    """A zero means the answer was judged wrong; a run the judge never scored is
    labelled instead, when the verifier folder's files can be the grader's own."""
    from ge_core.harbor.attempt_outcome import NO_ANSWER, SCORE_REASON_KEY

    job = await store.enqueue(
        session,
        harbor_job_config=json.loads((RECOVERY / "lock.json").read_text()),
        submitted_by="dev-contributor",
        environment="docker",
    )
    job_root = tmp_path / str(job.job_id)
    output = job_root / "jobs" / str(job.job_id)
    output.parent.mkdir(parents=True)
    shutil.copytree(RECOVERY, output)
    # `_prepare_harbor_plugin` writes the handoff and one state file, `hmac.key`.
    evidence = job_root / "evidence"
    evidence.mkdir(mode=0o700)
    state = evidence / (".harbor-state-" + "1" * 32)
    state.mkdir(mode=0o700)
    (state / "hmac.key").write_bytes(bytes(range(32)))
    os.chmod(state / "hmac.key", 0o600)
    handoff = job_root / ".evidence-state.json"
    handoff.write_bytes(_handoff_payload(job.job_id, state, uuid4()))
    os.chmod(handoff, 0o600)
    trial_dir = next(output.glob("*/result.json")).parent
    trial_result = json.loads((trial_dir / "result.json").read_text())
    if basis == "shared":
        trial_result["verifier_environment_mode"] = "shared"
    if basis != "judged":
        # `judged` keeps the capture as recorded: real criteria and a scored zero.
        trial_result["verifier_result"]["rewards"] = {"quality": 0.0}
        (trial_dir / "verifier" / "reward.json").write_text('{"quality": 0.0}')
        unjudged = {
            "score": 0.0,
            "criteria": [],
            "note": "no agent output; judge not invoked",
        }
        (trial_dir / "verifier" / "reward-details.json").write_text(
            json.dumps({"quality": [unjudged]})
        )
    (trial_dir / "result.json").write_text(json.dumps(trial_result))
    if basis in {"rotated", "judged"}:
        # The shim's `_record_rotation` receipt for the folder it put in place.
        identity = (trial_dir / "verifier").stat()
        receipt = state / f"rotation-status-{trial_result['id']}.json"
        receipt.write_bytes(
            _json_bytes(
                {
                    "format": "ge-harbor-verifier-rotation-v1",
                    "trial_id": trial_result["id"],
                    "trial_name": trial_dir.name,
                    "quarantine_name": f"verifier-quarantine-{trial_result['id']}",
                    "verifier_device": identity.st_dev,
                    "verifier_inode": identity.st_ino,
                }
            )
        )
        os.chmod(receipt, 0o600)

    summary = await ingest_job_result(
        session,
        job.job_id,
        json.loads((output / "result.json").read_text()),
        submitted_by=job.submitted_by,
        output_dir=output,
    )

    assert summary.n_trials == 1
    trial = await session.scalar(sa.select(Trial).where(Trial.job_id == job.job_id))
    assert trial is not None
    assert trial.harbor_payload[AUTHORITY_KEY] == "invalid"
    assert trial.harbor_payload[AUTHORITY_REASON_KEY] == "verifier_isolation_unproven"
    # Neither basis: the files may be the agent's, so they are not read (R4a).
    # A zero the judge did score stays a graded zero.
    assert trial.harbor_payload.get(SCORE_REASON_KEY) == (
        None if basis in {"neither", "judged"} else NO_ANSWER
    )
    criteria = list(
        await session.scalars(
            sa.select(TrialCriterionResult).where(
                TrialCriterionResult.trial_id == trial.trial_id
            )
        )
    )
    assert bool(criteria) is (basis == "judged")


def test_a_rotation_receipt_that_is_not_a_private_file_is_refused_unread(
    tmp_path: Path,
) -> None:
    """A FIFO where the receipt should be is refused before it is opened, so a
    worker reading terminal evidence cannot be parked on it."""
    import threading

    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    trial_id = uuid4()
    fifo = state / f"rotation-status-{trial_id}.json"
    os.mkfifo(fifo, 0o600)
    answers: list[bool] = []
    reader = threading.Thread(
        target=lambda: answers.append(
            harbor_evidence._rotated_before_grading(state, tmp_path, trial_id)  # noqa: SLF001
        ),
        daemon=True,
    )
    reader.start()
    reader.join(timeout=5)
    parked = reader.is_alive()
    if parked:
        # Release a reader the old code left blocked in open().
        os.close(os.open(fifo, os.O_WRONLY | os.O_NONBLOCK))
        reader.join(timeout=5)

    assert not parked
    assert answers == [False]


class _NoRelaunchRunner(LocalHarborRunner):
    def __init__(self, work_dir: Path) -> None:
        super().__init__(work_dir)
        self.submissions: list[JobSpec] = []

    async def submit(self, spec: JobSpec) -> RunHandle:
        self.submissions.append(spec)
        raise AssertionError("terminal evidence recovery must not relaunch Harbor")


@pytest.mark.parametrize(
    ("failure_reason", "expected_reason"),
    [
        ("child_exit_unproven", "child_exit_unproven"),
        ("conflicting_receipt", "receipt_bytes_conflict"),
    ],
)
async def test_r13_worker_persists_fail_closed_aggregate_without_sidecars(
    session,
    users,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure_reason: str,
    expected_reason: str,
) -> None:
    monkeypatch.setattr(
        harbor_evidence._RealOps,  # noqa: SLF001 - deterministic provider absence
        "provider_session_state",
        lambda _self, _session_id: "absent",
    )
    job = await store.enqueue(
        session,
        harbor_job_config=json.loads((RECOVERY / "lock.json").read_text()),
        submitted_by="dev-contributor",
        environment="docker",
    )
    staged, _, trial_id = _stage(tmp_path, job.job_id)
    state = staged.child_exit_path.parent
    if failure_reason == "child_exit_unproven":
        staged.child_exit_path.unlink()
    else:
        receipt = state / "receipt.json"
        receipt.write_bytes(b"conflicting-canonical-receipt\n")
        os.chmod(receipt, 0o600)

    job.status = RunStatus.RUNNING
    job.terminal_status = RunStatus.SUCCEEDED
    job.external_ref = f"dead-supervisor-{failure_reason}"
    job.output_dir = str(staged.output_dir)
    await session.flush()

    runner = _NoRelaunchRunner(tmp_path / "runner-work")
    service = JobService(
        async_sessionmaker(session.bind, expire_on_commit=False),
        replace(build_services(Settings()), runner=runner),
        WorkerSettings(),
    )
    outcome = await service.poll(session, job)

    assert outcome.status is RunStatus.SUCCEEDED
    assert outcome.ingested is not None
    assert outcome.ingested.n_trials == 1
    assert outcome.ingested.quarantined == ()
    assert runner.submissions == []
    trial = await session.get(Trial, trial_id)
    assert trial is not None
    assert trial.harbor_payload[AUTHORITY_KEY] == "invalid"
    assert trial.harbor_payload[AUTHORITY_REASON_KEY] == expected_reason
    assert "host_attested" not in json.dumps(trial.harbor_payload, sort_keys=True)
    criterion_count = await session.scalar(
        sa.select(sa.func.count())
        .select_from(TrialCriterionResult)
        .where(TrialCriterionResult.trial_id == trial_id)
    )
    rewards = set(
        (
            await session.execute(
                sa.select(TrialReward.dimension, TrialReward.value).where(
                    TrialReward.trial_id == trial_id
                )
            )
        ).all()
    )
    assert criterion_count == 0
    assert rewards == {("quality", 0.25), ("real_zero", 0.0)}


@pytest.mark.parametrize("restart_state", ["proof", "temp", "published"])
async def test_r13_later_restart_ingests_once_without_relaunch(
    session,
    users,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    restart_state: str,
) -> None:
    """Every post-proof restart converges and relational replay is idempotent."""
    monkeypatch.setattr(
        harbor_evidence._RealOps,  # noqa: SLF001 - deterministic provider absence
        "provider_session_state",
        lambda _self, _session_id: "absent",
    )
    job = await store.enqueue(
        session,
        harbor_job_config=json.loads((RECOVERY / "lock.json").read_text()),
        submitted_by="dev-contributor",
        environment="docker",
    )
    staged, binding, trial_id = _stage(tmp_path, job.job_id)
    state = staged.child_exit_path.parent
    expected_receipt = _expected_receipt(staged, binding)
    if restart_state == "temp":
        descriptor = os.open(
            state / ".receipt.json.tmp", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600
        )
        try:
            os.write(descriptor, expected_receipt)
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    elif restart_state == "published":
        assert _reconcile(staged, trial_id) == ATTESTED
        assert (state / "receipt.json").read_bytes() == expected_receipt
    else:
        assert restart_state == "proof"
        assert not (state / ".receipt.json.tmp").exists()
        assert not (state / "receipt.json").exists()
    assert await session.scalar(sa.select(sa.func.count()).select_from(Trial)) == 0

    job.status = RunStatus.RUNNING
    job.terminal_status = RunStatus.SUCCEEDED
    job.external_ref = f"dead-supervisor-after-{restart_state}"
    job.output_dir = str(staged.output_dir)
    await session.flush()

    runner = _NoRelaunchRunner(tmp_path / "runner-work")
    services = replace(build_services(Settings()), runner=runner)
    service = JobService(
        async_sessionmaker(session.bind, expire_on_commit=False),
        services,
        WorkerSettings(),
    )
    outcome = await service.poll(session, job)
    await session.commit()

    assert outcome.status is RunStatus.SUCCEEDED
    assert runner.submissions == []
    assert (state / "receipt.json").read_bytes() == expected_receipt

    trial = await session.get(Trial, trial_id)
    assert trial is not None
    # Recovery converges on the same classification from every restart point,
    # which after R4b is the activated one. What this rung owns is that it
    # converges without relaunching and that replay changes no row.
    assert trial.harbor_payload[AUTHORITY_KEY] == "host_attested"
    assert AUTHORITY_REASON_KEY not in trial.harbor_payload

    counts_before = await _relational_counts(session)
    harbor_result: dict[str, Any] = json.loads(
        (staged.output_dir / "result.json").read_text()
    )
    await ingest_job_result(
        session,
        job.job_id,
        harbor_result,
        submitted_by=job.submitted_by,
        output_dir=str(staged.output_dir),
    )
    await session.flush()
    counts_after = await _relational_counts(session)

    assert counts_after == counts_before
    assert runner.submissions == []
    assert (state / "receipt.json").read_bytes() == expected_receipt
