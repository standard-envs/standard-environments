"""R10a: END observations bind verifier bytes through post-scrub ingest."""

from __future__ import annotations

import json
import os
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
from ge_core.adapters.factory import build_services
from ge_core.adapters.local_runner import LocalHarborRunner
from ge_core.config import Settings
from ge_core.ports.runner import RunStatus
from ge_worker import store
from ge_worker.service import JobService
from ge_worker.settings import WorkerSettings

FIXTURE = Path(__file__).parent / "data/harbor_criterion_judged_v1/recovery"
AUTHORITY_KEY = "_ge_evidence_authority"
AUTHORITY_REASON_KEY = "_ge_evidence_reason"


def _same_inode_rewrite(path: Path) -> None:
    before = path.stat()
    payload = path.read_bytes()
    offset = payload.index(b"reasoning")
    replacement = b"Reasoning"
    with path.open("r+b") as artifact:
        artifact.seek(offset)
        artifact.write(replacement)
        artifact.flush()
        os.fsync(artifact.fileno())
    after = path.stat()
    assert (after.st_dev, after.st_ino, after.st_size) == (
        before.st_dev,
        before.st_ino,
        before.st_size,
    )


def _replace_file(path: Path) -> None:
    before = path.stat()
    replacement = path.with_name("replacement.json")
    replacement.write_bytes(path.read_bytes())
    os.replace(replacement, path)
    after = path.stat()
    assert (after.st_dev, after.st_ino) != (before.st_dev, before.st_ino)


def _substitute_symlink(path: Path) -> None:
    target = path.with_name("symlink-target.json")
    target.write_bytes(path.read_bytes())
    path.unlink()
    path.symlink_to(target.name)
    assert path.is_symlink()


def _scrub_credential(path: Path) -> None:
    before = path.stat()
    payload = path.read_bytes()
    original = b"sk-test-credential"
    scrubbed = b"[REDACTED]xxxxxxxx"
    assert len(original) == len(scrubbed)
    assert original in payload
    with path.open("r+b") as artifact:
        artifact.seek(payload.index(original))
        artifact.write(scrubbed)
        artifact.flush()
        os.fsync(artifact.fileno())
    after = path.stat()
    assert (after.st_dev, after.st_ino, after.st_size) == (
        before.st_dev,
        before.st_ino,
        before.st_size,
    )
    assert original not in path.read_bytes()
    assert scrubbed in path.read_bytes()


@pytest.mark.parametrize(
    ("mutation", "expected_reason"),
    [
        pytest.param(_same_inode_rewrite, "artifact_hmac_mismatch", id="same-inode"),
        pytest.param(_replace_file, "artifact_identity_mismatch", id="replacement"),
        pytest.param(_substitute_symlink, "artifact_identity_mismatch", id="symlink"),
        pytest.param(
            _scrub_credential, "artifact_hmac_mismatch", id="credential-scrub"
        ),
    ],
)
async def test_r10a_end_observation_rejects_post_end_artifact_mutation(
    session, users, tmp_path: Path, mutation, expected_reason: str
) -> None:
    """The worker caller persists exact invalid authority and aggregate-only rows."""
    capture = tmp_path / "capture"
    shutil.copytree(FIXTURE, capture)
    if mutation is _scrub_credential:
        [captured_details_path] = capture.glob("*/verifier/reward-details.json")
        captured_details = json.loads(captured_details_path.read_text())
        captured_details["quality"][0]["criteria"][0]["reasoning"] = (
            "sk-test-credential"
        )
        captured_details_path.write_text(json.dumps(captured_details))
    harbor_result = json.loads((capture / "result.json").read_text())
    job = await store.enqueue(
        session,
        harbor_job_config=json.loads((capture / "lock.json").read_text()),
        submitted_by="dev-contributor",
        environment="docker",
    )

    destination = tmp_path / "reference-stage"
    output = destination / "output"
    output.mkdir(parents=True)
    output_identity = output.stat()
    staged = stage_reference_run(
        capture=capture,
        destination=destination,
        binding=ReferenceRunBinding(
            platform_job_id=job.job_id,
            harbor_job_id=UUID(harbor_result["id"]),
            output_device=output_identity.st_dev,
            output_inode=output_identity.st_ino,
            launch_nonce=uuid4(),
        ),
        hmac_key=bytes(range(32)),
    )
    [trial_result_path] = staged.output_dir.glob("*/result.json")
    artifact = trial_result_path.parent / "verifier/reward-details.json"
    assert artifact.is_file()
    mutation(artifact)

    job.status = RunStatus.RUNNING
    job.terminal_status = RunStatus.SUCCEEDED
    job.external_ref = "reference-staged-terminal"
    job.output_dir = str(staged.output_dir)
    job.lease_token = uuid4()
    job.lease_expires_at = datetime.now(UTC) + timedelta(minutes=1)
    await session.flush()

    runner = LocalHarborRunner(tmp_path / "runner-work")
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
            if key.startswith("_ge_")
        },
        "criteria": [row.criterion_id for row in criteria],
        "rewards": {(row.dimension, row.value) for row in rewards},
    } == {
        "authority": {
            AUTHORITY_KEY: "invalid",
            AUTHORITY_REASON_KEY: expected_reason,
        },
        "criteria": [],
        "rewards": {("quality", 0.25), ("real_zero", 0.0)},
    }
