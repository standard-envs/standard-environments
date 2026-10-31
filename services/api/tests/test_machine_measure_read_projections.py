"""Machine projections retain ungraded roles and the task's mapped display score."""

from uuid import UUID

import pytest
import sqlalchemy as sa
from test_custom_benchmark_leaderboard import _launch
from test_custom_benchmark_rounds_api import OWNER, STRANGER, _benchmark, _trial
from test_human_reviews import _cohort, _open
from test_machine_measure_roles import _bind
from test_reward_map_projection import DEEP_SWE, _dimensions, _enroll

from ge_api.db.tables import Task, Trial, TrialOutcome, TrialReward
from ge_api.testing import as_user, drain_score_queue
from ge_core.models.task import TaskVisibility


async def test_runs_keep_readable_ungraded_machine_roles_and_hide_private_measures(
    client, session, users
):
    """Missing rewards retain captured and legacy roles under existing trial access."""
    benchmark, [task] = await _benchmark(session, 1)
    task.visibility = TaskVisibility.BENCHMARK
    captured = await _launch(session, benchmark, [task], [task])
    await _bind(session, captured, task)
    ungraded_job, ungraded = await _trial(session, captured, task, reward=None)
    legacy = await _launch(session, benchmark, [task], [task])
    legacy_job, legacy_trial = await _trial(session, legacy, task, reward=None)
    scored_job, scored = await _trial(session, captured, task, reward=1.0)
    hidden_job, hidden = await _trial(session, captured, task, reward=None)
    hidden.owner_only = True
    await session.flush()
    assert set(await session.scalars(sa.select(TrialReward.trial_id))) == {
        scored.trial_id
    }
    expected = {
        str(ungraded_job.job_id): (
            ungraded,
            "execution_integrity",
            None,
            "captured_group",
        ),
        str(legacy_job.job_id): (legacy_trial, "task_score", None, "legacy"),
        str(scored_job.job_id): (scored, "execution_integrity", 1.0, "captured_group"),
        str(hidden_job.job_id): (hidden, "execution_integrity", None, "captured_group"),
    }
    for user in (OWNER, STRANGER):
        listed = await client.get(
            "/trials", params={"task_id": str(task.task_id)}, headers=as_user(user)
        )
        assert listed.status_code == 200, listed.text
        listed_trials = {row["trial_id"]: row for row in listed.json()["items"]}
        response = await client.get(
            "/runs", params={"task_id": str(task.task_id)}, headers=as_user(user)
        )
        assert response.status_code == 200, response.text
        rows = {row["job_id"]: row for row in response.json()["items"]}
        assert set(rows) == set(expected)
        for job_id, (trial, role, value, origin) in expected.items():
            row = rows[job_id]
            if user == STRANGER and trial is hidden:
                assert row["trial_machine_measures"] == {}
                continue
            assert row["trial_machine_measures"] == {
                str(trial.trial_id): {
                    "source": "machine",
                    "role": role,
                    "label": "Execution integrity"
                    if role == "execution_integrity"
                    else "Machine result",
                    "value": value,
                    "status": "scored" if value is not None else "unscored",
                    "solved": None,
                    "quality_value": None,
                    "context_origin": origin,
                }
            }
            assert row["trial_rewards"] == (
                {str(trial.trial_id): value} if value is not None else {}
            )
            expected_measure = row["trial_machine_measures"][str(trial.trial_id)]
            listed_trial = listed_trials[str(trial.trial_id)]
            assert listed_trial["machine_measure"] == {
                **expected_measure,
                "solved": listed_trial["solved"],
            }
            detail = await client.get(
                f"/trials/{trial.trial_id}", headers=as_user(user)
            )
            assert detail.status_code == 200, detail.text
            assert detail.json()["machine_measure"] == {
                **expected_measure,
                "solved": detail.json()["solved"],
            }
        if user == STRANGER:
            denied = await client.get(
                f"/trials/{hidden.trial_id}", headers=as_user(user)
            )
            assert denied.status_code == 404


@pytest.mark.parametrize("literal_reward", [0.0, None])
async def test_review_export_uses_mapped_score_and_preserves_frozen_integrity(
    client, session, users, monkeypatch, bundle_storage, api_app, literal_reward
):
    """A revealed skip keeps DeepSWE's f2p score, raw dimensions and frozen role."""
    _, group_id, task_id, _ = await _cohort(
        client,
        session,
        users,
        monkeypatch,
        bundle_storage,
        api_app,
        role="execution_integrity",
    )
    task = await session.get(Task, task_id)
    await _enroll(session, task, "datacurve/deep-swe-1-1")
    trials = list(
        await session.scalars(sa.select(Trial).where(Trial.task_id == task_id))
    )
    assert len(trials) == 2
    dimensions = dict(DEEP_SWE)
    if literal_reward is not None:
        dimensions["reward"] = literal_reward
    for trial in trials:
        await _dimensions(session, trial, dimensions)
    await session.commit()
    path, opened = await _open(client, group_id, task_id)
    task.review_metadata = {
        **task.review_metadata,
        "metadata": {
            **task.review_metadata["metadata"],
            "ge": {"machine_result_role": "task_score"},
        },
    }
    await session.commit()
    saved = await client.put(
        path + "/decision",
        json={
            "presentation_id": opened["presentation_id"],
            "expected_revision": 0,
            "idempotency_key": "mapped-score-skip",
            "outcome": "skip",
        },
        headers=as_user(OWNER),
    )
    assert saved.status_code == 200, saved.text
    response = await client.get(path + "/export", headers=as_user(OWNER))
    assert response.status_code == 200, response.text
    exported = response.json()
    assert exported["presentation"]["decision"]["outcome"] == "skip"
    assert exported["contract_snapshot"]["contract"]["machine_result_role"] == (
        "execution_integrity"
    )
    measures = {UUID(row["trial_id"]): row for row in exported["machine_measures"]}
    assert set(measures) == {trial.trial_id for trial in trials}
    await drain_score_queue(session)
    runs = await client.get(
        "/runs", params={"task_id": str(task_id)}, headers=as_user(OWNER)
    )
    assert runs.status_code == 200, runs.text
    run_measures = {
        UUID(trial_id): measure
        for run in runs.json()["items"]
        for trial_id, measure in run["trial_machine_measures"].items()
    }
    for trial in trials:
        measure = measures[trial.trial_id]
        assert {
            row["dimension"]: (row["value"], row["status"])
            for row in measure["dimensions"]
        } == {name: (value, "scored") for name, value in dimensions.items()}
        assert all(row["kind"] is None for row in measure["dimensions"])
        projection = measure["projection"]
        assert projection["source"] == "machine"
        assert projection["value"] == pytest.approx(59 / 60)
        assert projection["status"] == "scored"
        assert projection["role"] == "execution_integrity"
        assert projection["quality_value"] is None
        detail = await client.get(f"/trials/{trial.trial_id}", headers=as_user(OWNER))
        assert detail.status_code == 200, detail.text
        assert detail.json()["reward_dimension"] == "f2p"
        assert detail.json()["reward"] == pytest.approx(59 / 60)
        assert detail.json()["machine_measure"]["value"] == projection["value"]
        assert run_measures[trial.trial_id]["value"] == projection["value"]
        outcome = await session.get(
            TrialOutcome, trial.trial_id, populate_existing=True
        )
        assert outcome.score_reward == pytest.approx(59 / 60)
        assert outcome.display_reward == pytest.approx(59 / 60)
