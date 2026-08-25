"""R5a: a real two-step run stays on the compatibility projection.

END observation covers exactly one verifier scope per trial,
``{trial_name}/verifier``.  A multi-step Harbor trial writes its sidecars under
``{trial_name}/steps/{step}/verifier`` instead, so that scope observes nothing
and attesting such a run would certify bytes nobody hashed.  Before trust
activation this rung pins the alternative: the run is projected as exactly
``legacy_unverified``, its step-namespaced criterion rows survive intact even
though one local criterion id appears in two dimensions, and the topology never
reaches the branch that R4b turns into ``host_attested``.
"""

from __future__ import annotations

import json
import shutil
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from reference_receipt_stager import ReferenceRunBinding, stage_reference_run
from sqlalchemy.ext.asyncio import async_sessionmaker

from ge_api.db.tables import Trial, TrialCriterionResult, TrialReward
from ge_api.services.results import _read_trial_results
from ge_core.adapters.factory import build_services
from ge_core.adapters.local_runner import LocalHarborRunner
from ge_core.config import Settings
from ge_core.harbor import evidence as harbor_evidence
from ge_core.harbor.evidence import FilesystemEvidence, inspect_completed_run
from ge_core.ports.runner import RunStatus
from ge_worker import store
from ge_worker.service import JobService
from ge_worker.settings import WorkerSettings

MULTI_STEP = Path(__file__).parent / "data/harbor_multi_step_v1/two_step"
SINGLE_STEP = Path(__file__).parent / "data/harbor_criterion_judged_v1/recovery"
SHARED_CRITERION_ID = "shared-local-criterion"
AUTHORITY_KEY = "_ge_evidence_authority"
AUTHORITY_REASON_KEY = "_ge_evidence_reason"

# One local criterion id, four scopes: two dimensions inside each of two steps.
EXPECTED_CRITERION_ROWS = {
    ("alpha/accuracy", SHARED_CRITERION_ID, 0.0, 2.0),
    ("alpha/clarity", SHARED_CRITERION_ID, 1.0, 2.0),
    ("beta/accuracy", SHARED_CRITERION_ID, 0.0, 3.0),
    ("beta/clarity", SHARED_CRITERION_ID, 1.0, 3.0),
}
EXPECTED_REWARD_DIMENSIONS = {
    "accuracy",
    "clarity",
    "alpha/accuracy",
    "alpha/clarity",
    "beta/accuracy",
    "beta/clarity",
}


def _trial_dir(capture: Path) -> Path:
    return next(path.parent for path in capture.glob("*/result.json"))


def _stage(capture: Path, destination: Path, platform_job_id: UUID):
    output = destination / "output"
    output.mkdir(parents=True)
    identity = output.stat()
    harbor_result = json.loads((capture / "result.json").read_text())
    return stage_reference_run(
        capture=capture,
        destination=destination,
        binding=ReferenceRunBinding(
            platform_job_id=platform_job_id,
            harbor_job_id=UUID(harbor_result["id"]),
            output_device=identity.st_dev,
            output_inode=identity.st_ino,
            launch_nonce=uuid4(),
        ),
        hmac_key=bytes(range(32)),
    )


def test_r5a_unbound_two_step_directory_namespaces_shared_criterion_ids(
    tmp_path: Path,
) -> None:
    """The compatibility reader already keeps the four scopes distinct."""
    capture = tmp_path / "ordinary-external-two-step"
    shutil.copytree(MULTI_STEP, capture)

    [candidate] = _read_trial_results(capture).candidates
    assert isinstance(candidate.result, dict)
    details = candidate.evidence.reward_details
    assert details is not None
    assert set(details) == {
        "alpha/accuracy",
        "alpha/clarity",
        "beta/accuracy",
        "beta/clarity",
    }
    assert {
        criterion["id"]
        for detail in details.values()
        for criterion in detail["criteria"]
    } == {SHARED_CRITERION_ID}
    assert candidate.result["verifier_result"]["rewards"] == {
        "accuracy": 0.0,
        "clarity": 1.0,
    }
    assert candidate.evidence.authority == "legacy_unverified"
    assert candidate.evidence.reason is None


