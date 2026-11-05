"""R5a: a real two-step run stays on the compatibility projection.

END observation covers exactly one verifier scope per trial,
``{trial_name}/verifier``.  A multi-step Harbor trial writes its sidecars under
``{trial_name}/steps/{step}/verifier`` instead, so that scope observes nothing
and attesting such a run would certify bytes nobody hashed.  Before trust
activation this rung pins the alternative: the run is projected as exactly
``legacy_unverified``, its step-namespaced criterion rows survive intact even
though one local criterion id appears in two dimensions, and the topology never
reaches the branch R4b has since turned into ``host_attested`` -- which the
single-step control run beside it here now reaches.
"""

from __future__ import annotations

import json
import shutil
from dataclasses import replace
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
from ge_core.harbor.evidence import (
    FilesystemEvidence,
    inspect_completed_run,
    reconcile_completed_runs,
)
from ge_core.harbor.regrade_policy import HARBOR_COMMIT_KEY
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


FORGED_CRITERION_ID = "agent-preseeded-root-criterion"
# `accuracy` is a terminal reward dimension of this trial, so a root-scope
# criterion under it binds and reaches `trial_criterion_results` -- the root
# sidecars are genuinely ingestable, not inert filler.
PRESEEDED_ROOT_DETAILS = {
    "accuracy": {
        "score": 1.0,
        "kind": "llm",
        "status": "scored",
        "criteria": [
            {
                "id": FORGED_CRITERION_ID,
                "name": "agent_preseeded_root",
                "value": 1.0,
                "raw": "yes",
                "weight": 1.0,
                "description": "Written into the trial-root verifier scope.",
                "reasoning": "Root-scope bytes observed by END.",
            }
        ],
    }
}


def _trial_dir(capture: Path) -> Path:
    return next(path.parent for path in capture.glob("*/result.json"))


def _preseed_root_verifier_scope(capture: Path) -> Path:
    """Give the multi-step trial a trial-root verifier scope END will observe.

    Harbor relocates every sidecar into ``steps/{name}/verifier`` and removes the
    root directory, so these bytes are exactly the agent-reachable case: a root
    scope that exists only because something else put it there. The reference
    stager records END observations for them, which is what makes the END
    artifact checks load-bearing for a step-declaring trial.
    """
    verifier = _trial_dir(capture) / "verifier"
    verifier.mkdir()
    (verifier / "reward.json").write_text(json.dumps({"accuracy": 1.0}) + "\n")
    (verifier / "reward-details.json").write_text(
        json.dumps(PRESEEDED_ROOT_DETAILS) + "\n"
    )
    (verifier / "reward-errors.json").write_text("{}\n")
    return verifier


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
            # Ingest stamps each record's Harbor commit; the rest is authority.
            if key.startswith("_ge_") and key != HARBOR_COMMIT_KEY
        },
        "host_attested_present": "host_attested"
        in json.dumps(trial.harbor_payload, sort_keys=True),
    }
    assert observed == {
        "criterion_rows": EXPECTED_CRITERION_ROWS,
        "reward_dimensions": EXPECTED_REWARD_DIMENSIONS,
        "raw_ge_projection": {
            AUTHORITY_KEY: "legacy_unverified",
            "_ge_retained_metrics": {
                "total_trajectories": 2,
                "observed_trajectories": 0,
                "estimated_trajectories": 0,
                "estimated_cost_usd": None,
                "model_names": [],
                "trajectories": [
                    {"name": name, "model_name": None, "metrics": {}}
                    for name in ("alpha", "beta")
                ],
                "known_prompt_tokens": None,
                "prompt_tokens_covered_trajectories": 0,
                "known_cached_tokens": None,
                "cached_tokens_covered_trajectories": 0,
                "known_completion_tokens": None,
                "completion_tokens_covered_trajectories": 0,
                "known_cost_usd": None,
                "cost_usd_covered_trajectories": 0,
            },
        },
        "host_attested_present": False,
    }


def test_r5a_two_step_topology_is_not_activation_eligible(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only a single-scope topology may become trusted.

    The single-step control is the run R4b activated. A two-step run must never
    reach that branch, and after activation the difference between the two is a
    difference in authority rather than in a reason string.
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
        "single_step": FilesystemEvidence("host_attested", None, True),
    }


