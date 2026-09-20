"""451: trials ingested before grade_details.json was read get their criteria."""

from __future__ import annotations

import json
from pathlib import Path
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa

from ge_api.db.tables import (
    Job,
    JobSubmission,
    Trial,
    TrialCriterionResult,
    TrialReward,
)
from ge_api.services import verifier_details_backfill as backfill_module
from ge_api.services.trial_artifacts import ResolvedTrialArtifacts
from ge_api.services.verifier_details_backfill import backfill_verifier_details
from ge_core.models.market import CredentialSource
from ge_core.ports.runner import RunStatus

VERIFIER = "ver_76649e1997c84be4859591a617c9627d"
BUNDLE = "sha256-" + "c" * 64


def _write_tree(root: Path, job_id: UUID) -> Path:
    """The grader tree of job 55380b97 (apex-agents-v1.1-grader:0.1.0)."""
    trial_dir = root / "jobs" / str(job_id) / "widget__abc1234"
    (trial_dir / "verifier").mkdir(parents=True)
    (trial_dir / "config.json").write_text(
        json.dumps({"task": {"path": f"/work/bundles/{BUNDLE}"}})
    )
    (trial_dir / "verifier" / "grade_details.json").write_text(
        json.dumps(
            {
                "grading_run_status": "completed",
                "verifier_results": [
                    {
                        "verifier_id": VERIFIER,
                        "verifier_version": 1,
                        "score": 0.0,
                        "verifier_result_values": {
                            "judge_grade": "fail",
                            "grade_rationale": "## Evidence\nA different figure.",
                        },
                        "status": "ok",
                        "message": "",
                    }
                ],
                "scoring_results": {"final_score": 0.0},
            }
        )
    )
    tests = root / "bundles" / BUNDLE / "tests"
    tests.mkdir(parents=True)
    (tests / "grading_config.json").write_text(
        json.dumps(
            {
                "verifiers": [
                    {
                        "verifier_id": VERIFIER,
                        "verifier_values": {"criteria": "States the impact is $7.1M"},
                    }
                ]
            }
        )
    )
    return trial_dir


async def _stored_trial(session, *, authority: str | None = "batch_attested") -> Trial:
    job_id = uuid4()
    session.add(
        JobSubmission(
            job_id=job_id,
            env=[],
            credentials=[],
            submitted_by="dev-admin",
            status=RunStatus.SUCCEEDED,
            environment="gcpbatch",
            harbor_job_config={},
        )
    )
    await session.flush()
    session.add(Job(job_id=job_id, n_total_trials=1))
    await session.flush()
    trial = Trial(
        trial_id=uuid4(),
        job_id=job_id,
        trial_name="widget__abc1234",
        task_name="apex-agents-v1.1/world-134-nancy-task-02-3f38c565",
        agent_name="claude-code",
        submitted_by="dev-admin",
        credential_source=CredentialSource.UNKNOWN,
        harbor_payload={
            "verifier_result": {"rewards": {"reward": 0.0, VERIFIER: 0.0}},
            **({"_ge_evidence_authority": authority} if authority else {}),
        },
    )
    session.add(trial)
    await session.flush()
    session.add_all(
        TrialReward(trial_id=trial.trial_id, dimension=name, value=0.0)
        for name in ("reward", VERIFIER)
    )
    await session.flush()
    return trial


def _resolver(tmp_path: Path, trial: Trial, *, snapshot_digest: str | None = None):
    trial_dir = _write_tree(tmp_path, trial.job_id)

    async def resolve(trial_id: UUID) -> ResolvedTrialArtifacts | None:
        assert trial_id == trial.trial_id
        return ResolvedTrialArtifacts(
            trial_id=trial_id,
            trial_dir=trial_dir,
            job_dir=tmp_path,
            agent_name="claude-code",
            snapshot_digest=snapshot_digest,
        )

    return resolve


async def _criteria(session, trial: Trial) -> list[TrialCriterionResult]:
    return list(
        await session.scalars(
            sa.select(TrialCriterionResult).where(
                TrialCriterionResult.trial_id == trial.trial_id
            )
        )
    )


@pytest.fixture
def attested(monkeypatch) -> dict[str, bool]:
    """Attestation has its own suite; here it is a switch the test controls."""
    state = {"ok": True}
    monkeypatch.setattr(
        backfill_module,
        "retained_evidence_validator",
        lambda trial, job, resolved: lambda: state["ok"],
    )
    return state


async def test_a_stored_trial_gets_the_criteria_its_retained_files_hold(
    session, users, tmp_path, attested
) -> None:
    trial = await _stored_trial(session)

    report = await backfill_verifier_details(
        session,
        _resolver(tmp_path, trial),
        task_bundle_root=tmp_path / "bundles",
        job_id=trial.job_id,
    )

    assert report.backfilled_trial_ids == [trial.trial_id]
    [row] = await _criteria(session, trial)
    assert (row.dimension, row.criterion_id) == ("reward", VERIFIER)
    assert row.description == "States the impact is $7.1M"
    assert row.reasoning == "## Evidence\nA different figure."
    # A second pass finds nothing left to do.
    again = await backfill_verifier_details(
        session,
        _resolver(tmp_path / "again", trial),
        task_bundle_root=None,
        job_id=trial.job_id,
    )
    assert again.considered == 0


async def test_files_that_no_longer_attest_are_not_read_into_the_record(
    session, users, tmp_path, attested
) -> None:
    trial = await _stored_trial(session)
    attested["ok"] = False

    report = await backfill_verifier_details(
        session,
        _resolver(tmp_path, trial),
        task_bundle_root=tmp_path / "bundles",
        job_id=trial.job_id,
    )

    assert report.skipped_trial_ids == [trial.trial_id]
    assert await _criteria(session, trial) == []


async def test_a_dry_run_names_the_trial_and_writes_nothing(
    session, users, tmp_path, attested
) -> None:
    trial = await _stored_trial(session)

    report = await backfill_verifier_details(
        session,
        _resolver(tmp_path, trial),
        task_bundle_root=None,
        job_id=trial.job_id,
        dry_run=True,
    )

    assert report.backfilled_trial_ids == [trial.trial_id]
    assert await _criteria(session, trial) == []


async def test_an_unattested_trial_is_never_considered(
    session, users, tmp_path, attested
) -> None:
    trial = await _stored_trial(session, authority=None)

    report = await backfill_verifier_details(
        session,
        _resolver(tmp_path, trial),
        task_bundle_root=None,
        job_id=trial.job_id,
    )

    assert report.considered == 0


async def test_a_bucket_slice_is_trusted_by_its_digest_not_by_the_worker_layout(
    session, users, tmp_path, attested
) -> None:
    """Production: the API holds one phase tree, with no batch handle to inspect."""
    trial = await _stored_trial(session)
    attested["ok"] = False

    report = await backfill_verifier_details(
        session,
        _resolver(tmp_path, trial, snapshot_digest="sha256:" + "3e" * 32),
        task_bundle_root=tmp_path / "bundles",
        job_id=trial.job_id,
    )

    assert report.backfilled_trial_ids == [trial.trial_id]
    assert len(await _criteria(session, trial)) == 1


async def test_a_host_attested_snapshot_is_still_re_attested(
    session, users, tmp_path, attested
) -> None:
    trial = await _stored_trial(session, authority="host_attested")
    attested["ok"] = False

    report = await backfill_verifier_details(
        session,
        _resolver(tmp_path, trial, snapshot_digest="sha256:" + "3e" * 32),
        task_bundle_root=None,
        job_id=trial.job_id,
    )

    assert report.skipped_trial_ids == [trial.trial_id]
