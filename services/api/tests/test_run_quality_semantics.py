"""Run quality preserves captured roles and historical grade selection."""

from uuid import uuid4

import pytest
from test_custom_benchmark_leaderboard import _launch
from test_custom_benchmark_rounds_api import OWNER, _benchmark, _digest, _trial
from test_machine_measure_roles import _bind

from ge_api.db.tables import Job, RunGroupTask, Trial, TrialReward
from ge_api.services.machine_measure_roles import MACHINE_MEASURE_CONFIG_KEY
from ge_api.testing import as_user, drain_score_queue
from ge_core.ports.runner import RunStatus


@pytest.mark.parametrize(
    "capture,integrity,origin",
    [
        ("group", True, "captured_group"),
        ("role_only_group", True, "captured_group"),
        ("standalone_task", True, "captured_task"),
        ("standalone_draft", True, "captured_draft"),
        ("legacy", False, "legacy"),
        ("wrong_digest", False, "legacy"),
        ("external", False, "legacy"),
    ],
)
async def test_run_quality_follows_captured_output_and_preserves_raw_measures(
    client, session, users, capture, integrity, origin
):
    """Captured integrity cannot supply run quality; uncaptured legacy keeps it."""
    benchmark, [task] = await _benchmark(session, 1)
    group = await _launch(session, benchmark, [task], [task])
    grouped = capture in {"group", "role_only_group"}
    if grouped:
        await _bind(session, group, task)
        if capture == "role_only_group":
            member = await session.get(RunGroupTask, (group.group_id, 0))
            member.review_snapshot = None
    job, trial = await _trial(session, group, task, reward=1.0, member=grouped)
    if not grouped and capture != "legacy":
        job.harbor_job_config = {
            MACHINE_MEASURE_CONFIG_KEY: {
                "executed_task_digest": _digest("wrong")
                if capture == "wrong_digest"
                else task.digest,
                "role": "execution_integrity",
                "context_origin": "captured_draft"
                if capture == "standalone_draft"
                else "captured_task",
            }
        }
    if capture == "external":
        job.orchestration = "external"
    # Live metadata cannot retroactively reinterpret an uncaptured execution.
    task.review_metadata = {
        "metadata": {"ge": {"machine_result_role": "execution_integrity"}}
    }
    await session.flush()
    await drain_score_queue(session, rebuild=False)
    expected_reward = None if integrity else 1.0
    expected_solved = None if integrity else True

    response = await client.get(
        "/runs", params={"task_id": str(task.task_id)}, headers=as_user(OWNER)
    )
    assert response.status_code == 200, response.text
    [row] = response.json()["items"]
    assert row["best_reward"] == expected_reward
    assert row["solved"] is expected_solved
    assert row["trial_rewards"] == {str(trial.trial_id): 1.0}
    [measure] = row["trial_machine_measures"].values()
    assert measure["value"] == 1.0
    assert measure["role"] == ("execution_integrity" if integrity else "task_score")
    assert measure["quality_value"] == expected_reward
    assert measure["context_origin"] == origin

    batch = await client.post(
        "/runs/by-tasks",
        json={"task_ids": [str(task.task_id)], "limit": 10},
        headers=as_user(OWNER),
    )
    assert batch.status_code == 200, batch.text
    [task_page] = batch.json()["tasks"]
    [batched] = task_page["items"]
    assert batched["best_reward"] == expected_reward
    assert batched["solved"] is expected_solved

    job.status = RunStatus.RUNNING
    await session.flush()
    await drain_score_queue(session, rebuild=False)
    active = await client.get(
        "/runs/active", params={"task_id": str(task.task_id)}, headers=as_user(OWNER)
    )
    assert active.status_code == 200, active.text
    [running] = active.json()["items"]
    assert running["best_reward"] == expected_reward
    assert running["solved"] is expected_solved


