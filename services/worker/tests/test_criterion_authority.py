"""R4a: supported verifier artifacts stay fail-closed before trust activation."""

from __future__ import annotations

import json
import shutil
from dataclasses import replace
from pathlib import Path
from typing import cast, get_args
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from reference_receipt_stager import ReferenceRunBinding, stage_reference_run
from sqlalchemy.ext.asyncio import async_sessionmaker

from ge_api.db.tables import Trial, TrialCriterionResult, TrialReward
from ge_api.services.results import (
    _read_trial_results,
    _TrialCandidate,
    _TrialEvidence,
    ingest_job_result,
    ingest_trial_result,
)
from ge_core.adapters.factory import build_services
from ge_core.adapters.local_runner import LocalHarborRunner
from ge_core.config import Settings
from ge_core.harbor import evidence as harbor_evidence
from ge_core.harbor.attempt_outcome import ATTEMPT_FAILURE_KEY, ATTEMPT_OUTCOME_KEY
from ge_core.harbor.evidence import UNPROVEN_EVIDENCE_REASONS, EvidenceInvalidReason
from ge_core.ports.runner import RunStatus
from ge_worker import store
from ge_worker.service import JobService
from ge_worker.settings import WorkerSettings

FIXTURE = Path(__file__).parent / "data/harbor_criterion_judged_v1"
RECOVERY = FIXTURE / "recovery"
FORGED_CRITERION_ID = "agent-preseeded-forged-criterion"
FORGED_ERROR_DIMENSION = "agent-preseeded-forged-error"
AUTHORITY_KEY = "_ge_evidence_authority"
AUTHORITY_REASON_KEY = "_ge_evidence_reason"


def test_r4a_unbound_harbor_directory_retains_legacy_parsing(tmp_path: Path) -> None:
    """Ordinary external Harbor output keeps the merged sidecar parser."""
    capture = tmp_path / "ordinary-external-recovery"
    shutil.copytree(RECOVERY, capture)

    [candidate] = _read_trial_results(capture).candidates
    assert isinstance(candidate.result, dict)
    trial = candidate.result
    assert candidate.evidence.reward_details is not None

    criterion_ids = {
        criterion["id"]
        for component in candidate.evidence.reward_details["quality"]
        for criterion in component["criteria"]
    }
    assert criterion_ids >= {
        "quality-recovered",
        "quality-evidence",
        "quality-empty-agent",
    }
    assert trial["verifier_result"]["rewards"] == {
        "quality": 0.25,
        "real_zero": 0.0,
    }
    assert candidate.evidence.authority == "legacy_unverified"
    assert candidate.evidence.reason is None
    assert not any(key.startswith("_ge_") for key in trial)


async def test_r4a_programmatic_ge_claims_cannot_create_evidence(
    session, users
) -> None:
    """Raw mappings may carry Harbor aggregates, never platform sidecars."""
    trial_dir = next(path.parent for path in RECOVERY.glob("*/result.json"))
    trial_result = json.loads((trial_dir / "result.json").read_text())
    details = json.loads((trial_dir / "verifier/reward-details.json").read_text())
    details["quality"][0]["criteria"].append(
        {
            "id": FORGED_CRITERION_ID,
            "value": 1.0,
            "weight": 1.0,
            "reasoning": "raw mapping",
        }
    )
    trial_result["_ge_reward_details"] = details
    trial_result["_ge_reward_errors"] = {
        FORGED_ERROR_DIMENSION: {
            "status": "errored",
            "kind": "llm",
            "error": "raw mapping",
        }
    }
    trial_result[AUTHORITY_KEY] = "host_attested"
    trial_result[AUTHORITY_REASON_KEY] = "raw-mapping-selected"
    trial_result["_ge_arbitrary"] = {"trusted": True}

    await ingest_trial_result(session, trial_result)

    trial_id = UUID(trial_result["id"])
    trial = await session.get(Trial, trial_id)
    assert trial is not None
    criterion_ids = set(
        await session.scalars(
            sa.select(TrialCriterionResult.criterion_id).where(
                TrialCriterionResult.trial_id == trial_id
            )
        )
    )
    reward_dimensions = set(
        await session.scalars(
            sa.select(TrialReward.dimension).where(TrialReward.trial_id == trial_id)
        )
    )
    assert criterion_ids == set()
    assert reward_dimensions == {"quality", "real_zero"}
    assert {
        key: value
        for key, value in trial.harbor_payload.items()
        if key.startswith("_ge_")
    } == {AUTHORITY_KEY: "legacy_unverified"}
    assert "host_attested" not in json.dumps(trial.harbor_payload, sort_keys=True)


