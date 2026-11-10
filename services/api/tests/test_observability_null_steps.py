"""Single-step result payloads can retain an explicit null step_results field."""

from datetime import UTC, datetime
from uuid import uuid4

import pytest
from run_groups_api_support import _benchmark
from test_trial_artifacts_api import RUNNER, _run, _task

from ge_api.db.tables import CompletedRound
from ge_api.testing import as_user
from ge_core.models.task import TaskVisibility


@pytest.mark.parametrize("snapshot_first", [False, True])
# Python recognizes each test's first body string below as its docstring.
async def test_null_step_results_support_cold_warm_and_snapshot_reads(
    client, session, users, tmp_path, snapshot_first
):
    """A nullable Harbor step array means a root trace, not an extraction failure."""
    dataset, _ = await _benchmark(session, count=1)
    task = await _task(session, name="null-steps", visibility=TaskVisibility.PRIVATE)
    trial = await _run(session, tmp_path, task=task)
    trial.harbor_payload = {"step_results": None}
    trial.finished_at = datetime.now(UTC)
    trial_id = trial.trial_id
    round_id = uuid4()
    session.add(
        CompletedRound(
            round_id=round_id,
            dataset_id=dataset,
            config_digest="null-steps",
            round_pool="community",
            round_number=1,
            member_trial_ids=[trial_id],
            membership_digest="sha256:" + "a" * 64,
            completed_at=datetime.now(UTC),
        )
    )
    await session.flush()

    if snapshot_first:
        initial = await client.get(
            f"/observability/round/{round_id}", headers=as_user(RUNNER)
        )
        assert initial.status_code == 200, initial.text
        assert initial.json()["trials"][str(trial_id)]["harbor_payload"] == {
            "step_results": []
        }
        assert initial.json()["projections"] == {}

    trace_url = f"/observability/trials/{trial_id}/trace-metrics"
    cold = await client.get(trace_url, headers=as_user(RUNNER))
    assert cold.status_code == 200, cold.text
    assert cold.json()["state"] == "available"
    assert cold.json()["projection"]["trace_status"] == "available"
    assert cold.json()["projection"]["metrics"]["steps"]["value"] == 0
    warm = await client.get(trace_url, headers=as_user(RUNNER))
    assert warm.status_code == 200, warm.text
    assert warm.json()["projection"] == cold.json()["projection"]

    snapshot = await client.get(
        f"/observability/round/{round_id}", headers=as_user(RUNNER)
    )
    assert snapshot.status_code == 200, snapshot.text
    assert snapshot.json()["trials"][str(trial_id)]["harbor_payload"] == {
        "step_results": []
    }
    assert snapshot.json()["projections"][str(trial_id)] == cold.json()["projection"]


async def test_the_snapshot_keeps_which_steps_started_no_agent(
    client, session, users, tmp_path
):
    """The page leaves a skipped step out of agent time, so the snapshot must say so."""
    dataset, _ = await _benchmark(session, count=1)
    task = await _task(session, name="skipped-step", visibility=TaskVisibility.PRIVATE)
    trial = await _run(session, tmp_path, task=task)
    step = {"step_name": "report", "agent_result": None, "agent_skipped": True}
    trial.harbor_payload = {"step_results": [step]}
    trial.finished_at = datetime.now(UTC)
    trial_id = trial.trial_id
    round_id = uuid4()
    session.add(
        CompletedRound(
            round_id=round_id,
            dataset_id=dataset,
            config_digest="skipped-step",
            round_pool="community",
            round_number=1,
            member_trial_ids=[trial_id],
            membership_digest="sha256:" + "b" * 64,
            completed_at=datetime.now(UTC),
        )
    )
    await session.flush()

    snapshot = await client.get(
        f"/observability/round/{round_id}", headers=as_user(RUNNER)
    )
    assert snapshot.status_code == 200, snapshot.text
    payload = snapshot.json()["trials"][str(trial_id)]["harbor_payload"]
    assert payload["step_results"] == [step]
