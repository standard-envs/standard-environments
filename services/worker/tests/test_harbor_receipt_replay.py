"""R17a: terminal receipt and relational replay converge or fail closed."""

from __future__ import annotations

import copy
import json
import os
import shutil
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from reference_receipt_stager import ReferenceRunBinding, stage_reference_run
from sqlalchemy.ext.asyncio import async_sessionmaker

from ge_api.db.tables import (
    CostAttribution,
    Job,
    Trial,
    TrialCriterionResult,
    TrialReward,
)
from ge_api.services import results as results_service
from ge_api.services.credentials import register_credential, revoke_credential
from ge_api.services.ingest import ingest_job
from ge_api.services.results import (
    _read_trial_results,
    _TrialCandidate,
    _TrialEvidence,
    ingest_trial_result,
)
from ge_core.adapters.factory import build_services
from ge_core.adapters.local_secrets import LocalFileSecretStore
from ge_core.config import Settings
from ge_core.harbor import evidence as harbor_evidence
from ge_core.harbor.evidence import EvidenceCleanupResult
from ge_core.models.credential import CredentialKind, CredentialProvider
from ge_core.models.trial import CostMeasurementSource
from ge_core.ports.identity import Principal, Role
from ge_core.ports.runner import JobSpec, RunHandle, RunStatus
from ge_core.scrubber import Scrubber
from ge_core.scrubber import scrub as shape_scrub
from ge_worker import store
from ge_worker.ingest import ingest_job_result
from ge_worker.service import JobService
from ge_worker.settings import WorkerSettings

FIXTURE = Path(__file__).parent / "data/harbor_criterion_judged_v1/recovery"
AUTHORITY_KEY = "_ge_evidence_authority"
AUTHORITY_REASON_KEY = "_ge_evidence_reason"
ReplayMutation = Literal[
    "receipt_bytes",
    "receipt_temp",
    "receipt_payload",
    "state",
    "result",
    "lock",
]


def _json_bytes(value: object) -> bytes:
    return (
        json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n"
    ).encode()


def _write_private(path: Path, payload: bytes) -> None:
    path.write_bytes(payload)
    os.chmod(path, 0o600)