async def test_r5a_two_step_platform_run_is_durably_legacy_unverified(
    session, users, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The existing terminal caller keeps the merged projection for two steps."""
    monkeypatch.setattr(
        harbor_evidence._RealOps,  # noqa: SLF001 - reference-stage absence proof
        "provider_session_state",
        lambda _self, _session_id: "absent",
    )
    capture = tmp_path / "two-step-capture"
    shutil.copytree(MULTI_STEP, capture)
    trial_dir = _trial_dir(capture)
    trial_result = json.loads((trial_dir / "result.json").read_text())
    assert [step["step_name"] for step in trial_result["step_results"]] == [
        "alpha",
        "beta",
    ]
    assert not (trial_dir / "verifier").exists()

    job = await store.enqueue(
        session,
        harbor_job_config=json.loads((capture / "lock.json").read_text()),
        submitted_by="dev-contributor",
        environment="docker",
    )
    staged = _stage(capture, tmp_path / "reference-stage", job.job_id)

    job.status = RunStatus.RUNNING
    job.terminal_status = RunStatus.SUCCEEDED
    job.external_ref = "reference-staged-two-step"
    job.output_dir = str(staged.output_dir)
    job.lease_token = uuid4()
    job.lease_expires_at = datetime.now(UTC) + timedelta(minutes=1)
    await session.flush()

    runner = LocalHarborRunner(tmp_path / "runner-work")
    services = replace(build_services(Settings()), runner=runner)
    service = JobService(
        async_sessionmaker(session.bind, expire_on_commit=False),
        services,
        WorkerSettings(lease_seconds=60),
    )

    outcome = await service.poll(session, job)

    assert outcome.status is RunStatus.SUCCEEDED
    assert outcome.ingested is not None
    assert outcome.ingested.n_trials == 1
    trial = await session.scalar(sa.select(Trial).where(Trial.job_id == job.job_id))
    assert trial is not None
    criterion_rows = {
        (row.dimension, row.criterion_id, row.score, row.weight)
        for row in await session.scalars(
            sa.select(TrialCriterionResult).where(
                TrialCriterionResult.trial_id == trial.trial_id
            )
        )
    }
    reward_dimensions = set(
        await session.scalars(
            sa.select(TrialReward.dimension).where(
                TrialReward.trial_id == trial.trial_id
            )
        )
    )
    observed = {
        "criterion_rows": criterion_rows,
        "reward_dimensions": reward_dimensions,
        "raw_ge_projection": {
            key: value
            for key, value in trial.harbor_payload.items()
            if key.startswith("_ge_")
        },
        "host_attested_present": "host_attested"
        in json.dumps(trial.harbor_payload, sort_keys=True),
    }
    assert observed == {
        "criterion_rows": EXPECTED_CRITERION_ROWS,
        "reward_dimensions": EXPECTED_REWARD_DIMENSIONS,
        "raw_ge_projection": {AUTHORITY_KEY: "legacy_unverified"},
        "host_attested_present": False,
    }


def test_r5a_two_step_topology_is_not_activation_eligible(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only a single-scope topology may hold the pre-activation placeholder.

    ``invalid/verifier_isolation_unproven`` on an otherwise valid platform run
    is the one classification R4b converts into ``host_attested``.  A two-step
    run must never carry it, so activation cannot reach this topology.
    """
    monkeypatch.setattr(
        harbor_evidence._RealOps,  # noqa: SLF001 - reference-stage absence proof
        "provider_session_state",
        lambda _self, _session_id: "absent",
    )
    observed = {}
    for label, source in (("two_step", MULTI_STEP), ("single_step", SINGLE_STEP)):
        capture = tmp_path / f"{label}-capture"
        shutil.copytree(source, capture)
        platform_job_id = uuid4()
        staged = _stage(capture, tmp_path / f"{label}-stage", platform_job_id)
        harbor_result = json.loads((capture / "result.json").read_text())
        trial_result = json.loads((_trial_dir(capture) / "result.json").read_text())
        observed[label] = inspect_completed_run(
            staged.output_dir,
            expected_platform_job_id=platform_job_id,
            expected_harbor_job_id=UUID(harbor_result["id"]),
            trial_id=UUID(trial_result["id"]),
        )

    assert observed == {
        "two_step": FilesystemEvidence("legacy_unverified", None, True),
        "single_step": FilesystemEvidence(
            "invalid", "verifier_isolation_unproven", False
        ),
    }
