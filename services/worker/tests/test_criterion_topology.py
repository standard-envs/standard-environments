"""R6a: a shared verifier and a non-Docker environment stay on compatibility.

A1a verifies exactly one topology: local Docker plus one single-step *separate*
verifier.  Both other axes break the observation the platform depends on.  A
shared verifier writes its sidecars from inside the agent's own environment, so
the bytes END hashes were reachable by the agent that was graded.  A non-Docker
environment leaves the observer with no provider it can prove a session absent
in, so rotation and liveness have nothing to stand on.

Neither is a reason to lose the merged reader.  Both remain projected as exactly
``legacy_unverified`` with their criterion namespacing intact, and -- the part
that matters before trust activation -- neither may hold
``invalid/verifier_isolation_unproven``, the single classification R4b converts
into ``host_attested``.

The two captures vary one axis each from the supported control and are otherwise
identical in shape, so a difference in outcome can only come from the axis under
test.  ``harbor_topology_v1/manifest.json`` records what each capture is, and
``out_of_tree_environment.py`` records exactly what the non-Docker capture does
and does not prove.
"""

from __future__ import annotations

import hashlib
import json
import shutil
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from reference_receipt_stager import ReferenceRunBinding, stage_reference_run
from sqlalchemy.ext.asyncio import async_sessionmaker

import ge_core.harbor_plugin_shim as shim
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

TOPOLOGY = Path(__file__).parent / "data/harbor_topology_v1"
SHARED_VERIFIER = TOPOLOGY / "shared_verifier"
OUT_OF_TREE = TOPOLOGY / "out_of_tree_environment"
SUPPORTED_CONTROL = Path(__file__).parent / "data/harbor_criterion_judged_v1/recovery"
UNSUPPORTED = {"shared_verifier": SHARED_VERIFIER, "non_docker": OUT_OF_TREE}
SHARED_CRITERION_ID = "shared-local-criterion"
AUTHORITY_KEY = "_ge_evidence_authority"
AUTHORITY_REASON_KEY = "_ge_evidence_reason"

# One local criterion id, two dimensions, distinct scores and weights.
EXPECTED_CRITERION_ROWS = {
    ("accuracy", SHARED_CRITERION_ID, 0.0, 2.0),
    ("clarity", SHARED_CRITERION_ID, 1.0, 3.0),
}
EXPECTED_REWARD_DIMENSIONS = {"accuracy", "clarity"}


@pytest.fixture(autouse=True)
def _absent_provider_sessions(monkeypatch: pytest.MonkeyPatch) -> None:
    """Reference-staged trees have no live Docker session to probe."""
    monkeypatch.setattr(
        harbor_evidence._RealOps,  # noqa: SLF001 - reference-stage absence proof
        "provider_session_state",
        lambda _self, _session_id: "absent",
    )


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


def test_r6a_captures_are_the_recorded_immutable_bytes() -> None:
    """Each captured artifact still hashes to what the capture recorded."""
    manifest = json.loads((TOPOLOGY / "manifest.json").read_text())
    actual = {
        path.relative_to(TOPOLOGY).as_posix(): hashlib.sha256(
            path.read_bytes()
        ).hexdigest()
        for path in sorted(TOPOLOGY.rglob("*"))
        if path.is_file() and path.name != "manifest.json"
    }
    assert actual == manifest["artifact_sha256"]
    assert manifest["base_sha"] == "dd839dd10c67f7f776ae8786ca63496a681b2945"


def test_r6a_each_capture_varies_exactly_one_topology_axis() -> None:
    """The two captures differ from the supported control on one axis each."""
    observed = {}
    for label, capture in {
        "supported_control": SUPPORTED_CONTROL,
        **UNSUPPORTED,
    }.items():
        trial = _trial_dir(capture)
        result = json.loads((trial / "result.json").read_text())
        lock = json.loads((trial / "lock.json").read_text())
        observed[label] = (
            lock["environment"].get("type"),
            result.get("verifier_environment_mode"),
            bool(result.get("step_results")),
        )
    assert observed == {
        "supported_control": ("docker", "separate", False),
        "shared_verifier": ("docker", "shared", False),
        "non_docker": (None, "separate", False),
    }


@pytest.mark.parametrize("label", sorted(UNSUPPORTED))
def test_r6a_unbound_topology_namespaces_shared_criterion_ids(
    label: str, tmp_path: Path
) -> None:
    """The compatibility reader already keeps both dimensions distinct."""
    capture = tmp_path / f"ordinary-external-{label}"
    shutil.copytree(UNSUPPORTED[label], capture)

    [candidate] = _read_trial_results(capture).candidates
    details = candidate.evidence.reward_details
    assert details is not None
    assert set(details) == EXPECTED_REWARD_DIMENSIONS
    assert {
        criterion["id"]
        for detail in details.values()
        for criterion in detail["criteria"]
    } == {SHARED_CRITERION_ID}
    assert candidate.evidence.authority == "legacy_unverified"
    assert candidate.evidence.reason is None


