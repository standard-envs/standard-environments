"""Human-review readiness must not outrun the retained evidence authority."""

from pathlib import Path

import pytest
import sqlalchemy as sa
from test_human_preference_evaluation import HUMAN, PRINCIPAL, _human_trial
from test_trial_artifacts_api import RUNNER, STRANGER, _run, _task

from ge_api.db.tables import Job, TrialReward
from ge_api.schemas import TrialRewardRead
from ge_api.services.observability import _project_trial
from ge_api.services.runs import RunRowSeed, _review_statuses
from ge_api.services.trial_projection import attach_evaluation_modes, trial_read
from ge_api.testing import as_user
from ge_core.evaluation import EVALUATION_MODE_KEY
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Principal, Role
from ge_core.reward_map import DEFAULT_ROW


@pytest.mark.parametrize("reader", ["trial", "run", "observability"])
@pytest.mark.parametrize(
    "authority,reason,expected",
    [
        ("invalid", "verifier_isolation_unproven", "unavailable"),
        ("invalid", "artifact_hmac_mismatch", "unavailable"),
        ("absent", "trial_cancelled", "unavailable"),
        ("host_attested", None, "ready"),
        ("batch_attested", None, "ready"),
        ("legacy_unverified", None, "ready"),
    ],
    ids=[
        "isolation-unproven",
        "invalid-artifact",
        "cancelled-evidence",
        "host-attested",
        "batch-attested",
        "legacy-compatible",
    ],
)
async def test_human_readiness_respects_evidence_authority(
    session, users, reader, authority, reason, expected
):
    """Valid technical output cannot claim ready with invalid or absent evidence."""
    task, job, trial = await _human_trial(session)
    trial.harbor_payload = {
        **trial.harbor_payload,
        "_ge_evidence_authority": authority,
        **({"_ge_evidence_reason": reason} if reason else {}),
    }
    await session.flush()
    if reader == "trial":
        read = trial_read(trial, PRINCIPAL)
        redacted = trial_read(trial, Principal(user_id=STRANGER, role=Role.CONTRIBUTOR))
        await attach_evaluation_modes(session, [read, redacted])
        assert read.review_status == expected
        assert redacted.review_status == expected
        assert read.reward is None and redacted.reward is None
    elif reader == "run":
        seed = RunRowSeed(
            job=job,
            task=task,
            stats=await session.get(Job, job.job_id),
            dataset=None,
            best_reward=None,
            can_retry_agent=False,
        )
        assert await _review_statuses(session, [seed], [trial.trial_id]) == {
            job.job_id: expected
        }
    else:
        rewards = list(
            await session.scalars(
                sa.select(TrialReward).where(TrialReward.trial_id == trial.trial_id)
            )
        )
        projected = _project_trial(
            trial,
            DEFAULT_ROW,
            PRINCIPAL,
            job,
            [TrialRewardRead.model_validate(reward) for reward in rewards],
            [],
            None,
            1,
        )
        assert projected["review_status"] == expected
        assert projected["reward"] is None
    assert trial.harbor_payload["_ge_evidence_authority"] == authority
    assert trial.cost_usd == 0.25


@pytest.mark.parametrize(
    "authority,reason,invalid",
    [
        ("host_attested", None, False),
        ("invalid", "verifier_isolation_unproven", True),
        ("invalid", "artifact_hmac_mismatch", True),
    ],
    ids=[
        "no-rubric-is-not-invalid",
        "isolation-warning-retained",
        "tampering-warning-retained",
    ],
)
async def test_missing_human_rubric_does_not_override_recorded_evidence_state(
    client, session, users, tmp_path, authority, reason, invalid
):
    """Missing structured grading never overrides the recorded evidence state."""
    task = await _task(
        session,
        name="human-evidence-diagnostic",
        visibility=TaskVisibility.PRIVATE,
        evaluation_mode=HUMAN,
    )
    trial = await _run(session, tmp_path, task=task)
    trial.harbor_payload = {
        EVALUATION_MODE_KEY: HUMAN.value,
        "_ge_evidence_authority": authority,
        **({"_ge_evidence_reason": reason} if reason else {}),
    }
    session.add(
        TrialReward(
            trial_id=trial.trial_id,
            dimension="output_integrity",
            value=1.0,
            status="scored",
        )
    )
    await session.flush()
    assert not (
        Path(str(trial.trial_uri).removeprefix("file://"))
        / "verifier/reward-details.json"
    ).exists()
    response = await client.get(
        f"/trials/{trial.trial_id}/grading-details", headers=as_user(RUNNER)
    )
    assert response.status_code == 200, response.text
    report = response.json()
    assert report["status"] == "not_recorded"
    assert (
        report["details"] is None and report["sources"] == [] and report["errors"] == []
    )
    assert report["evidence_invalid"] is invalid