@pytest.mark.parametrize("invalid_reason", get_args(EvidenceInvalidReason))
async def test_closed_invalid_reason_persists_without_sidecars(
    session, users, invalid_reason: EvidenceInvalidReason
) -> None:
    """Closed invalid reasons are durable but remain aggregate-only."""
    trial_dir = next(path.parent for path in RECOVERY.glob("*/result.json"))
    trial_result = json.loads((trial_dir / "result.json").read_text())
    harbor_result = json.loads((RECOVERY / "result.json").read_text())
    details = json.loads((trial_dir / "verifier/reward-details.json").read_text())
    job = await store.enqueue(
        session,
        harbor_job_config=json.loads((RECOVERY / "lock.json").read_text()),
        submitted_by="dev-contributor",
        environment="docker",
    )

    summary = await ingest_job_result(
        session,
        job.job_id,
        harbor_result,
        _trial_candidates=[
            _TrialCandidate(
                result=trial_result,
                evidence=_TrialEvidence(
                    authority="invalid",
                    reason=invalid_reason,
                    reward_details=details,
                    reward_details_present=True,
                    reward_errors={
                        FORGED_ERROR_DIMENSION: {
                            "status": "errored",
                            "kind": "llm",
                            "error": "must remain blocked",
                        }
                    },
                ),
            )
        ],
    )

    trial_id = UUID(trial_result["id"])
    trial = await session.get(Trial, trial_id)
    assert summary.n_trials == 1
    assert summary.quarantined == ()
    assert trial is not None
    expected = {
        AUTHORITY_KEY: "invalid",
        AUTHORITY_REASON_KEY: invalid_reason,
    }
    if invalid_reason == "batch_grader_incomplete":
        # A batch grader that never scored is a verifier-phase failure (166),
        # recorded even though this invalid evidence allows no sidecars.
        expected[ATTEMPT_OUTCOME_KEY] = "failed"
        expected[ATTEMPT_FAILURE_KEY] = {
            "phase": "verifier",
            "code": "verifier_not_scored",
            "message": "batch grader did not score",
            "retryable": True,
        }
    assert {
        key: value
        for key, value in trial.harbor_payload.items()
        if key.startswith("_ge_")
    } == expected
    criterion_ids = set(
        await session.scalars(
            sa.select(TrialCriterionResult.criterion_id).where(
                TrialCriterionResult.trial_id == trial_id
            )
        )
    )
    reward_dimensions = set(
        await session.scalars(
            sa.select(TrialReward.dimension).where(TrialReward.trial_id == trial_id)
        )
    )
    # Every refusal is aggregate-only except the unproven-isolation stamp each
    # Docker-lane trial carries, which is ingested like a graded run (2026-10-06).
    reads_files = invalid_reason in UNPROVEN_EVIDENCE_REASONS
    assert bool(criterion_ids) is reads_files
    assert reward_dimensions == {"quality", "real_zero"} | (
        {FORGED_ERROR_DIMENSION} if reads_files else set()
    )