def test_r5a_divert_keeps_end_artifact_checks_for_an_observed_root_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A step-declaring trial does not escape the END artifact contract.

    The compatibility projection makes no provenance claim, so untampered root
    bytes may travel with it.  A *detected* END-to-exit mutation is a different
    thing: R10a already pins it as exact `invalid`, and the multi-step divert
    must not silently discard that finding on its way past.
    """
    monkeypatch.setattr(
        harbor_evidence._RealOps,  # noqa: SLF001 - reference-stage absence proof
        "provider_session_state",
        lambda _self, _session_id: "absent",
    )
    observed = {}
    for label in ("untampered", "end_mutated"):
        capture = tmp_path / f"{label}-capture"
        shutil.copytree(MULTI_STEP, capture)
        _preseed_root_verifier_scope(capture)
        platform_job_id = uuid4()
        staged = _stage(capture, tmp_path / f"{label}-stage", platform_job_id)
        harbor_result = json.loads((capture / "result.json").read_text())
        trial_result = json.loads((_trial_dir(capture) / "result.json").read_text())

        if label == "end_mutated":
            details = (
                staged.output_dir
                / _trial_dir(capture).name
                / "verifier/reward-details.json"
            )
            before_inode = details.stat().st_ino
            mutated = json.loads(json.dumps(PRESEEDED_ROOT_DETAILS))
            mutated["accuracy"]["criteria"][0]["value"] = 0.0
            mutated["accuracy"]["criteria"][0]["reasoning"] = "rewritten after END"
            # Same-inode rewrite in the END-to-exit window -- R10a's scenario.
            details.write_text(json.dumps(mutated) + "\n")
            assert details.stat().st_ino == before_inode

        observed[label] = inspect_completed_run(
            staged.output_dir,
            expected_platform_job_id=platform_job_id,
            expected_harbor_job_id=UUID(harbor_result["id"]),
            trial_id=UUID(trial_result["id"]),
        )

    assert observed == {
        "untampered": FilesystemEvidence("legacy_unverified", None, True),
        "end_mutated": FilesystemEvidence("invalid", "artifact_hmac_mismatch", False),
    }


async def test_r5a_end_mutated_root_scope_persists_no_criterion_rows(
    session, users, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The refused mutation reaches the database as aggregate-only `invalid`."""
    monkeypatch.setattr(
        harbor_evidence._RealOps,  # noqa: SLF001 - reference-stage absence proof
        "provider_session_state",
        lambda _self, _session_id: "absent",
    )
    capture = tmp_path / "end-mutated-capture"
    shutil.copytree(MULTI_STEP, capture)
    _preseed_root_verifier_scope(capture)
    job = await store.enqueue(
        session,
        harbor_job_config=json.loads((capture / "lock.json").read_text()),
        submitted_by="dev-contributor",
        environment="docker",
    )
    staged = _stage(capture, tmp_path / "reference-stage", job.job_id)
    details = (
        staged.output_dir / _trial_dir(capture).name / "verifier/reward-details.json"
    )
    mutated = json.loads(json.dumps(PRESEEDED_ROOT_DETAILS))
    mutated["accuracy"]["criteria"][0]["value"] = 0.0
    details.write_text(json.dumps(mutated) + "\n")

    job.status = RunStatus.RUNNING
    job.terminal_status = RunStatus.SUCCEEDED
    job.external_ref = "reference-staged-end-mutated"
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
    trial = await session.scalar(sa.select(Trial).where(Trial.job_id == job.job_id))
    assert trial is not None
    criterion_ids = set(
        await session.scalars(
            sa.select(TrialCriterionResult.criterion_id).where(
                TrialCriterionResult.trial_id == trial.trial_id
            )
        )
    )
    observed = {
        "criterion_ids": criterion_ids,
        "raw_ge_projection": {
            key: value
            for key, value in trial.harbor_payload.items()
            # Ingest stamps each record's Harbor commit; the rest is authority.
            if key.startswith("_ge_") and key != HARBOR_COMMIT_KEY
        },
    }
    assert observed == {
        "criterion_ids": set(),
        "raw_ge_projection": {
            AUTHORITY_KEY: "invalid",
            AUTHORITY_REASON_KEY: "artifact_hmac_mismatch",
        },
    }


def test_r5a_mixed_batch_diverts_one_trial_and_still_publishes_for_the_survivor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A diverted trial must not cost the surviving single-step trial its receipt.

    The divert removes the multi-step trial from admission after the job's
    receipt has already been reconciled, so publication has to keep following
    the trials that remain -- and stop entirely when none do.
    """
    monkeypatch.setattr(
        harbor_evidence._RealOps,  # noqa: SLF001 - reference-stage absence proof
        "provider_session_state",
        lambda _self, _session_id: "absent",
    )
    mixed = tmp_path / "mixed-capture"
    shutil.copytree(SINGLE_STEP, mixed)
    two_step_source = _trial_dir(MULTI_STEP)
    shutil.copytree(two_step_source, mixed / two_step_source.name)
    single_id = UUID(
        json.loads((_trial_dir(SINGLE_STEP) / "result.json").read_text())["id"]
    )
    two_step_id = UUID(json.loads((two_step_source / "result.json").read_text())["id"])
    harbor_job_id = UUID(json.loads((mixed / "result.json").read_text())["id"])

    platform_job_id = uuid4()
    staged = _stage(mixed, tmp_path / "mixed-stage", platform_job_id)
    mixed_state = staged.output_dir.parent / "platform-state"
    mixed_evidence = reconcile_completed_runs(
        staged.output_dir,
        expected_platform_job_id=platform_job_id,
        expected_harbor_job_id=harbor_job_id,
        trial_ids=(single_id, two_step_id),
    )

    only_two_step = tmp_path / "only-two-step-capture"
    shutil.copytree(MULTI_STEP, only_two_step)
    lone_platform_job_id = uuid4()
    lone_staged = _stage(
        only_two_step, tmp_path / "only-two-step-stage", lone_platform_job_id
    )
    lone_state = lone_staged.output_dir.parent / "platform-state"
    reconcile_completed_runs(
        lone_staged.output_dir,
        expected_platform_job_id=lone_platform_job_id,
        expected_harbor_job_id=UUID(
            json.loads((only_two_step / "result.json").read_text())["id"]
        ),
        trial_ids=(
            UUID(
                json.loads((_trial_dir(only_two_step) / "result.json").read_text())[
                    "id"
                ]
            ),
        ),
    )

    observed = {
        "single_step": mixed_evidence[single_id],
        "two_step": mixed_evidence[two_step_id],
        "mixed_receipt_published": (mixed_state / "receipt.json").is_file(),
        "all_multi_step_receipt_published": (lone_state / "receipt.json").is_file(),
    }
    assert observed == {
        "single_step": FilesystemEvidence("host_attested", None, True),
        "two_step": FilesystemEvidence("legacy_unverified", None, True),
        "mixed_receipt_published": True,
        "all_multi_step_receipt_published": False,
    }
