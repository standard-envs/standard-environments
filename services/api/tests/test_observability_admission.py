"""Oversized comparisons are refused before loading their row bodies."""

from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
from run_groups_api_support import USER, _benchmark, _request
from test_trial_artifacts_api import STRANGER, _run

from ge_api.db.tables import CompletedRound, Job, TrialMetricProjection, TrialReward
from ge_api.services import observability
from ge_api.services.trace_metrics import EXTRACTOR_VERSION
from ge_api.testing import as_user
from ge_core.models.task import TaskVisibility


@pytest.mark.parametrize("kind", ["run_group", "round"])
@pytest.mark.parametrize(
    "excess", ["related_rows", "payload_bytes", "projection_bytes"]
)
# Python recognizes each test's first body string below as its docstring.
async def test_snapshot_admission_authorizes_before_rejecting_aggregate_size(
    client, session, users, tmp_path, monkeypatch, kind, excess
):
    """Related rows and stored JSON share admission limits across both target kinds."""
    dataset, tasks = await _benchmark(session, count=1)
    launch = await client.post(
        "/run-groups",
        json=_request(dataset, tasks, key="admission"),
        headers=as_user(USER),
    )
    assert launch.status_code == 202, launch.text
    group = launch.json()
    job_id = UUID(group["children"][0]["job_id"])
    if await session.get(Job, job_id) is None:
        session.add(Job(job_id=job_id, n_total_trials=1))
        await session.flush()
    trial = await _run(session, tmp_path, task=tasks[0], submitted_by=USER)
    trial.job_id = job_id
    tasks[0].visibility = TaskVisibility.PRIVATE
    round_id = uuid4()
    session.add(
        CompletedRound(
            round_id=round_id,
            dataset_id=dataset,
            config_digest="admission",
            round_pool="community",
            round_number=1,
            member_trial_ids=[trial.trial_id],
            membership_digest="sha256:" + "a" * 64,
            completed_at=datetime.now(UTC),
        )
    )
    await session.flush()
    target_id = group["group_id"] if kind == "run_group" else str(round_id)
    url = f"/observability/{kind}/{target_id}"
    baseline = await client.get(url, headers=as_user(USER))
    assert baseline.status_code == 200, baseline.text

    if excess == "related_rows":
        monkeypatch.setattr(observability, "MAX_SNAPSHOT_ENTRIES", 50)
        session.add_all(
            [
                TrialReward(trial_id=trial.trial_id, dimension=f"reward-{i}", value=1)
                for i in range(60)
            ]
        )
    else:
        monkeypatch.setattr(observability, "MAX_SNAPSHOT_BYTES", 64 * 1024)
        if excess == "payload_bytes":
            trial.harbor_payload = {"agent_execution": {"extra": "x" * 65536}}
        else:
            session.add(
                TrialMetricProjection(
                    trial_id=trial.trial_id,
                    source_revision="stale-but-still-stored",
                    extractor_version=EXTRACTOR_VERSION,
                    document={"trace_status": "available", "extra": "x" * 65536},
                )
            )
    await session.flush()

    async def forbidden_materialization(*args, **kwargs):
        """Admission must refuse before the full group or trial query executes."""
        raise AssertionError("oversized snapshot materialized rows")

    monkeypatch.setattr(observability, "_resolve_target", forbidden_materialization)
    refused = await client.get(url, headers=as_user(STRANGER))
    assert refused.status_code == 404, refused.text
    oversized = await client.get(url, headers=as_user(USER))
    assert oversized.status_code == 413, oversized.text
    assert oversized.json()["detail"] == "Comparison exceeds the snapshot size limit"