@pytest.mark.parametrize("order", ["asc", "desc"])
async def test_reward_pages_sort_quality_ahead_of_integrity_and_missing_grades(
    client, session, users, order
):
    """SQL pages use quality in both directions and put integrity with null grades."""
    benchmark, [task] = await _benchmark(session, 1)
    integrity_group = await _launch(session, benchmark, [task], [task])
    await _bind(session, integrity_group, task)
    integrity_job, integrity_trial = await _trial(
        session, integrity_group, task, reward=1.0
    )
    legacy_group = await _launch(session, benchmark, [task], [task])
    low, _ = await _trial(session, legacy_group, task, reward=0.4)
    high, _ = await _trial(session, legacy_group, task, reward=0.7)
    missing, _ = await _trial(session, legacy_group, task, reward=None)
    await drain_score_queue(session, rebuild=False)
    params = {"task_id": str(task.task_id), "sort": "reward", "order": order}
    response = await client.get("/runs", params=params, headers=as_user(OWNER))
    assert response.status_code == 200, response.text
    rows = response.json()["items"]
    expected = [low, high] if order == "asc" else [high, low]
    assert [row["job_id"] for row in rows[:2]] == [str(job.job_id) for job in expected]
    assert [row["best_reward"] for row in rows[:2]] == (
        [0.4, 0.7] if order == "asc" else [0.7, 0.4]
    )
    assert {row["job_id"] for row in rows[2:]} == {
        str(integrity_job.job_id),
        str(missing.job_id),
    }
    assert all(row["best_reward"] is None and row["solved"] is None for row in rows[2:])
    raw = next(row for row in rows if row["job_id"] == str(integrity_job.job_id))
    assert raw["trial_machine_measures"][str(integrity_trial.trial_id)]["value"] == 1.0
    # Separate one-row pages catch a fix applied only after SQL page selection.
    paged = []
    for offset in range(4):
        page = await client.get(
            "/runs",
            params={**params, "limit": 1, "offset": offset},
            headers=as_user(OWNER),
        )
        assert page.status_code == 200, page.text
        assert page.json()["total"] == 4
        [item] = page.json()["items"]
        paged.append(item["job_id"])
    assert paged == [row["job_id"] for row in rows]


@pytest.mark.parametrize("counted_sibling", [False, True])
async def test_legacy_run_quality_preserves_counted_first_and_void_fallback(
    client, session, users, counted_sibling
):
    """Counted grades lead void siblings; all-void historical runs retain a grade."""
    benchmark, [task] = await _benchmark(session, 1)
    group = await _launch(session, benchmark, [task], [task])
    job, lower = await _trial(session, group, task, reward=0.4, member=False)
    lower.exception_type = None if counted_sibling else "RuntimeError"
    sibling = Trial(
        trial_id=uuid4(),
        job_id=job.job_id,
        task_id=task.task_id,
        task_digest=task.digest,
        task_name=task.name,
        trial_name="void-sibling",
        agent_name=lower.agent_name,
        model_name=lower.model_name,
        model_provider=lower.model_provider,
        evaluation_config=lower.evaluation_config,
        evaluation_config_digest=lower.evaluation_config_digest,
        started_at=lower.started_at,
        finished_at=lower.finished_at,
        exception_type="RuntimeError",
        submitted_by=OWNER,
        credential_source=lower.credential_source,
        harbor_payload={"_ge_evidence_authority": "batch_attested"},
    )
    session.add(sibling)
    await session.flush()
    session.add(
        TrialReward(
            trial_id=sibling.trial_id, dimension="reward", value=1.0, status="scored"
        )
    )
    stats = await session.get(Job, job.job_id)
    stats.n_total_trials = 2
    stats.n_completed_trials = int(counted_sibling)
    stats.n_errored_trials = 2 - int(counted_sibling)
    await session.flush()
    await drain_score_queue(session, rebuild=False)
    response = await client.get(
        "/runs", params={"task_id": str(task.task_id)}, headers=as_user(OWNER)
    )
    assert response.status_code == 200, response.text
    [row] = response.json()["items"]
    assert row["best_reward"] == (0.4 if counted_sibling else 1.0)
    assert row["solved"] is (not counted_sibling)