def _install_production_handoff(
    tmp_path: Path, platform_job_id: UUID
) -> tuple[Path, Path, UUID]:
    """Stage the independent envelope behind the runner's real private handoff."""
    launch_nonce = uuid4()
    staging = tmp_path / "independent-reference-stage"
    staging_output = staging / "output"
    staging_output.mkdir(parents=True)
    output_identity = staging_output.stat()
    harbor_result = json.loads((FIXTURE / "result.json").read_text())
    staged = stage_reference_run(
        capture=FIXTURE,
        destination=staging,
        binding=ReferenceRunBinding(
            platform_job_id=platform_job_id,
            harbor_job_id=UUID(harbor_result["id"]),
            output_device=output_identity.st_dev,
            output_inode=output_identity.st_ino,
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
    trial_result = json.loads(next(output.glob("*/result.json")).read_text())
    return output, state, UUID(trial_result["id"])


class _TerminalRunner:
    """Collect an already-paid terminal run; every launch is a test failure."""

    def __init__(self, output: Path) -> None:
        self.output = output
        self.result = json.loads((output / "result.json").read_text())
        self.submissions: list[JobSpec] = []
        self.collect_calls = 0
        self.cleanup_calls: list[UUID] = []
        self.cleanup_results: list[EvidenceCleanupResult] = []

    async def collect(self, handle: RunHandle) -> dict[str, Any]:
        assert handle.output_dir == self.output
        self.collect_calls += 1
        return copy.deepcopy(self.result)

    def discard_secrets(self, job_id: UUID) -> EvidenceCleanupResult:
        self.cleanup_calls.append(job_id)
        if self.cleanup_results:
            return self.cleanup_results.pop(0)
        return EvidenceCleanupResult(complete=True, progressed=False)

    async def submit(self, spec: JobSpec) -> RunHandle:
        self.submissions.append(spec)
        raise AssertionError("terminal receipt replay must never relaunch Harbor")


async def _terminal_job(session, tmp_path: Path):
    job = await store.enqueue(
        session,
        harbor_job_config=json.loads((FIXTURE / "lock.json").read_text()),
        submitted_by="dev-contributor",
        environment="docker",
    )
    output, state, trial_id = _install_production_handoff(tmp_path, job.job_id)
    runner = _TerminalRunner(output)
    job.status = RunStatus.RUNNING
    job.terminal_status = RunStatus.SUCCEEDED
    job.external_ref = "already-paid-terminal-run"
    job.output_dir = str(output)
    job.lease_token = uuid4()
    job.lease_expires_at = datetime.now(UTC) + timedelta(minutes=1)
    await session.commit()
    service = JobService(
        async_sessionmaker(session.bind, expire_on_commit=False),
        replace(build_services(Settings()), runner=runner),
        WorkerSettings(lease_seconds=60),
    )
    return job, output, state, trial_id, runner, service


async def _rearm_terminal(session, job) -> None:
    """Model a retry/restart that owns only already-terminal bookkeeping."""
    job.status = RunStatus.RUNNING
    job.finished_at = None
    job.lease_token = uuid4()
    job.lease_expires_at = datetime.now(UTC) + timedelta(minutes=1)
    await session.commit()


async def _counts(session) -> tuple[int, ...]:
    values = []
    for table in (Job, Trial, TrialReward, TrialCriterionResult, CostAttribution):
        value = await session.scalar(sa.select(sa.func.count()).select_from(table))
        values.append(int(value or 0))
    return tuple(values)


async def _relational_snapshot(session, job_id: UUID, trial_id: UUID) -> dict[str, Any]:
    job = await session.get(Job, job_id)
    trial = await session.get(Trial, trial_id)
    assert job is not None
    assert trial is not None
    rewards = (
        await session.execute(
            sa.select(
                TrialReward.dimension,
                TrialReward.value,
                TrialReward.status,
                TrialReward.error,
                TrialReward.attempts,
                TrialReward.kind,
            )
            .where(TrialReward.trial_id == trial_id)
            .order_by(TrialReward.dimension)
        )
    ).all()
    criteria = (
        await session.execute(
            sa.select(
                TrialCriterionResult.dimension,
                TrialCriterionResult.criterion_id,
                TrialCriterionResult.score,
                TrialCriterionResult.status,
                TrialCriterionResult.error,
                TrialCriterionResult.attempts,
            )
            .where(TrialCriterionResult.trial_id == trial_id)
            .order_by(TrialCriterionResult.dimension, TrialCriterionResult.criterion_id)
        )
    ).all()
    costs = (
        await session.execute(
            sa.select(
                CostAttribution.trial_id,
                CostAttribution.n_input_tokens,
                CostAttribution.n_cache_tokens,
                CostAttribution.n_output_tokens,
                CostAttribution.cost_usd,
                CostAttribution.recorded_at,
            ).where(CostAttribution.trial_id == trial_id)
        )
    ).all()
    return {
        "counts": await _counts(session),
        "job_payload": copy.deepcopy(job.harbor_payload),
        "job_ingested_at": job.ingested_at,
        "trial_payload": copy.deepcopy(trial.harbor_payload),
        "trial_ingested_at": trial.ingested_at,
        "rewards": rewards,
        "criteria": criteria,
        "costs": costs,
    }


@pytest.mark.asyncio
async def test_r17a_identical_worker_replay_is_byte_count_and_timestamp_idempotent(
    session, users, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        harbor_evidence._RealOps,  # noqa: SLF001 - deterministic provider absence
        "provider_session_state",
        lambda _self, _session_id: "absent",
    )
    job, output, state, trial_id, runner, service = await _terminal_job(
        session, tmp_path
    )
    attempts_before = job.attempts

    first = await service.poll(session, job)
    await session.commit()
    assert first.status is RunStatus.SUCCEEDED
    receipt = state / "receipt.json"
    receipt_bytes = receipt.read_bytes()
    receipt_mtime = receipt.stat().st_mtime_ns
    # Model a previously committed relational outcome independently of the
    # preactivation aggregate-only reader. Replay must preserve every row kind,
    # not merely rely on each table's primary key to absorb duplicates.
    session.add(
        TrialReward(
            trial_id=trial_id,
            dimension="prior_error",
            value=None,
            status="errored",
            error="prior terminal judge error",
            attempts=2,
            kind="llm",
        )
    )
    session.add(
        TrialCriterionResult(
            trial_id=trial_id,
            dimension="prior_error",
            criterion_id="criterion-error",
            score=None,
            passed=None,
            status="errored",
            error="prior criterion error",
            attempts=2,
        )
    )
    session.add(
        CostAttribution(
            trial_id=trial_id,
            job_id=job.job_id,
            user_id="dev-contributor",
            model_name="prior-model",
            cost_usd=1.25,
            cost_measurement_source=CostMeasurementSource.HARBOR_CONTEXT,
        )
    )
    await session.commit()
    before = await _relational_snapshot(session, job.job_id, trial_id)

    second = await ingest_job_result(
        session,
        job.job_id,
        copy.deepcopy(runner.result),
        submitted_by=job.submitted_by,
        output_dir=output,
    )
    await session.commit()
    after = await _relational_snapshot(session, job.job_id, trial_id)

    assert second.quarantined == ()
    assert receipt.read_bytes() == receipt_bytes
    assert receipt.stat().st_mtime_ns == receipt_mtime
    assert after == before

    # A worker restart after the durable ingest resumes cleanup/ack only.
    await _rearm_terminal(session, job)
    restarted = await service.poll(session, job)
    await session.commit()
    assert restarted.status is RunStatus.SUCCEEDED
    assert restarted.ingested is None
    assert await _relational_snapshot(session, job.job_id, trial_id) == before
    assert runner.submissions == []
    assert runner.collect_calls == 1
    assert job.attempts == attempts_before


@pytest.mark.asyncio
async def test_r17a_scrubber_drift_keeps_identical_direct_and_manual_replay_no_write(
    session, users, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Credential rotation cannot change canonical receipt replay identity."""
    monkeypatch.setattr(
        harbor_evidence._RealOps,  # noqa: SLF001 - deterministic provider absence
        "provider_session_state",
        lambda _self, _session_id: "absent",
    )
    old_secret = "opaque-old-replay-secret-94_XyZ-garden"
    new_secret = "opaque-new-replay-secret-73_AbQ-orbit"
    assert shape_scrub(old_secret) == old_secret
    assert shape_scrub(new_secret) == new_secret
    secrets = LocalFileSecretStore(tmp_path / "credential-store")
    old_credential = await register_credential(
        session,
        secrets,
        user_id=users["contributor"],
        provider=CredentialProvider.OPENAI,
        kind=CredentialKind.API_KEY,
        label="old replay credential",
        secret=old_secret,
        salt="r17a-scrubber-drift-salt",
    )
    job, output, _state, trial_id, runner, _service = await _terminal_job(
        session, tmp_path
    )
    root_result_path = output / "result.json"
    root_result = json.loads(root_result_path.read_text())
    root_result["replay_diagnostic"] = f"credential echo: {old_secret}"
    root_result["_ge_evidence_job_hmac_sha256"] = "f" * 64
    root_result_path.write_bytes(_json_bytes(root_result))
    runner.result = copy.deepcopy(root_result)

    first = await ingest_job_result(
        session,
        job.job_id,
        copy.deepcopy(root_result),
        submitted_by=job.submitted_by,
        scrub=Scrubber([old_secret]),
        output_dir=output,
    )
    await session.commit()
    assert first.quarantined == ()
    before = await _relational_snapshot(session, job.job_id, trial_id)
    serialized_before = json.dumps(before, default=str, sort_keys=True)
    assert old_secret not in serialized_before
    assert new_secret not in serialized_before
    assert "[redacted:credential]" in serialized_before
    replay_hmac = before["job_payload"]["_ge_evidence_job_hmac_sha256"]
    assert isinstance(replay_hmac, str) and len(replay_hmac) == 64
    assert set(replay_hmac) <= set("0123456789abcdef")
    assert replay_hmac != "f" * 64

    # A pre-anchor row may safely gain the tag only when its entire scrubbed
    # projection still matches. The one-time bootstrap preserves timestamps.
    stored_job = await session.get(Job, job.job_id)
    assert stored_job is not None
    legacy_payload = copy.deepcopy(stored_job.harbor_payload)
    legacy_payload.pop("_ge_evidence_job_hmac_sha256")
    stored_job.harbor_payload = legacy_payload
    await session.commit()
    bootstrap = await ingest_job_result(
        session,
        job.job_id,
        copy.deepcopy(root_result),
        submitted_by=job.submitted_by,
        scrub=Scrubber([old_secret]),
        output_dir=output,
    )
    await session.commit()
    assert bootstrap.quarantined == ()
    assert await _relational_snapshot(session, job.job_id, trial_id) == before

    await revoke_credential(
        session,
        secrets,
        credential_id=old_credential.credential_id,
        user_id=users["contributor"],
    )
    await register_credential(
        session,
        secrets,
        user_id=users["contributor"],
        provider=CredentialProvider.OPENAI,
        kind=CredentialKind.API_KEY,
        label="rotated replay credential",
        secret=new_secret,
        salt="r17a-scrubber-drift-salt",
    )
    await session.commit()

    direct_replay = await ingest_job_result(
        session,
        job.job_id,
        copy.deepcopy(root_result),
        submitted_by=job.submitted_by,
        scrub=Scrubber([new_secret]),
        output_dir=output,
    )
    await session.commit()
    assert direct_replay.quarantined == ()
    assert await _relational_snapshot(session, job.job_id, trial_id) == before

    manual_replay = await ingest_job(
        session,
        object(),  # Object storage is not used by job-directory ingest.
        Principal(user_id=users["contributor"], role=Role.CONTRIBUTOR),
        output,
    )
    await session.commit()
    # Manual job-directory ingest carries no `RunBinding` -- that is R18, and
    # until it lands the manual path is explicitly incapable of reaching the
    # trust seam R4b activated. So it can no longer reproduce this trial's
    # projection and must conflict instead of matching. The half of the claim
    # that still has to hold is the half that mattered: a replay it cannot
    # reproduce writes nothing and overwrites nothing.
    assert [(outcome.status, outcome.detail) for outcome in manual_replay.outcomes] == [
        (
            "failed",
            "trial result quarantined after structural validation "
            "(receipt_payload_conflict)",
        )
    ]
    after_manual = await _relational_snapshot(session, job.job_id, trial_id)
    assert after_manual == before
    serialized_after = json.dumps(after_manual, default=str, sort_keys=True)
    assert old_secret not in serialized_after
    assert new_secret not in serialized_after

    changed_result = copy.deepcopy(root_result)
    changed_result["replay_diagnostic"] = (
        f"genuinely changed protected context: {old_secret}"
    )
    conflict = await ingest_job_result(
        session,
        job.job_id,
        changed_result,
        submitted_by=job.submitted_by,
        scrub=Scrubber([new_secret]),
        output_dir=output,
    )
    await session.commit()
    assert [(item.trial_id, item.reason) for item in conflict.quarantined] == [
        (trial_id, "receipt_payload_conflict")
    ]
    assert await _relational_snapshot(session, job.job_id, trial_id) == before


@pytest.mark.asyncio
async def test_r17a_cleanup_retry_reuses_receipt_without_relaunch_or_row_writes(
    session, users, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        harbor_evidence._RealOps,  # noqa: SLF001 - deterministic provider absence
        "provider_session_state",
        lambda _self, _session_id: "absent",
    )
    job, _output, state, trial_id, runner, service = await _terminal_job(
        session, tmp_path
    )
    runner.cleanup_results = [
        EvidenceCleanupResult(complete=False, progressed=True),
        EvidenceCleanupResult(complete=True, progressed=False),
    ]
    attempts_before = job.attempts

    first = await service.poll(session, job)
    await session.commit()
    assert first.status is RunStatus.RUNNING
    assert (state / "receipt.json").is_file()
    before = await _relational_snapshot(session, job.job_id, trial_id)
    # Production GC may already have removed any subset of private state after
    # the relational commit. A cleanup retry must not collect/reconcile again.
    shutil.rmtree(state)

    second = await service.poll(session, job)
    await session.commit()

    assert second.status is RunStatus.SUCCEEDED
    assert not state.exists()
    assert await _relational_snapshot(session, job.job_id, trial_id) == before
    assert runner.submissions == []
    assert runner.collect_calls == 1
    assert runner.cleanup_calls == [job.job_id, job.job_id]
    assert job.attempts == attempts_before


def _mutate_replay(mutation: ReplayMutation, output: Path, state: Path) -> None:
    receipt = state / "receipt.json"
    if mutation == "receipt_bytes":
        _write_private(receipt, b"conflicting-canonical-receipt\n")
        return
    if mutation == "receipt_temp":
        _write_private(state / ".receipt.json.tmp", b"conflicting-temp-receipt\n")
        return
    if mutation == "receipt_payload":
        value = json.loads(receipt.read_text())
        value["journal_sha256"] = "f" * 64
        _write_private(receipt, _json_bytes(value))
        return
    if mutation == "state":
        child_exit = state / "child-exit.json"
        value = json.loads(child_exit.read_text())
        value["terminal"] = False
        _write_private(child_exit, _json_bytes(value))
        return
    [path] = output.glob(f"*/{mutation}.json")
    value = json.loads(path.read_text())
    value[f"r17a_{mutation}_mutation"] = True
    path.write_bytes(_json_bytes(value))


@pytest.mark.parametrize(
    ("mutation", "expected_reason"),
    [
        pytest.param("receipt_bytes", "receipt_bytes_conflict", id="receipt-bytes"),
        pytest.param("receipt_temp", "receipt_temp_conflict", id="temp-canonical"),
        pytest.param(
            "receipt_payload", "receipt_payload_conflict", id="same-identity-payload"
        ),
        pytest.param("state", "receipt_state_conflict", id="published-state"),
        pytest.param("result", "result_identity_mismatch", id="published-result"),
        pytest.param("lock", "lock_identity_mismatch", id="published-lock"),
    ],
)
@pytest.mark.asyncio
async def test_r17a_conflict_preserves_canonical_and_relational_outcome(
    session,
    users,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mutation: ReplayMutation,
    expected_reason: str,
) -> None:
    monkeypatch.setattr(
        harbor_evidence._RealOps,  # noqa: SLF001 - deterministic provider absence
        "provider_session_state",
        lambda _self, _session_id: "absent",
    )
    job, output, state, trial_id, runner, service = await _terminal_job(
        session, tmp_path
    )
    attempts_before = job.attempts
    first = await service.poll(session, job)
    await session.commit()
    assert first.status is RunStatus.SUCCEEDED
    canonical = (state / "receipt.json").read_bytes()
    before = await _relational_snapshot(session, job.job_id, trial_id)

    _mutate_replay(mutation, output, state)
    mutated_canonical = (state / "receipt.json").read_bytes()
    replay = await ingest_job_result(
        session,
        job.job_id,
        copy.deepcopy(runner.result),
        submitted_by=job.submitted_by,
        output_dir=output,
    )
    await session.commit()
    after = await _relational_snapshot(session, job.job_id, trial_id)

    assert [(item.trial_id, item.reason) for item in replay.quarantined] == [
        (trial_id, expected_reason)
    ]
    assert (state / "receipt.json").read_bytes() == mutated_canonical
    if mutation not in {"receipt_bytes", "receipt_payload"}:
        assert mutated_canonical == canonical
    assert after == before
    # The first ingest is the activated control -- which is what makes "the
    # conflicting replay changed nothing" a claim about trusted state rather
    # than about a run that had already refused.
    assert before["trial_payload"][AUTHORITY_KEY] == "host_attested"
    assert AUTHORITY_REASON_KEY not in before["trial_payload"]
    assert runner.submissions == []
    assert runner.collect_calls == 1
    assert job.attempts == attempts_before


@pytest.mark.asyncio
async def test_r17a_publish_race_never_overwrites_conflicting_canonical_bytes(
    session, users, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        harbor_evidence._RealOps,  # noqa: SLF001 - deterministic provider absence
        "provider_session_state",
        lambda _self, _session_id: "absent",
    )
    job, _output, state, trial_id, runner, service = await _terminal_job(
        session, tmp_path
    )
    conflict = b"concurrent-conflicting-canonical\n"
    original_publish = harbor_evidence._RealOps.publish_receipt  # noqa: SLF001

    def race_publish(self, temporary: Path, receipt: Path, state_dir: Path) -> None:
        if not receipt.exists():
            _write_private(receipt, conflict)
        original_publish(self, temporary, receipt, state_dir)

    monkeypatch.setattr(
        harbor_evidence._RealOps,  # noqa: SLF001 - publication race injection
        "publish_receipt",
        race_publish,
    )

    outcome = await service.poll(session, job)
    await session.commit()

    assert outcome.status is RunStatus.SUCCEEDED
    assert (state / "receipt.json").read_bytes() == conflict
    trial = await session.get(Trial, trial_id)
    assert trial is not None
    assert trial.harbor_payload[AUTHORITY_KEY] == "invalid"
    assert trial.harbor_payload[AUTHORITY_REASON_KEY] == "receipt_bytes_conflict"
    assert runner.submissions == []
    assert job.attempts == 0


@pytest.mark.asyncio
async def test_r17a_job_payload_conflict_is_closed_even_without_prior_trial_row(
    session, users, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        harbor_evidence._RealOps,  # noqa: SLF001 - deterministic provider absence
        "provider_session_state",
        lambda _self, _session_id: "absent",
    )
    job, output, _state, trial_id, runner, service = await _terminal_job(
        session, tmp_path
    )
    assert (await service.poll(session, job)).status is RunStatus.SUCCEEDED
    await session.commit()
    stored_job = await session.get(Job, job.job_id)
    assert stored_job is not None
    prior_payload = copy.deepcopy(stored_job.harbor_payload)
    await session.execute(sa.delete(Trial).where(Trial.trial_id == trial_id))
    await session.commit()

    runner.result["r17a_job_only_conflict"] = True
    replay = await ingest_job_result(
        session,
        job.job_id,
        copy.deepcopy(runner.result),
        submitted_by=job.submitted_by,
        output_dir=output,
    )
    await session.commit()

    assert [(item.trial_id, item.reason) for item in replay.quarantined] == [
        (trial_id, "receipt_payload_conflict")
    ]
    stored_job = await session.get(Job, job.job_id, populate_existing=True)
    assert stored_job is not None
    assert stored_job.harbor_payload == prior_payload
    assert await session.get(Trial, trial_id) is None


@pytest.mark.asyncio
async def test_r17a_whole_job_scrub_marker_cannot_bypass_receipt_conflict(
    session, users, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        harbor_evidence._RealOps,  # noqa: SLF001 - deterministic provider absence
        "provider_session_state",
        lambda _self, _session_id: "absent",
    )
    job, output, _state, trial_id, runner, service = await _terminal_job(
        session, tmp_path
    )
    assert (await service.poll(session, job)).status is RunStatus.SUCCEEDED
    await session.commit()
    before = await _relational_snapshot(session, job.job_id, trial_id)
    monkeypatch.setattr(
        results_service,
        "_scrubbed",
        lambda _value, _scrub, **_kwargs: "[redacted:credential]",
    )

    replay = await ingest_job_result(
        session,
        job.job_id,
        copy.deepcopy(runner.result),
        submitted_by=job.submitted_by,
        output_dir=output,
    )
    await session.commit()

    assert replay.quarantined == ()
    assert await _relational_snapshot(session, job.job_id, trial_id) == before

    changed = copy.deepcopy(runner.result)
    changed["genuine_whole_marker_change"] = True
    conflict = await ingest_job_result(
        session,
        job.job_id,
        changed,
        submitted_by=job.submitted_by,
        output_dir=output,
    )
    await session.commit()
    assert [(item.trial_id, item.reason) for item in conflict.quarantined] == [
        (trial_id, "receipt_payload_conflict")
    ]
    assert await _relational_snapshot(session, job.job_id, trial_id) == before


@pytest.mark.asyncio
async def test_r17a_mixed_cancelled_and_receipted_batch_is_exact_no_write(
    session, users, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        harbor_evidence._RealOps,  # noqa: SLF001 - deterministic provider absence
        "provider_session_state",
        lambda _self, _session_id: "absent",
    )
    job, output, _state, trial_id, runner, service = await _terminal_job(
        session, tmp_path
    )
    assert (await service.poll(session, job)).status is RunStatus.SUCCEEDED
    await session.commit()
    [protected] = _read_trial_results(
        output,
        expected_platform_job_id=job.job_id,
        expected_harbor_job_id=UUID(runner.result["id"]),
        _publish_receipt=True,
    ).candidates
    assert protected.evidence.receipt_digest is not None
    assert isinstance(protected.result, dict)
    cancelled_result = copy.deepcopy(protected.result)
    cancelled_id = uuid4()
    cancelled_result["id"] = str(cancelled_id)
    cancelled_result["trial_name"] = "cancelled-replay-sibling"
    cancelled_evidence = _TrialEvidence(authority="absent", reason="trial_cancelled")
    await ingest_trial_result(
        session,
        cancelled_result,
        job_id=job.job_id,
        submitted_by=job.submitted_by,
        _evidence=cancelled_evidence,
    )
    await session.commit()
    before = await _relational_snapshot(session, job.job_id, trial_id)
    cancelled_before = await session.get(Trial, cancelled_id)
    assert cancelled_before is not None
    cancelled_timestamp = cancelled_before.ingested_at

    replay = await ingest_job_result(
        session,
        job.job_id,
        copy.deepcopy(runner.result),
        submitted_by=job.submitted_by,
        _trial_candidates=[
            protected,
            _TrialCandidate(result=cancelled_result, evidence=cancelled_evidence),
        ],
    )
    await session.commit()

    assert replay.n_trials == 2
    assert replay.quarantined == ()
    assert await _relational_snapshot(session, job.job_id, trial_id) == before
    cancelled_after = await session.get(Trial, cancelled_id, populate_existing=True)
    assert cancelled_after is not None
    assert cancelled_after.ingested_at == cancelled_timestamp

    # A changed unprotected sibling can never reopen writes while the Job is
    # protected by the canonical per-receipt HMAC.
    changed_cancelled = copy.deepcopy(cancelled_result)
    changed_cancelled["trial_name"] = "changed-cancelled-sibling"
    mixed_conflict = await ingest_job_result(
        session,
        job.job_id,
        copy.deepcopy(runner.result),
        submitted_by=job.submitted_by,
        _trial_candidates=[
            protected,
            _TrialCandidate(result=changed_cancelled, evidence=cancelled_evidence),
        ],
    )
    await session.commit()
    assert [(item.trial_id, item.reason) for item in mixed_conflict.quarantined] == [
        (cancelled_id, "receipt_payload_conflict")
    ]
    assert await _relational_snapshot(session, job.job_id, trial_id) == before
    cancelled_after = await session.get(Trial, cancelled_id, populate_existing=True)
    assert cancelled_after is not None
    assert cancelled_after.trial_name == "cancelled-replay-sibling"
    assert cancelled_after.ingested_at == cancelled_timestamp

    # A changed unprotected sibling must not discard a conflict already found
    # on the receipted candidate and fall through to destructive replacement.
    conflicting_protected = replace(
        protected,
        evidence=replace(protected.evidence, reason="receipt_bytes_conflict"),
    )
    changed_cancelled = copy.deepcopy(cancelled_result)
    changed_cancelled["trial_name"] = "changed-cancelled-sibling"
    conflict_replay = await ingest_job_result(
        session,
        job.job_id,
        copy.deepcopy(runner.result),
        submitted_by=job.submitted_by,
        _trial_candidates=[
            conflicting_protected,
            _TrialCandidate(result=changed_cancelled, evidence=cancelled_evidence),
        ],
    )
    await session.commit()

    assert [(item.trial_id, item.reason) for item in conflict_replay.quarantined] == [
        (trial_id, "receipt_bytes_conflict")
    ]
    assert await _relational_snapshot(session, job.job_id, trial_id) == before
    cancelled_after = await session.get(Trial, cancelled_id, populate_existing=True)
    assert cancelled_after is not None
    assert cancelled_after.trial_name == "cancelled-replay-sibling"
    assert cancelled_after.ingested_at == cancelled_timestamp


@pytest.mark.asyncio
async def test_r17a_cancellation_terminal_replay_never_relaunches_or_adds_spend(
    session, users, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        harbor_evidence._RealOps,  # noqa: SLF001 - deterministic provider absence
        "provider_session_state",
        lambda _self, _session_id: "absent",
    )
    job, _output, state, trial_id, runner, service = await _terminal_job(
        session, tmp_path
    )
    _write_private(
        state / f"cancellation-status-{trial_id}.json",
        b'{"authority":"absent","reason":"trial_cancelled"}\n',
    )
    job.terminal_status = RunStatus.CANCELLED
    await session.commit()
    attempts_before = job.attempts

    first = await service.poll(session, job)
    await session.commit()
    assert first.status is RunStatus.CANCELLED
    session.add(
        CostAttribution(
            trial_id=trial_id,
            job_id=job.job_id,
            user_id="dev-contributor",
            model_name="already-paid-model",
            cost_usd=2.5,
            cost_measurement_source=CostMeasurementSource.HARBOR_CONTEXT,
        )
    )
    await session.commit()
    before = await _relational_snapshot(session, job.job_id, trial_id)

    await _rearm_terminal(session, job)
    second = await service.poll(session, job)
    await session.commit()

    assert second.status is RunStatus.CANCELLED
    assert second.ingested is None
    assert await _relational_snapshot(session, job.job_id, trial_id) == before
    assert before["trial_payload"][AUTHORITY_KEY] == "absent"
    assert before["trial_payload"][AUTHORITY_REASON_KEY] == "trial_cancelled"
    assert not (state / "receipt.json").exists()
    assert runner.submissions == []
    assert runner.collect_calls == 1
    assert job.attempts == attempts_before


@pytest.mark.asyncio
async def test_r17a_relational_ingest_requires_locked_platform_submission(
    session, users
) -> None:
    with pytest.raises(
        RuntimeError, match="result ingest requires a platform job submission"
    ):
        await ingest_job_result(
            session,
            uuid4(),
            {"trial_results": []},
        )


@pytest.mark.asyncio
async def test_r17a_same_receipt_with_changed_collected_payload_is_typed_conflict(
    session, users, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        harbor_evidence._RealOps,  # noqa: SLF001 - deterministic provider absence
        "provider_session_state",
        lambda _self, _session_id: "absent",
    )
    job, output, state, trial_id, runner, service = await _terminal_job(
        session, tmp_path
    )
    first = await service.poll(session, job)
    await session.commit()
    assert first.status is RunStatus.SUCCEEDED
    canonical = (state / "receipt.json").read_bytes()
    before = await _relational_snapshot(session, job.job_id, trial_id)

    runner.result["stats"]["cost_usd"] = 999_999.0
    runner.result["r17a_conflicting_payload"] = True
    replay = await ingest_job_result(
        session,
        job.job_id,
        copy.deepcopy(runner.result),
        submitted_by=job.submitted_by,
        output_dir=output,
    )
    await session.commit()

    assert [(item.trial_id, item.reason) for item in replay.quarantined] == [
        (trial_id, "receipt_payload_conflict")
    ]
    assert (state / "receipt.json").read_bytes() == canonical
    assert await _relational_snapshot(session, job.job_id, trial_id) == before
    assert runner.submissions == []
    assert job.attempts == 0
