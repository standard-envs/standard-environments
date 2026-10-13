"""Retained multi-step agent metadata is read without inventing missing totals."""

import json

from ge_api.services import results


def _write(path, payload):
    """Write one bounded fixture in the retained artifact layout."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload))


def test_multistep_cost_is_the_sum_of_complete_step_measurements(tmp_path):
    """A complete set of step totals contributes once to the trial cost."""
    for name, cost in [("first", 0.25), ("second", 0.75)]:
        _write(
            tmp_path / "steps" / name / "agent/trajectory.json",
            {
                "final_metrics": {"total_cost_usd": cost, "total_prompt_tokens": 10},
            },
        )
    assert results.collect_atif_final_metrics(tmp_path) == {
        "total_cost_usd": 1.0,
        "total_prompt_tokens": 20,
    }


def test_partial_step_cost_is_not_a_trial_total(tmp_path):
    """Missing cost must remain unknown, even when another step has a cost."""
    _write(
        tmp_path / "steps/first/agent/trajectory.json",
        {
            "final_metrics": {"total_cost_usd": 0.25},
        },
    )
    _write(tmp_path / "steps/second/agent/trajectory.json", {"final_metrics": None})
    assert not (results.collect_atif_final_metrics(tmp_path) or {}).get(
        "total_cost_usd"
    )


def test_retained_codex_effort_comes_from_each_step_session(tmp_path):
    """The CLI's recorded effort overrides an absent launch flag without guessing."""
    for name, effort in [("first", "high"), ("second", "medium")]:
        _write(
            tmp_path / "steps" / name / "agent/trajectory.json",
            {
                "agent": {"name": "codex"},
            },
        )
        _write(
            tmp_path / "steps" / name / "agent/sessions/run.jsonl",
            {
                "type": "turn_context",
                "payload": {"effort": effort},
            },
        )
    assert results.collect_reasoning_efforts(tmp_path) == ("high", "medium")


def test_root_total_is_not_added_to_step_totals(tmp_path):
    """A root summary already represents the whole trial."""
    _write(
        tmp_path / "agent/trajectory.json", {"final_metrics": {"total_cost_usd": 1.0}}
    )
    _write(
        tmp_path / "steps/first/agent/trajectory.json",
        {"final_metrics": {"total_cost_usd": 1.0}},
    )
    assert results.collect_atif_final_metrics(tmp_path) == {"total_cost_usd": 1.0}


async def test_ingest_retains_only_collected_reasoning(session, users):
    """A submitted result cannot spoof the reserved trajectory projection."""
    from uuid import uuid4

    from test_transcript_projection_rows import _result

    from ge_api.db.tables import Trial

    trial_id = uuid4()
    payload = {**_result(trial_id), "_ge_reasoning_efforts": ["low"]}
    await results.ingest_trial_result(
        session,
        payload,
        submitted_by="dev-admin",
        _evidence=results._TrialEvidence(
            authority="host_attested", reasoning_efforts=("high",)
        ),
    )
    trial = await session.get(Trial, trial_id)
    assert trial.harbor_payload["_ge_reasoning_efforts"] == ["high"]
