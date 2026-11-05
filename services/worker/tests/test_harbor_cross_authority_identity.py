"""R15a: cross-authority identity drift stays aggregate-only and ineligible."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import shutil
from dataclasses import replace
from pathlib import Path
from typing import Any, Literal
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from reference_receipt_stager import ReferenceRunBinding, stage_reference_run
from sqlalchemy.ext.asyncio import async_sessionmaker

from ge_api.db.tables import Trial, TrialCriterionResult, TrialReward
from ge_core.adapters.factory import build_services
from ge_core.config import Settings
from ge_core.harbor import evidence as harbor_evidence
from ge_core.harbor.evidence import EvidenceCleanupResult
from ge_core.harbor.regrade_policy import HARBOR_COMMIT_KEY
from ge_core.ports.runner import JobSpec, RunHandle, RunStatus
from ge_worker import store
from ge_worker.service import JobService
from ge_worker.settings import WorkerSettings

FIXTURE = Path(__file__).parent / "data/harbor_criterion_judged_v1/recovery"
AUTHORITY_KEY = "_ge_evidence_authority"
AUTHORITY_REASON_KEY = "_ge_evidence_reason"
IdentityMutation = Literal[
    "result",
    "lock",
    "harbor_job",
    "harbor_job_missing",
    "platform_job",
    "output",
]


def _json_bytes(value: object) -> bytes:
    return (
        json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n"
    ).encode()


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _write_private(path: Path, payload: bytes) -> None:
    path.write_bytes(payload)
    os.chmod(path, 0o600)


def _reseal_reference_state(state: Path) -> None:
    """Keep the independent platform envelope valid after a binding mutation."""
    key = (state / "hmac.key").read_bytes()
    binding = json.loads((state / "run-binding.json").read_text())
    journal_path = state / "end-observation.json"
    journal = json.loads(journal_path.read_text())
    journal["binding_sha256"] = _sha256(state / "run-binding.json")
    _write_private(journal_path, _json_bytes(journal))

    child_exit_path = state / "child-exit.json"
    child_exit_format = json.loads(child_exit_path.read_text())["format"]
    unsigned = {
        "format": child_exit_format,
        "binding_sha256": _sha256(state / "run-binding.json"),
        "journal_sha256": _sha256(journal_path),
        "launch_nonce": binding["launch_nonce"],
        "exit_code": 0,
        "terminal": True,
    }
    assert child_exit_format == "ge-reference-harbor-envelope-v1"
    proof = dict(unsigned)
    proof["hmac_sha256"] = hmac.new(
        key, _json_bytes(unsigned), hashlib.sha256
    ).hexdigest()
    _write_private(child_exit_path, _json_bytes(proof))

    envelope_path = state / "reference-envelope.json"
    envelope = json.loads(envelope_path.read_text())
    envelope["files"] = {
        name: _sha256(state / name)
        for name in (
            "run-binding.json",
            "hmac.key",
            "end-observation.json",
            "child-exit.json",
        )
    }
    _write_private(envelope_path, _json_bytes(envelope))


def _install_production_handoff(
    tmp_path: Path, platform_job_id: UUID
) -> tuple[Path, Path, UUID]:
    """Put the independent envelope behind LocalHarborRunner's private handoff."""
    launch_nonce = uuid4()
    staging = tmp_path / "independent-reference-stage"
    staging_output = staging / "output"
    staging_output.mkdir(parents=True)
    identity = staging_output.stat()
    harbor_result = json.loads((FIXTURE / "result.json").read_text())
    staged = stage_reference_run(
        capture=FIXTURE,
        destination=staging,
        binding=ReferenceRunBinding(
            platform_job_id=platform_job_id,
            harbor_job_id=UUID(harbor_result["id"]),
            output_device=identity.st_dev,
            output_inode=identity.st_ino,
            launch_nonce=launch_nonce,
        ),
        hmac_key=bytes(range(32)),
    )

    job_root = tmp_path / "runner-work" / str(platform_job_id)
    output = job_root / "jobs" / str(platform_job_id)
    output.parent.mkdir(parents=True)
    os.replace(staged.output_dir, output)
    evidence_root = job_root / "evidence"
    evidence_root.mkdir(mode=0o700)
    state = evidence_root / f".harbor-state-{launch_nonce.hex}"
    os.replace(staged.child_exit_path.parent, state)
    state_identity = state.stat()
    _write_private(
        job_root / harbor_evidence.LOCAL_HANDOFF_FILE,
        _json_bytes(
            {
                "format": harbor_evidence.LOCAL_HANDOFF_FORMAT,
                "platform_job_id": str(platform_job_id),
                "launch_nonce": str(launch_nonce),
                "state_name": state.name,
                "state_device": state_identity.st_dev,
                "state_inode": state_identity.st_ino,
            }
        ),
    )
    return output, state, launch_nonce