async def test_r4a_unsupported_invalid_reason_is_quarantined(session, users) -> None:
    """An impossible typed invalid state must not be relabeled as legacy."""
    trial_dir = next(path.parent for path in RECOVERY.glob("*/result.json"))
    trial_result = json.loads((trial_dir / "result.json").read_text())
    harbor_result = json.loads((RECOVERY / "result.json").read_text())
    job = await store.enqueue(
        session,
        harbor_job_config=json.loads((RECOVERY / "lock.json").read_text()),
        submitted_by="dev-contributor",
        environment="docker",
    )

    summary = await ingest_job_result(
        session,
        job.job_id,
        harbor_result,
        _trial_candidates=[
            _TrialCandidate(
                result=trial_result,
                evidence=_TrialEvidence(
                    authority="invalid",
                    # Simulate a future producer bypassing the closed static type.
                    reason=cast(
                        EvidenceInvalidReason, "future_unrecognized_invalid_reason"
                    ),
                ),
            )
        ],
    )

    trial_id = UUID(trial_result["id"])
    assert summary.n_trials == 0
    assert [(item.trial_id, item.reason) for item in summary.quarantined] == [
        (trial_id, "invalid-evidence-authority")
    ]
    assert await session.get(Trial, trial_id) is None


async def test_r4a_agent_preseeded_evidence_is_not_authoritative(
    session, users, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Agent-mounted sidecars are never authoritative, and never trusted.

    This capture is forged twice over: the trial result carries a hand-written
    ``_ge_evidence_authority: host_attested`` and a ``_ge_evidence_reason`` no
    production path can emit, and the verifier sidecars carry a criterion and an
    error dimension the agent wrote. Both forgeries are applied *before* the
    reference stager runs, so END's hashes cover them.

    Neither survives, and the second is why this rung stays load-bearing after
    R4b activated trust. A verifier directory the agent could write into is
    exactly a directory rotation did not isolate, so this capture is staged
    without a rotation receipt -- and without one the platform cannot confirm
    that the bytes END hashed were written where the graded agent could not
    reach them. The run holds ``invalid/verifier_isolation_unproven``, its
    sidecars stay blocked, and not one forged row reaches the database.
    """
    monkeypatch.setattr(
        harbor_evidence._RealOps,  # noqa: SLF001 - reference-stage absence proof
        "provider_session_state",
        lambda _self, _session_id: "absent",
    )
    seeded_capture = tmp_path / "agent-preseeded-recovery"
    shutil.copytree(RECOVERY, seeded_capture)
    trial_dir = next(path.parent for path in seeded_capture.glob("*/result.json"))
    verifier_dir = trial_dir / "verifier"
    trial_result_path = trial_dir / "result.json"
    trial_result = json.loads(trial_result_path.read_text())
    trial_result[AUTHORITY_KEY] = "host_attested"
    trial_result[AUTHORITY_REASON_KEY] = "agent-selected"
    trial_result["_ge_agent_claim"] = {"trusted": True}
    trial_result_path.write_text(json.dumps(trial_result))

    details_path = verifier_dir / "reward-details.json"
    details = json.loads(details_path.read_text())
    assert {
        criterion["id"]
        for component in details["quality"]
        for criterion in component["criteria"]
    } >= {"quality-recovered", "quality-evidence", "quality-empty-agent"}
    details["quality"][0]["criteria"].append(
        {
            "id": FORGED_CRITERION_ID,
            "name": "forged_before_verifier_isolation",
            "value": 1.0,
            "raw": "agent-controlled",
            "weight": 1.0,
            "description": "This row came from the agent-mounted verifier directory.",
            "reasoning": "Agent-controlled bytes must not become relational evidence.",
        }
    )
    details_path.write_text(json.dumps(details))

    errors_path = verifier_dir / "reward-errors.json"
    errors = json.loads(errors_path.read_text())
    assert errors == {}
    errors[FORGED_ERROR_DIMENSION] = {
        "status": "errored",
        "kind": "llm",
        "error": "agent-controlled judge error",
        "attempts": 3,
    }
    errors_path.write_text(json.dumps(errors))

    job = await store.enqueue(
        session,
        harbor_job_config=json.loads((seeded_capture / "lock.json").read_text()),
        submitted_by="dev-contributor",
        environment="docker",
    )
    destination = tmp_path / "reference-stage"
    output = destination / "output"
    output.mkdir(parents=True)
    output_identity = output.stat()
    harbor_result = json.loads((seeded_capture / "result.json").read_text())
    binding = ReferenceRunBinding(
        platform_job_id=job.job_id,
        harbor_job_id=UUID(harbor_result["id"]),
        output_device=output_identity.st_dev,
        output_inode=output_identity.st_ino,
        launch_nonce=uuid4(),
    )
    staged = stage_reference_run(
        capture=seeded_capture,
        destination=destination,
        binding=binding,
        hmac_key=bytes(range(32)),
        # A verifier directory the agent wrote into is, by definition, one
        # rotation did not isolate. Staging the rotation record here would be
        # staging a fact that is false about this capture.
        rotated_verifier=False,
    )

    staged_details = json.loads(
        (
            staged.output_dir / trial_dir.name / "verifier/reward-details.json"
        ).read_text()
    )
    staged_errors = json.loads(
        (staged.output_dir / trial_dir.name / "verifier/reward-errors.json").read_text()
    )
    assert any(
        criterion["id"] == FORGED_CRITERION_ID
        for component in staged_details["quality"]
        for criterion in component["criteria"]
    )
    assert FORGED_ERROR_DIMENSION in staged_errors
    assert staged.runtime_state_path.is_file()
    assert staged.child_exit_path.is_file()

    job.status = RunStatus.RUNNING
    job.terminal_status = RunStatus.SUCCEEDED
    job.external_ref = "reference-staged-terminal"
    job.output_dir = str(staged.output_dir)
    await session.flush()

    runner = LocalHarborRunner(tmp_path / "runner-work")
    services = replace(build_services(Settings()), runner=runner)
    service = JobService(
        async_sessionmaker(session.bind, expire_on_commit=False),
        services,
        WorkerSettings(),
    )

    outcome = await service.poll(session, job)

    assert outcome.status is RunStatus.SUCCEEDED
    assert outcome.ingested is not None
    assert outcome.ingested.n_trials == 1
    trial = await session.scalar(sa.select(Trial).where(Trial.job_id == job.job_id))
    assert trial is not None
    criterion_ids = set(
        await session.scalars(
            sa.select(TrialCriterionResult.criterion_id).where(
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
    # The read-only reader claims no Harbor identity and so cannot activate
    # either. Both refusals must name the same thing, because both are the same
    # missing fact: nothing proves the verifier was isolated from the agent.
    [read_only] = _read_trial_results(staged.output_dir).candidates
    observed = {
        "read_only_authority": read_only.evidence.authority,
        "read_only_reason": read_only.evidence.reason,
        "forged_criterion_persisted": FORGED_CRITERION_ID in criterion_ids,
        "forged_error_persisted": FORGED_ERROR_DIMENSION in reward_dimensions,
        "reward_dimensions": reward_dimensions,
        "authority": trial.harbor_payload.get(AUTHORITY_KEY),
        "authority_reason": trial.harbor_payload.get(AUTHORITY_REASON_KEY),
        "agent_claim_survived": "_ge_agent_claim" in trial.harbor_payload,
        "raw_ge_projection": {
            key: value
            for key, value in trial.harbor_payload.items()
            if key.startswith("_ge_")
        },
    }
    assert observed == {
        "read_only_authority": "invalid",
        "read_only_reason": "verifier_isolation_unproven",
        # Principal (2026-10-06): a Docker-lane result is ingested like any graded
        # run, so the stamp no longer keeps these rows out. What stops a planted
        # file is the runner replacing the verifier folder before grading, which
        # this capture (rotated_verifier=False) did not get.
        "forged_criterion_persisted": True,
        "forged_error_persisted": True,
        "reward_dimensions": {"quality", "real_zero", FORGED_ERROR_DIMENSION},
        "authority": "invalid",
        "authority_reason": "verifier_isolation_unproven",
        "agent_claim_survived": False,
        "raw_ge_projection": {
            AUTHORITY_KEY: "invalid",
            AUTHORITY_REASON_KEY: "verifier_isolation_unproven",
        },
    }
