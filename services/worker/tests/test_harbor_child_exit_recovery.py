"""R13: child-exit proof and receipt publication survive process loss."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import stat
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from reference_receipt_stager import ReferenceRunBinding, stage_reference_run
from sqlalchemy.ext.asyncio import async_sessionmaker

from ge_api.db.tables import CostAttribution, Trial, TrialCriterionResult, TrialReward
from ge_api.services.results import ingest_job_result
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


def _classify(staged, trial_id: UUID) -> FilesystemEvidence:
    return inspect_completed_run(
        staged.output_dir,
        expected_platform_job_id=staged.platform_job_id,
        trial_id=trial_id,
    )


def _reconcile(staged, trial_id: UUID) -> FilesystemEvidence:
    return reconcile_completed_runs(
        staged.output_dir,
        expected_platform_job_id=staged.platform_job_id,
        trial_ids=(trial_id,),
    )[trial_id]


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
    assert _reconcile(staged, trial_id).reason == "verifier_isolation_unproven"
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

    assert _reconcile(staged, trial_id).reason == "verifier_isolation_unproven"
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
    assert _reconcile(staged, trial_id).reason == "verifier_isolation_unproven"
    assert (state / "receipt.json").read_bytes() == expected
    assert not temporary.exists()
    rejected = list(state.glob(".receipt.rejected-*"))
    assert [path.read_bytes() for path in rejected] == (
        [] if temp_state == "fsynced" else [staged_payload]
    )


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
    assert _reconcile(staged, trial_id).reason == "verifier_isolation_unproven"
    receipt = state / "receipt.json"
    assert receipt.read_bytes() == expected
    temporary = state / ".receipt.json.tmp"
    temp_payload = expected if temp_state == "matching" else b"conflicting-temp\n"
    temporary.write_bytes(temp_payload)
    os.chmod(temporary, 0o600)

    assert _reconcile(staged, trial_id).reason == "verifier_isolation_unproven"

    assert receipt.read_bytes() == expected
    assert not temporary.exists()
    rejected = list(state.glob(".receipt.rejected-*"))
    assert [path.read_bytes() for path in rejected] == (
        [] if temp_state == "matching" else [temp_payload]
    )
    rejected_names = [path.name for path in rejected]

    assert _reconcile(staged, trial_id).reason == "verifier_isolation_unproven"
    assert receipt.read_bytes() == expected
    assert not temporary.exists()
    assert [path.name for path in state.glob(".receipt.rejected-*")] == rejected_names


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
    assert _reconcile(staged, trial_id).reason == "verifier_isolation_unproven"
    canonical = (state / "receipt.json").read_bytes()
    os.chmod(state, 0o750)

    assert _reconcile(staged, trial_id).reason == "verifier_isolation_unproven"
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
    assert _reconcile(staged, trial_id).reason == "verifier_isolation_unproven"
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
    assert _reconcile(staged, trial_id).reason == "verifier_isolation_unproven"
    canonical = (state / "receipt.json").read_bytes()
    temporary = state / ".receipt.json.tmp"
    os.mkfifo(temporary, 0o600)
    real_open = harbor_evidence.os.open

    def require_nonblocking_temp(path, flags, *args, **kwargs):
        if path == ".receipt.json.tmp":
            assert flags & os.O_NONBLOCK
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(harbor_evidence.os, "open", require_nonblocking_temp)

    assert _reconcile(staged, trial_id).reason == "verifier_isolation_unproven"
    assert (state / "receipt.json").read_bytes() == canonical
    assert not temporary.exists()
    [rejected] = state.glob(".receipt.rejected-*")
    assert stat.S_ISFIFO(rejected.lstat().st_mode)


class _NoRelaunchRunner(LocalHarborRunner):
    def __init__(self, work_dir: Path) -> None:
        super().__init__(work_dir)
        self.submissions: list[JobSpec] = []

    async def submit(self, spec: JobSpec) -> RunHandle:
        self.submissions.append(spec)
        raise AssertionError("terminal evidence recovery must not relaunch Harbor")


@pytest.mark.parametrize(
    "failure_reason", ["child_exit_unproven", "receipt_reconciliation_failed"]
)
async def test_r13_worker_persists_fail_closed_aggregate_without_sidecars(
    session,
    users,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure_reason: str,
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
    job.lease_token = uuid4()
    job.lease_expires_at = datetime.now(UTC) + timedelta(minutes=1)
    await session.flush()

    runner = _NoRelaunchRunner(tmp_path / "runner-work")
    service = JobService(
        async_sessionmaker(session.bind, expire_on_commit=False),
        replace(build_services(Settings()), runner=runner),
        WorkerSettings(lease_seconds=60),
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
    assert trial.harbor_payload[AUTHORITY_REASON_KEY] == failure_reason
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
async def test_r13_later_restart_ingests_once_without_relaunch_or_trust(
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
        assert _reconcile(staged, trial_id).reason == "verifier_isolation_unproven"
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
    job.lease_token = uuid4()
    job.lease_expires_at = datetime.now(UTC) + timedelta(minutes=1)
    await session.flush()

    runner = _NoRelaunchRunner(tmp_path / "runner-work")
    services = replace(build_services(Settings()), runner=runner)
    service = JobService(
        async_sessionmaker(session.bind, expire_on_commit=False),
        services,
        WorkerSettings(lease_seconds=60),
    )
    outcome = await service.poll(session, job)
    await session.commit()

    assert outcome.status is RunStatus.SUCCEEDED
    assert runner.submissions == []
    assert (state / "receipt.json").read_bytes() == expected_receipt

    trial = await session.get(Trial, trial_id)
    assert trial is not None
    assert trial.harbor_payload[AUTHORITY_KEY] == "invalid"
    assert trial.harbor_payload[AUTHORITY_REASON_KEY] == "verifier_isolation_unproven"
    assert "host_attested" not in json.dumps(trial.harbor_payload, sort_keys=True)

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