def _mutate_identity(
    mutation: IdentityMutation,
    output: Path,
    state: Path,
) -> None:
    if mutation == "result":
        [result_path] = output.glob("*/result.json")
        result = json.loads(result_path.read_text())
        result["r15a_independent_result_mutation"] = True
        result_path.write_bytes(_json_bytes(result))
        return
    if mutation == "lock":
        [lock_path] = output.glob("*/lock.json")
        lock = json.loads(lock_path.read_text())
        digest = lock["task"]["digest"]
        lock["task"]["digest"] = f"{digest}-r15a"
        lock_path.write_bytes(_json_bytes(lock))
        return
    if mutation in {"harbor_job", "harbor_job_missing"}:
        root_result_path = output / "result.json"
        root_result = json.loads(root_result_path.read_text())
        if mutation == "harbor_job":
            root_result["id"] = str(uuid4())
        else:
            root_result.pop("id")
        root_result_path.write_bytes(_json_bytes(root_result))
        return
    if mutation == "platform_job":
        binding_path = state / "run-binding.json"
        binding = json.loads(binding_path.read_text())
        binding["platform_job_id"] = str(uuid4())
        _write_private(binding_path, _json_bytes(binding))
        _reseal_reference_state(state)
        return
    assert mutation == "output"
    original = output.with_name(f"{output.name}-original")
    os.replace(output, original)
    shutil.copytree(original, output)
    assert (output.stat().st_dev, output.stat().st_ino) != (
        original.stat().st_dev,
        original.stat().st_ino,
    )


class _TerminalRunner:
    """Terminal-only runner: collect real output bytes and never launch work."""

    def __init__(self, output: Path) -> None:
        self.output = output
        self.submissions: list[JobSpec] = []
        self.cleanup_calls: list[UUID] = []

    async def collect(self, handle: RunHandle) -> dict[str, Any]:
        assert handle.output_dir == self.output
        return json.loads((self.output / "result.json").read_text())

    def discard_secrets(self, job_id: UUID) -> EvidenceCleanupResult:
        self.cleanup_calls.append(job_id)
        return EvidenceCleanupResult(complete=True, progressed=False)

    async def submit(self, spec: JobSpec) -> RunHandle:
        self.submissions.append(spec)
        raise AssertionError("terminal identity refusal must never relaunch Harbor")


@pytest.mark.parametrize(
    ("mutation", "expected_reason"),
    [
        pytest.param("result", "result_identity_mismatch", id="result-json"),
        pytest.param("lock", "lock_identity_mismatch", id="lock-json-digest"),
        pytest.param("harbor_job", "harbor_job_identity_mismatch", id="harbor-job"),
        pytest.param(
            "harbor_job_missing",
            "harbor_job_identity_mismatch",
            id="harbor-job-missing",
        ),
        pytest.param(
            "platform_job", "platform_job_identity_mismatch", id="platform-job"
        ),
        pytest.param("output", "output_identity_mismatch", id="output-device-inode"),
    ],
)
async def test_r15a_worker_refuses_each_cross_authority_identity_independently(
    session,
    users,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mutation: IdentityMutation,
    expected_reason: str,
) -> None:
    """Each mismatch traverses terminal ingest and the private production handoff."""
    monkeypatch.setattr(
        harbor_evidence._RealOps,  # noqa: SLF001 - deterministic provider absence
        "provider_session_state",
        lambda _self, _session_id: "absent",
    )
    job = await store.enqueue(
        session,
        harbor_job_config=json.loads((FIXTURE / "lock.json").read_text()),
        submitted_by="dev-contributor",
        environment="docker",
    )
    attempts_before = job.attempts
    output, state, _ = _install_production_handoff(tmp_path, job.job_id)
    _mutate_identity(mutation, output, state)

    runner = _TerminalRunner(output)
    job.status = RunStatus.RUNNING
    job.terminal_status = RunStatus.SUCCEEDED
    job.external_ref = "already-paid-terminal-run"
    job.output_dir = str(output)
    await session.commit()

    service = JobService(
        async_sessionmaker(session.bind, expire_on_commit=False),
        replace(build_services(Settings()), runner=runner),
        WorkerSettings(),
    )
    outcome = await service.poll(session, job)
    await session.commit()

    assert outcome.status is RunStatus.SUCCEEDED
    assert outcome.ingested is not None
    assert outcome.ingested.n_trials == 1
    assert outcome.ingested.quarantined == ()
    assert runner.submissions == []
    assert runner.cleanup_calls == [job.job_id]
    assert job.attempts == attempts_before
    assert not (state / "receipt.json").exists()
    assert not (state / ".receipt.json.tmp").exists()

    trial = await session.scalar(sa.select(Trial).where(Trial.job_id == job.job_id))
    assert trial is not None
    criteria = list(
        await session.scalars(
            sa.select(TrialCriterionResult).where(
                TrialCriterionResult.trial_id == trial.trial_id
            )
        )
    )
    rewards = list(
        await session.scalars(
            sa.select(TrialReward).where(TrialReward.trial_id == trial.trial_id)
        )
    )
    assert {
        "authority": {
            key: value
            for key, value in trial.harbor_payload.items()
            # Ingest stamps each record's Harbor commit; the rest is authority.
            if key.startswith("_ge_") and key != HARBOR_COMMIT_KEY
        },
        "criteria": criteria,
        "rewards": {(row.dimension, row.value) for row in rewards},
        "host_attested": "host_attested"
        in json.dumps(trial.harbor_payload, sort_keys=True),
    } == {
        "authority": {
            AUTHORITY_KEY: "invalid",
            AUTHORITY_REASON_KEY: expected_reason,
        },
        "criteria": [],
        "rewards": {("quality", 0.25), ("real_zero", 0.0)},
        "host_attested": False,
    }