def test_r6a_unsupported_topologies_are_not_activation_eligible(
    tmp_path: Path,
) -> None:
    """Only the supported topology may hold the pre-activation placeholder."""
    observed = {}
    for label, capture_source in {
        "supported_control": SUPPORTED_CONTROL,
        **UNSUPPORTED,
    }.items():
        capture = tmp_path / f"{label}-capture"
        shutil.copytree(capture_source, capture)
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
        "supported_control": FilesystemEvidence(
            "invalid", "verifier_isolation_unproven", False
        ),
        "shared_verifier": FilesystemEvidence("legacy_unverified", None, True),
        "non_docker": FilesystemEvidence("legacy_unverified", None, True),
    }


def test_r6a_divert_keeps_end_artifact_checks_for_the_observed_scope(
    tmp_path: Path,
) -> None:
    """An unsupported topology is not a place a post-END mutation can hide.

    Unlike a multi-step trial, both of these keep a trial-root ``verifier``
    directory that END observes, so the artifact contract is load-bearing on
    exactly the bytes the compatibility projection would otherwise carry.
    """
    observed = {}
    for label, capture_source in UNSUPPORTED.items():
        for mutation in ("untampered", "end_mutated"):
            capture = tmp_path / f"{label}-{mutation}-capture"
            shutil.copytree(capture_source, capture)
            platform_job_id = uuid4()
            staged = _stage(
                capture, tmp_path / f"{label}-{mutation}-stage", platform_job_id
            )
            harbor_result = json.loads((capture / "result.json").read_text())
            trial_result = json.loads((_trial_dir(capture) / "result.json").read_text())

            if mutation == "end_mutated":
                details = (
                    staged.output_dir
                    / _trial_dir(capture).name
                    / "verifier/reward-details.json"
                )
                before_inode = details.stat().st_ino
                rewritten = json.loads(details.read_text())
                rewritten["accuracy"]["criteria"][0]["value"] = 1.0
                # Same-inode rewrite in the END-to-exit window -- R10a's case.
                details.write_text(json.dumps(rewritten) + "\n")
                assert details.stat().st_ino == before_inode

            observed[f"{label}/{mutation}"] = inspect_completed_run(
                staged.output_dir,
                expected_platform_job_id=platform_job_id,
                expected_harbor_job_id=UUID(harbor_result["id"]),
                trial_id=UUID(trial_result["id"]),
            )

    assert observed == {
        "shared_verifier/untampered": FilesystemEvidence(
            "legacy_unverified", None, True
        ),
        "shared_verifier/end_mutated": FilesystemEvidence(
            "invalid", "artifact_hmac_mismatch", False
        ),
        "non_docker/untampered": FilesystemEvidence("legacy_unverified", None, True),
        "non_docker/end_mutated": FilesystemEvidence(
            "invalid", "artifact_hmac_mismatch", False
        ),
    }


@pytest.mark.parametrize("label", sorted(UNSUPPORTED))
async def test_r6a_unsupported_platform_run_is_durably_legacy_unverified(
    label: str, session, users, tmp_path: Path
) -> None:
    """The existing terminal caller keeps the merged projection for both axes."""
    capture = tmp_path / f"{label}-capture"
    shutil.copytree(UNSUPPORTED[label], capture)

    job = await store.enqueue(
        session,
        harbor_job_config=json.loads((capture / "lock.json").read_text()),
        submitted_by="dev-contributor",
        environment="docker",
    )
    staged = _stage(capture, tmp_path / "reference-stage", job.job_id)

    job.status = RunStatus.RUNNING
    job.terminal_status = RunStatus.SUCCEEDED
    job.external_ref = f"reference-staged-{label}"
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


def _hook_event(*, environment_type, lock_mode, resolved_mode):
    """One Harbor trial hook event, shaped as the shim reads it."""
    return SimpleNamespace(
        lock=SimpleNamespace(
            environment=SimpleNamespace(type=environment_type),
            verifier=SimpleNamespace(environment_mode=lock_mode, disable=False),
            install_only=False,
            source_trial=None,
        ),
        result=SimpleNamespace(verifier_environment_mode=resolved_mode),
    )


def test_r6a_shim_resolves_the_verifier_mode_per_step() -> None:
    """Support follows Harbor's resolved mode, not the trial-level lock field.

    Harbor resolves the verifier mode per step and records ``None`` at the trial
    level exactly when that happens, so a lock field is not a safe source: a
    trial-level ``separate`` alongside an unresolved per-step mode must never
    make a run supported, because the root verifier scope the observer rotates
    is not where a stepped run writes.
    """
    observed = {
        label: shim._is_supported(  # noqa: SLF001 - private shim support core
            _hook_event(
                environment_type=environment_type,
                lock_mode=lock_mode,
                resolved_mode=resolved_mode,
            )
        )
        for label, (environment_type, lock_mode, resolved_mode) in {
            "supported": ("docker", "separate", "separate"),
            "per_step_mode_unresolved": ("docker", "separate", None),
            "shared_verifier": ("docker", "shared", "shared"),
            "non_docker": (None, "separate", "separate"),
        }.items()
    }
    assert observed == {
        "supported": True,
        "per_step_mode_unresolved": False,
        "shared_verifier": False,
        "non_docker": False,
    }
