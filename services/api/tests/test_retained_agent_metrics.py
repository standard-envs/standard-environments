"""Retained multi-step agent metadata is read without inventing missing totals."""

import json

import pytest

from ge_api.services import results
from ge_api.services import retained_agent_metadata as retained_readers
from ge_api.services.retained_job_metrics import harbor_inventory_matches


def _write(path, payload):
    """Write one bounded fixture in the retained artifact layout."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload))


def test_review_retained_projection_excludes_arbitrary_metrics_and_identity(tmp_path):
    """Persist bounded supported metrics and identity without changing artifacts."""
    path = tmp_path / "agent/trajectory.json"
    _write(
        path,
        {
            "agent": {
                "name": "codex",
                "model_name": ["invalid"],
                "extra": {"reasoning_effort": "high", "debug": "x" * 1_000_000},
            },
            "final_metrics": {
                "total_prompt_tokens": 10,
                "total_cached_tokens": 0,
                "total_completion_tokens": 2,
                "total_cost_usd": 0.2,
                "debug": "x" * 1_000_000,
                "extra": {
                    "cost_source": "litellm_estimate",
                    "total_cache_creation_input_tokens": 3,
                    "debug": "x" * 1_000_000,
                },
            },
        },
    )
    original = path.read_bytes()
    summary = results.collect_retained_agent_metrics(tmp_path)
    assert len(json.dumps(summary)) < 2_000
    assert summary["known_prompt_tokens"] == 10
    assert summary["estimated_cost_usd"] == 0.2
    assert summary["trajectories"][0]["model_name"] is None
    assert summary["trajectories"][0]["metrics"]["extra"] == {
        "cost_source": "litellm_estimate",
        "total_cache_creation_input_tokens": 3,
    }
    assert path.read_bytes() == original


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
    assert (results.collect_atif_final_metrics(tmp_path) or {}).get(
        "total_cost_usd"
    ) is None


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


def test_step_trajectories_override_a_stale_root_summary(tmp_path):
    """A root aggregate cannot hide the other retained agent trajectories."""
    _write(
        tmp_path / "agent/trajectory.json", {"final_metrics": {"total_cost_usd": 1.0}}
    )
    for name in ("first", "second"):
        _write(
            tmp_path / "steps" / name / "agent/trajectory.json",
            {"final_metrics": {"total_cost_usd": 1.0}},
        )
    assert results.collect_atif_final_metrics(tmp_path) == {"total_cost_usd": 2.0}


def test_harbor_partial_step_usage_is_not_a_complete_total():
    """One step reporting usage never turns an unknown sibling into zero."""
    payload = {
        "step_results": [
            {"agent_result": {"n_input_tokens": 10, "cost_usd": 0.2}},
            {"agent_result": None},
        ]
    }
    assert results._token_cost_totals(payload) == (None, None, None, None)


def test_a_step_that_started_no_agent_is_not_unknown_usage():
    """A step Harbor skipped reports no usage, so the steps that ran still total."""
    payload = {
        "step_results": [
            {
                "agent_result": {
                    "n_input_tokens": 10,
                    "n_cache_tokens": 4,
                    "n_output_tokens": 5,
                    "cost_usd": 0.25,
                }
            },
            {"agent_result": None, "agent_skipped": True},
        ]
    }
    assert results._token_cost_totals(payload) == (10, 4, 5, 0.25)


def test_a_skipped_step_owes_no_retained_trajectory(tmp_path):
    """Harbor leaves a skipped step's agent folder empty, which is not missing usage."""
    _write(
        tmp_path / "steps/call_01/agent/trajectory.json",
        {"final_metrics": {"total_cost_usd": 0.5, "total_prompt_tokens": 10}},
    )
    (tmp_path / "steps/report/agent").mkdir(parents=True)
    _write(
        tmp_path / "result.json",
        {
            "step_results": [
                {"step_name": "call_01", "agent_result": {}},
                {"step_name": "report", "agent_result": None, "agent_skipped": True},
            ]
        },
    )
    assert results.collect_atif_final_metrics(tmp_path) == {
        "total_cost_usd": 0.5,
        "total_prompt_tokens": 10,
    }


def test_a_skipped_step_is_left_out_of_the_trajectory_inventory():
    """Only the steps that started an agent are expected to have retained one."""
    record = {"step_results": [{"agent_result": {}}, {"agent_skipped": True}]}
    assert harbor_inventory_matches(record, {"total_trajectories": 1})


def test_missing_agent_directory_counts_as_expected_trajectory(tmp_path):
    """Missing the entire agent folder reduces coverage just like missing metrics."""
    _write(
        tmp_path / "steps/first/agent/trajectory.json",
        {"final_metrics": {"total_prompt_tokens": 10}},
    )
    (tmp_path / "steps/second/verifier").mkdir(parents=True)
    summary = results.collect_retained_agent_metrics(tmp_path)
    assert summary["total_trajectories"] == 2
    assert summary["observed_trajectories"] == 1
    assert summary["known_prompt_tokens"] == 10
    assert summary["prompt_tokens_covered_trajectories"] == 1
    assert results.collect_atif_final_metrics(tmp_path) is None


def test_codex_session_uses_last_cumulative_usage_once(tmp_path):
    """Repeated usage events are cumulative; reasoning is already in output tokens."""
    _write(
        tmp_path / "agent/trajectory.json",
        {"agent": {"name": "codex"}, "final_metrics": None},
    )
    events = [
        {
            "type": "event_msg",
            "payload": {
                "type": "token_count",
                "info": {
                    "total_token_usage": {
                        "input_tokens": value,
                        "cached_input_tokens": 0,
                        "output_tokens": 7,
                        "reasoning_output_tokens": 5,
                    }
                },
            },
        }
        for value in (10, 20, 20)
    ]
    path = tmp_path / "agent/sessions/run.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text("\n".join(json.dumps(event) for event in events))
    assert results.collect_atif_final_metrics(tmp_path) == {
        "total_prompt_tokens": 20,
        "total_cached_tokens": 0,
        "total_completion_tokens": 7,
    }


def test_per_call_usage_fills_null_final_metrics_without_summing_both(tmp_path):
    """Sealed totals take precedence over an overlapping per-call breakdown."""
    payload = {
        "final_metrics": {"total_prompt_tokens": 30},
        "steps": [
            {
                "source": "agent",
                "metrics": {"prompt_tokens": 10, "completion_tokens": 3},
            },
            {
                "source": "agent",
                "metrics": {"prompt_tokens": 10, "completion_tokens": 4},
            },
        ],
    }
    _write(tmp_path / "agent/trajectory.json", payload)
    assert results.collect_atif_final_metrics(tmp_path) == {
        "total_prompt_tokens": 30,
        "total_completion_tokens": 7,
    }


async def test_split_regrade_metrics_come_from_agent_execution(session, users):
    """Grader context and gateway counters cannot replace source agent usage."""
    from uuid import uuid4

    from test_transcript_projection_rows import _result

    from ge_api.db.tables import Trial
    from ge_core.models.trial import CostMeasurementSource

    trial_id = uuid4()
    payload = _result(trial_id)
    payload["agent_result"] = {
        "n_input_tokens": 900,
        "n_cache_tokens": 0,
        "n_output_tokens": 900,
        "cost_usd": 9.0,
    }
    source = {
        **payload,
        "agent_result": {
            "n_input_tokens": 100,
            "n_cache_tokens": 10,
            "n_output_tokens": 20,
            "cost_usd": 0.5,
        },
    }
    await results.ingest_trial_result(
        session,
        payload,
        submitted_by="dev-admin",
        _evidence=results._TrialEvidence(
            authority="host_attested", agent_record=source
        ),
    )
    trial = await session.get(Trial, trial_id)
    assert (
        trial.n_input_tokens,
        trial.n_cache_tokens,
        trial.n_output_tokens,
        trial.cost_usd,
    ) == (100, 10, 20, 0.5)
    assert trial.cost_measurement_source is CostMeasurementSource.HARBOR_CONTEXT


def test_resumed_codex_session_snapshots_are_not_added_twice(tmp_path):
    """Copied rollouts of a resumed session describe one cumulative total."""
    _write(
        tmp_path / "agent/trajectory.json",
        {"agent": {"name": "codex"}, "final_metrics": None},
    )
    for name, tokens in [("first", 10), ("second", 20)]:
        events = [
            {"type": "session_meta", "payload": {"id": "same-session"}},
            {
                "type": "event_msg",
                "payload": {
                    "type": "token_count",
                    "info": {
                        "total_token_usage": {
                            "input_tokens": tokens,
                            "output_tokens": 3,
                        }
                    },
                },
            },
        ]
        path = tmp_path / "agent/sessions" / f"{name}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(json.dumps(event) for event in events))
    assert results.collect_atif_final_metrics(tmp_path) == {
        "total_prompt_tokens": 20,
        "total_completion_tokens": 3,
    }


async def test_partial_retained_usage_is_exposed_without_a_complete_trial_total(
    session, users
):
    """An eight-step trial reports the known six-step subtotal with its coverage."""
    from uuid import uuid4

    from test_transcript_projection_rows import _result

    from ge_api.db.tables import Trial
    from ge_api.schemas import TrialRead
    from ge_core.harbor.trajectory_metrics import summarize_trajectories

    trial_id = uuid4()
    payload = _result(trial_id)
    context = {
        "n_input_tokens": 0,
        "n_cache_tokens": 0,
        "n_output_tokens": 0,
        "cost_usd": 0,
    }
    payload.update(
        agent_result=None, step_results=[{"agent_result": context} for _ in range(8)]
    )
    metrics = [
        {"total_prompt_tokens": 100, "total_completion_tokens": 10} for _ in range(6)
    ] + [{}, {}]
    retained = summarize_trajectories([{} for _ in range(8)], metrics)
    await results.ingest_trial_result(
        session,
        payload,
        submitted_by="dev-admin",
        _evidence=results._TrialEvidence(
            authority="host_attested", retained_metrics=retained
        ),
    )
    trial = await session.get(Trial, trial_id)
    read = TrialRead.model_validate(trial)
    assert read.cost_usd is None
    assert read.n_input_tokens is None
    assert read.n_output_tokens is None
    assert read.retained_metrics.total_trajectories == 8
    assert read.retained_metrics.prompt_tokens_covered_trajectories == 6
    assert read.retained_metrics.known_prompt_tokens == 600


def test_codex_session_budget_keeps_observed_effort_and_later_atif(
    tmp_path, monkeypatch
):
    """Session limits do not erase known effort or skip later retained metadata."""
    for name, effort in [("first", "high"), ("second", "medium")]:
        _write(
            tmp_path / "steps" / name / "agent/trajectory.json",
            {"agent": {"name": "codex", "extra": {"reasoning_effort": effort}}},
        )
    session = tmp_path / "steps/first/agent/sessions/run.jsonl"
    session.parent.mkdir(parents=True)
    session.write_text(" " * 257)
    monkeypatch.setattr(retained_readers, "_MAX_ATIF_BYTES", 256)
    assert results.collect_reasoning_efforts(tmp_path) == ("high", "medium")


def test_codex_session_bad_line_does_not_hide_later_turn_context(tmp_path):
    """One truncated event does not invalidate subsequent recorded turn effort."""
    _write(tmp_path / "agent/trajectory.json", {"agent": {"name": "codex"}})
    session = tmp_path / "agent/sessions/run.jsonl"
    session.parent.mkdir(parents=True)
    event = {"type": "turn_context", "payload": {"effort": "high"}}
    session.write_text("{truncated\n" + json.dumps(event) + "\n")
    assert results.collect_reasoning_efforts(tmp_path) == ("high",)


def test_explicit_atif_effort_without_codex_sessions(tmp_path):
    """An agent's explicit ATIF effort is retained without Codex session evidence."""
    _write(
        tmp_path / "agent/trajectory.json",
        {"agent": {"name": "terminus-2", "extra": {"reasoning_effort": "low"}}},
    )
    assert results.collect_reasoning_efforts(tmp_path) == ("low",)


def test_missing_step_agent_directory_leaves_trial_cost_unknown(tmp_path):
    """A retained step without agent output still requires its own cost total."""
    _write(
        tmp_path / "steps/first/agent/trajectory.json",
        {"final_metrics": {"total_cost_usd": 0.5}},
    )
    (tmp_path / "steps/second/verifier").mkdir(parents=True)
    assert results.collect_atif_final_metrics(tmp_path) is None


def test_aggregate_trajectory_budget_prevents_any_payload_parse(tmp_path, monkeypatch):
    """Individually bounded step files cannot exceed the shared parsing budget."""
    for name in ("first", "second"):
        _write(
            tmp_path / "steps" / name / "agent/trajectory.json",
            {
                "agent": {"name": "codex", "extra": {"reasoning_effort": "high"}},
                "final_metrics": {"total_cost_usd": 0.5},
            },
        )
    monkeypatch.setattr(retained_readers, "_MAX_ATIF_BYTES", 160)

    def unexpected_parse(_agent):
        """Fail if an over-budget trial starts allocating parsed payloads."""
        raise AssertionError("over-budget payload parsed")

    monkeypatch.setattr(retained_readers, "_atif_document", unexpected_parse)
    assert results.collect_atif_final_metrics(tmp_path) is None
    assert results.collect_reasoning_efforts(tmp_path) == ()


def test_session_file_count_is_bounded_before_opening(tmp_path, monkeypatch):
    """Too many tiny sessions cannot turn bounded bytes into unbounded CAS reads."""
    from pathlib import Path

    _write(
        tmp_path / "agent/trajectory.json",
        {"agent": {"name": "codex", "extra": {"reasoning_effort": "high"}}},
    )
    for number in range(3):
        _write(tmp_path / f"agent/sessions/{number}.jsonl", {})
    monkeypatch.setattr(
        retained_readers, "_MAX_RETAINED_SESSION_FILES", 2, raising=False
    )
    original_open = Path.open

    def guarded_open(path, *args, **kwargs):
        """Reject session I/O while allowing the bounded ATIF metadata read."""
        assert path.suffix != ".jsonl", "over-budget session opened"
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", guarded_open)
    assert results.collect_reasoning_efforts(tmp_path) == ("high",)


def test_session_file_count_budget_is_shared_across_steps(tmp_path, monkeypatch):
    """Earlier recorded effort survives when later sessions exhaust the file cap."""
    for name, effort, count in [("first", "high", 1), ("second", "low", 2)]:
        _write(
            tmp_path / "steps" / name / "agent/trajectory.json",
            {"agent": {"name": "codex"}},
        )
        for number in range(count):
            _write(
                tmp_path / "steps" / name / f"agent/sessions/{number}.jsonl",
                {"type": "turn_context", "payload": {"effort": effort}},
            )
    monkeypatch.setattr(
        retained_readers, "_MAX_RETAINED_SESSION_FILES", 2, raising=False
    )
    assert results.collect_reasoning_efforts(tmp_path) == ("high",)


def test_usage_session_file_count_is_bounded_before_stat(tmp_path, monkeypatch):
    """Too many session files leave usage unknown without issuing remote stat reads."""
    from pathlib import Path

    _write(
        tmp_path / "agent/trajectory.json",
        {"agent": {"name": "codex"}, "final_metrics": {"total_cost_usd": 0.5}},
    )
    for number in range(3):
        _write(tmp_path / f"agent/sessions/{number}.jsonl", {})
    monkeypatch.setattr(retained_readers, "_MAX_RETAINED_SESSION_FILES", 2)
    original_stat = Path.stat

    def guarded_stat(path, *args, **kwargs):
        """Reject bare session size stats; type probes pass follow_symlinks."""
        assert path.suffix != ".jsonl" or kwargs, "over-budget session inspected"
        return original_stat(path, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", guarded_stat)
    summary = results.collect_retained_agent_metrics(tmp_path)
    assert summary["known_cost_usd"] == 0.5
    assert summary["prompt_tokens_covered_trajectories"] == 0
    assert results._session_metrics(tmp_path / "agent") == {}


def test_usage_session_file_count_budget_is_shared_across_steps(tmp_path, monkeypatch):
    """Known earlier usage stays partial when later steps exhaust the session cap."""
    for name, count in [("first", 1), ("second", 2)]:
        _write(
            tmp_path / "steps" / name / "agent/trajectory.json",
            {"agent": {"name": "codex"}},
        )
        for number in range(count):
            _write(
                tmp_path / "steps" / name / f"agent/sessions/{number}.jsonl",
                {
                    "type": "event_msg",
                    "payload": {
                        "type": "token_count",
                        "info": {
                            "total_token_usage": {
                                "input_tokens": 10,
                                "output_tokens": 3,
                            }
                        },
                    },
                },
            )
    monkeypatch.setattr(retained_readers, "_MAX_RETAINED_SESSION_FILES", 2)
    summary = results.collect_retained_agent_metrics(tmp_path)
    assert summary["known_prompt_tokens"] == 10
    assert summary["prompt_tokens_covered_trajectories"] == 1
    assert summary["total_trajectories"] == 2
    assert results.collect_atif_final_metrics(tmp_path) is None


def test_ingestion_metadata_reads_each_trajectory_once(tmp_path, monkeypatch):
    """Both retained projections share a single trajectory read per agent step."""
    trial = tmp_path / "trial"
    _write(
        trial / "result.json",
        {
            "id": "11111111-1111-4111-8111-111111111111",
            "trial_name": "trial",
            "agent_info": {"name": "other"},
            "verifier_environment_mode": "shared",
            "verifier_result": {"rewards": {"reward": 1}},
        },
    )
    for step, effort in [("one", "high"), ("two", "low")]:
        _write(
            trial / "steps" / step / "agent/trajectory.json",
            {
                "agent": {"name": "other", "extra": {"reasoning_effort": effort}},
                "final_metrics": {"total_cost_usd": 0.5},
            },
        )
    reads = []
    original = retained_readers._atif_document

    def read_once(agent):
        """Record actual trajectory reads while preserving the parser behavior."""
        reads.append(agent)
        return original(agent)

    monkeypatch.setattr(retained_readers, "_atif_document", read_once)
    [candidate] = results._read_trial_results(tmp_path).candidates
    assert candidate.evidence.atif_final_metrics == {"total_cost_usd": 1.0}
    assert candidate.evidence.reasoning_efforts == ("high", "low")
    assert len(reads) == len(set(reads)) == 2


@pytest.mark.parametrize("limit", ["files", "bytes"])
def test_ingestion_session_budget_is_shared_without_discarding_atif(
    tmp_path, monkeypatch, limit
):
    """Later trials keep recorded metrics and ATIF effort after session I/O runs out."""

    monkeypatch.setattr(
        retained_readers, "_MAX_RETAINED_SESSION_FILES", 2 if limit == "files" else 10
    )
    for number in range(3):
        trial = tmp_path / f"trial-{number}"
        _write(
            trial / "result.json",
            {
                "id": f"11111111-1111-4111-8111-{number:012d}",
                "trial_name": trial.name,
                "agent_info": {"name": "codex"},
                "verifier_environment_mode": "shared",
                "verifier_result": {"rewards": {"reward": 1}},
            },
        )
        _write(
            trial / "agent/trajectory.json",
            {
                "agent": {"name": "codex", "extra": {"reasoning_effort": "low"}},
                "final_metrics": {"total_cost_usd": 0.5},
            },
        )
        _write(
            trial / "agent/sessions/run.jsonl",
            {
                "type": "turn_context",
                "payload": {"effort": "high", "padding": "x" * 200},
            },
        )
    if limit == "bytes":
        session_bytes = (tmp_path / "trial-0/agent/sessions/run.jsonl").stat().st_size
        monkeypatch.setattr(retained_readers, "_MAX_ATIF_BYTES", 2 * session_bytes)
    opened = []
    original = retained_readers._open_retained_session

    def open_session(path, *args, **kwargs):
        """Count session objects actually opened, excluding trajectory metadata."""
        if path.suffix == ".jsonl":
            opened.append(path)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(retained_readers, "_open_retained_session", open_session)
    candidates = results._read_trial_results(tmp_path).candidates
    assert len(opened) == 2
    assert [candidate.evidence.atif_final_metrics for candidate in candidates] == [
        {"total_cost_usd": 0.5},
        {"total_cost_usd": 0.5},
        {"total_cost_usd": 0.5},
    ]
    assert [candidate.evidence.reasoning_efforts for candidate in candidates] == [
        ("high", "low"),
        ("high", "low"),
        ("low",),
    ]


def test_ingestion_reads_each_session_once_for_usage_and_effort(tmp_path, monkeypatch):
    """A session's cumulative usage and recorded effort share a bounded parse."""
    import os

    trial = tmp_path / "trial"
    _write(
        trial / "result.json",
        {
            "id": "11111111-1111-4111-8111-111111111111",
            "trial_name": "trial",
            "agent_info": {"name": "codex"},
            "verifier_environment_mode": "shared",
            "verifier_result": {"rewards": {"reward": 1}},
        },
    )
    _write(
        trial / "agent/trajectory.json",
        {"agent": {"name": "codex", "model_name": "model", "version": "1.0"}},
    )
    session = trial / "agent/sessions/session.jsonl"
    session.parent.mkdir(parents=True)
    session.write_text(
        "\n".join(
            json.dumps(event)
            for event in [
                {"type": "turn_context", "payload": {"effort": "high"}},
                {
                    "type": "event_msg",
                    "payload": {
                        "type": "token_count",
                        "info": {
                            "total_token_usage": {
                                "input_tokens": 10,
                                "cached_input_tokens": 2,
                                "output_tokens": 3,
                            }
                        },
                    },
                },
            ]
        )
    )
    reads = []
    original = os.open

    def count_session(path, *args, **kwargs):
        """Count physical session opens (the reader's NOFOLLOW os.open)."""
        if str(path).endswith(".jsonl"):
            reads.append(path)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", count_session)
    [candidate] = results._read_trial_results(tmp_path).candidates
    assert candidate.evidence.reasoning_efforts == ("high",)
    assert candidate.evidence.retained_metrics["known_prompt_tokens"] == 10
    assert candidate.evidence.retained_metrics["known_cached_tokens"] == 2
    assert candidate.evidence.retained_metrics["known_completion_tokens"] == 3
    assert len(reads) == len(set(reads)) == 1


@pytest.mark.parametrize("manifest", [False, True])
def test_step_inventory_overflow_does_not_restore_root_total(tmp_path, manifest):
    """Oversized inventories are unknown even when a root summary is retained."""
    from ge_core.layer_manifest import tree_entries
    from ge_core.task_tree import ManifestTree

    payload = {"final_metrics": {"total_cost_usd": 8.0}}
    _write(tmp_path / "agent/trajectory.json", payload)
    for index in range(1025):
        (tmp_path / "steps" / str(index)).mkdir(parents=True)
    trial = tmp_path
    if manifest:
        trial = ManifestTree(
            tuple(tree_entries(tmp_path)),
            {"agent/trajectory.json": json.dumps(payload).encode()},
        ).root
    assert results.collect_retained_agent_metadata(trial) == (None, ())


def test_manifest_step_inventory_stops_before_materializing_all_entries(tmp_path):
    """The manifest reader stops at overflow rather than sorting the full tree."""
    from ge_core.layer_manifest import tree_entries
    from ge_core.task_tree import ManifestTree

    for index in range(1026):
        (tmp_path / "steps" / str(index)).mkdir(parents=True)
    entries = tuple(tree_entries(tmp_path))
    tree = ManifestTree(entries, {})
    consumed = 0

    class CountedChildren:
        """Track indexed children and fail before an oversized inventory is consumed."""

        def __iter__(self):
            """Stop the test if discovery reads past its overflow sentinel."""
            nonlocal consumed
            for path in children:
                consumed += 1
                assert consumed <= 1025, "unbounded step inventory consumed"
                yield path

    class ForbiddenEntries:
        """Reject any repeated scan of the phase-wide manifest."""

        def __iter__(self):
            """Index construction already consumed the phase manifest once."""
            raise AssertionError("phase manifest rescanned")

    children = tree._children["steps"]
    tree._children["steps"] = CountedChildren()
    tree.entries = ForbiddenEntries()
    assert results.collect_retained_agent_metadata(tree.root) == (None, ())
    assert consumed == 1025


def test_manifest_session_budget_does_not_materialize_glob(tmp_path, monkeypatch):
    """Manifest session discovery preserves ATIF evidence without sorting all files."""
    from ge_core.layer_manifest import tree_entries
    from ge_core.task_tree import ManifestPath, ManifestTree

    payload = {
        "agent": {"name": "codex", "extra": {"reasoning_effort": "high"}},
        "final_metrics": {"total_cost_usd": 0.5},
    }
    _write(tmp_path / "agent/trajectory.json", payload)
    for index in range(1025):
        _write(
            tmp_path / "agent/sessions" / f"{index}.jsonl",
            {"type": "turn_context", "payload": {"effort": "low"}},
        )
    tree = ManifestTree(
        tuple(tree_entries(tmp_path)),
        {"agent/trajectory.json": json.dumps(payload).encode()},
    )

    def refuse_unbounded_glob(*args, **kwargs):
        """A manifest glob materializes all descendants before yielding matches."""
        raise AssertionError("unbounded manifest glob used")

    monkeypatch.setattr(ManifestPath, "glob", refuse_unbounded_glob)
    assert results.collect_retained_agent_metadata(tree.root) == (
        {"total_cost_usd": 0.5},
        ("high",),
    )


@pytest.mark.parametrize("authority", ["host_attested", "batch_attested"])
@pytest.mark.parametrize("conflict", [False, True])
@pytest.mark.parametrize("cost_kind", ["none", "copied_estimate", "provider"])
async def test_protected_replay_backfills_usage_without_rewriting_receipt(
    session, users, authority, conflict, cost_kind
):
    """Matching receipts gain derived usage; conflicts preserve every existing field."""
    from uuid import uuid4

    import sqlalchemy as sa
    from test_transcript_projection_rows import _result

    from ge_api.db.tables import Job, JobSubmission, Trial, TrialReward
    from ge_core.harbor.trajectory_metrics import (
        RETAINED_METRICS_KEY,
        summarize_trajectories,
    )

    job_id, trial_id = uuid4(), uuid4()
    session.add(JobSubmission(job_id=job_id, submitted_by="dev-admin"))
    await session.flush()
    job_payload = {results._EVIDENCE_JOB_HMAC: "original"}
    if cost_kind != "none":
        job_payload["stats"] = {"cost_usd": 0.25}
    recorded_cost = {"none": 0, "copied_estimate": 0.25, "provider": 0.75}[cost_kind]
    job = Job(
        job_id=job_id,
        n_total_trials=1,
        cost_usd=recorded_cost,
        harbor_payload=job_payload,
    )
    session.add(job)
    await session.flush()
    payload = _result(trial_id)
    if cost_kind != "none":
        payload["agent_result"] = {"cost_usd": 0.25}
    await results.ingest_trial_result(
        session,
        payload,
        job_id=job_id,
        submitted_by="dev-admin",
        _evidence=results._TrialEvidence(authority=authority),
    )
    await session.flush()
    trial = await session.get(Trial, trial_id)
    original_trial = dict(trial.harbor_payload)
    original_fields = (
        trial.cost_usd,
        trial.n_input_tokens,
        trial.ingested_at,
        job.ingested_at,
    )
    original_rewards = list(
        await session.scalars(
            sa.select(TrialReward.value).where(TrialReward.trial_id == trial_id)
        )
    )
    retained = summarize_trajectories(
        [
            {
                "final_metrics": {
                    "total_prompt_tokens": 100,
                    "total_completion_tokens": 10,
                    "total_cost_usd": 0.25,
                    **(
                        {"extra": {"cost_source": "litellm_estimate"}}
                        if cost_kind != "none"
                        else {}
                    ),
                }
            }
        ]
    )
    if cost_kind != "none":
        retained["trajectories"] = [
            {
                "metrics": {
                    "total_prompt_tokens": 100,
                    "total_completion_tokens": 10,
                    "estimated_cost_usd": 0.25,
                    "extra": {"cost_source": "litellm_estimate"},
                }
            }
        ]
    candidate = results._TrialCandidate(
        payload,
        results._TrialEvidence(
            authority=authority,
            receipt_digest="sha256:" + "a" * 64,
            retained_metrics=retained,
            reasoning_efforts=("high",),
        ),
    )
    for _ in range(2):
        outcome = await results._receipt_replay_outcome(
            session,
            job_id=job_id,
            job_payload=job_payload,
            job_replay_hmac="changed" if conflict else "original",
            candidates=[candidate],
            n_unreadable=0,
            scrub=lambda text: text,
        )
        assert outcome is not None
        assert bool(outcome.quarantined) is conflict
        await session.flush()
    await session.refresh(trial)
    await session.refresh(job)
    if conflict:
        assert trial.harbor_payload == original_trial
        assert job.harbor_payload == job_payload
    else:
        assert trial.harbor_payload[RETAINED_METRICS_KEY]["known_prompt_tokens"] == 100
        job_summary = job.harbor_payload[RETAINED_METRICS_KEY]
        if cost_kind == "copied_estimate":
            assert job_summary["estimated_cost_usd"] == 0.25
            assert job_summary.get("recorded_cost_scope") is None
            assert job_summary["known_cost_usd"] is None
        else:
            assert job_summary["known_cost_usd"] == (
                0.75 if cost_kind == "provider" else 0.25
            )
        assert trial.harbor_payload["_ge_reasoning_efforts"] == ["high"]
        assert {
            key: value
            for key, value in trial.harbor_payload.items()
            if key not in {RETAINED_METRICS_KEY, "_ge_reasoning_efforts"}
        } == original_trial
    assert (
        trial.cost_usd,
        trial.n_input_tokens,
        trial.ingested_at,
        job.ingested_at,
    ) == original_fields
    assert (
        list(
            await session.scalars(
                sa.select(TrialReward.value).where(TrialReward.trial_id == trial_id)
            )
        )
        == original_rewards
    )


@pytest.mark.parametrize("overflow", [False, True])
def test_manifest_sessions_use_lazy_indexed_subtree(tmp_path, overflow):
    """Session discovery ignores unrelated phase entries and stops at file overflow."""
    from ge_core.layer_manifest import tree_entries
    from ge_core.task_tree import ManifestTree

    payload = {
        "agent": {"name": "codex", "extra": {"reasoning_effort": "high"}},
        "final_metrics": {"total_cost_usd": 0.5},
    }
    _write(tmp_path / "trial/agent/trajectory.json", payload)
    count = 1026 if overflow else 1
    for index in range(count):
        _write(
            tmp_path / "trial/agent/sessions/nested" / f"{index}.jsonl",
            {"type": "turn_context", "payload": {"effort": "low"}},
        )
    _write(tmp_path / "other/agent/sessions/irrelevant.jsonl", {})
    files = {
        path.relative_to(tmp_path).as_posix(): path.read_bytes()
        for path in tmp_path.rglob("*")
        if path.is_file()
    }
    tree = ManifestTree(tuple(tree_entries(tmp_path)), files)
    consumed = 0
    children = tree._children["trial/agent/sessions/nested"]

    class CountedChildren:
        """Count only the selected trial's indexed session files."""

        def __iter__(self):
            """Refuse eager enumeration beyond the overflow sentinel."""
            nonlocal consumed
            for path in children:
                consumed += 1
                assert consumed <= 1025, "unbounded session inventory consumed"
                yield path

    class ForbiddenEntries:
        """Reject session globbing or step scans across the whole phase."""

        def __iter__(self):
            """The existing parent index must satisfy all reader traversal."""
            raise AssertionError("phase manifest rescanned")

    tree._children["trial/agent/sessions/nested"] = CountedChildren()
    tree.entries = ForbiddenEntries()
    expected = ("high",) if overflow else ("high", "low")
    assert results.collect_retained_agent_metadata(tree.root / "trial") == (
        {"total_cost_usd": 0.5},
        expected,
    )
    assert consumed == (1025 if overflow else 1)


@pytest.mark.parametrize(
    "harness,effort,expected",
    [
        ("claude-code", "max", ("max",)),
        ("codex", "ultracode", ()),
        ("claude-code", "private-value", ()),
    ],
)
def test_retained_effort_uses_harness_registry(tmp_path, harness, effort, expected):
    """Harness choices survive while arbitrary metadata stays private."""
    _write(
        tmp_path / "agent/trajectory.json",
        {"agent": {"name": harness, "extra": {"reasoning_effort": effort}}},
    )
    assert results.collect_reasoning_efforts(tmp_path) == expected


def test_unreadable_step_inventory_is_optional(tmp_path, monkeypatch):
    """Unreadable step inventory cannot abort ingestion or revive root totals."""
    _write(tmp_path / "agent/trajectory.json", {"final_metrics": {"total_cost_usd": 1}})
    original = retained_readers.os.scandir

    def denied(path):
        """Deny only the step inventory."""
        if str(path).endswith("/steps"):
            raise PermissionError("unreadable retained steps")
        return original(path)

    monkeypatch.setattr(retained_readers.os, "scandir", denied)
    assert results.collect_retained_agent_metadata(tmp_path) == (None, ())


def test_session_huge_integer_is_optional(tmp_path):
    """A malformed JSON integer cannot hide later valid explicit effort."""
    _write(tmp_path / "agent/trajectory.json", {"agent": {"name": "codex"}})
    path = tmp_path / "agent/sessions/run.jsonl"
    path.parent.mkdir()
    path.write_text(
        '{"bad":'
        + "1" * 5000
        + "}\n"
        + json.dumps({"type": "turn_context", "payload": {"effort": "high"}})
    )
    assert results.collect_retained_agent_metadata(tmp_path) == (None, ("high",))


def test_special_session_is_never_opened_blocking(tmp_path, monkeypatch):
    """A retained FIFO must be rejected before any blocking text open."""
    import os
    from pathlib import Path

    _write(tmp_path / "agent/trajectory.json", {"agent": {"name": "codex"}})
    path = tmp_path / "agent/sessions/run.jsonl"
    path.parent.mkdir()
    os.mkfifo(path)
    original = Path.open

    def guarded(path, *args, **kwargs):
        """Fail instead of hanging if the old blocking FIFO open is attempted."""
        if path.name == "run.jsonl":
            raise AssertionError("blocking FIFO open attempted")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", guarded)
    assert results.collect_retained_agent_metadata(tmp_path) == (None, ())


def test_manifest_session_nonmatches_are_bounded(tmp_path):
    """Nonmatching entries consume the same traversal allowance as JSONL files."""
    from ge_core.layer_manifest import tree_entries
    from ge_core.task_tree import ManifestTree

    _write(tmp_path / "agent/trajectory.json", {"agent": {"name": "codex"}})
    _write(tmp_path / "agent/sessions/ignored.txt", {})
    files = {"agent/trajectory.json": (tmp_path / "agent/trajectory.json").read_bytes()}
    tree = ManifestTree(tuple(tree_entries(tmp_path)), files)
    children = tree._children["agent/sessions"]
    count = 0

    class ManyNonmatches:
        """Represent a large directory without allocating a large fixture."""

        def __iter__(self):
            """Reject traversal beyond the entry allowance."""
            nonlocal count
            for _ in range(4097):
                count += 1
                assert count <= 4096, "unbounded nonmatching session traversal"
                yield from children

    tree._children["agent/sessions"] = ManyNonmatches()
    assert results.collect_retained_agent_metadata(tree.root) == (None, ())
    assert count == 4096


@pytest.mark.parametrize("contexts", [6, 8])
@pytest.mark.parametrize("legacy", [False, True])
async def test_nonzero_harbor_totals_require_complete_retained_inventory(
    session, users, contexts, legacy
):
    """A six-context subtotal cannot be promoted to eight-trajectory complete usage."""
    from uuid import uuid4

    from test_transcript_projection_rows import _result

    from ge_api.db.tables import Trial
    from ge_core.harbor.trajectory_metrics import (
        RETAINED_METRICS_KEY,
        summarize_trajectories,
    )

    trial_id = uuid4()
    payload = _result(trial_id)
    payload["agent_result"] = None
    payload["step_results"] = [
        {
            "agent_result": {
                "n_input_tokens": 100,
                "n_cache_tokens": 0,
                "n_output_tokens": 10,
                "cost_usd": 0.2,
            }
        }
        for _ in range(contexts)
    ]
    summary = summarize_trajectories(
        [{}] * 8,
        [
            {
                "total_prompt_tokens": 100,
                "total_cached_tokens": 0,
                "total_completion_tokens": 10,
                "total_cost_usd": 0.2,
            }
        ]
        * 6
        + [{}, {}],
    )
    if legacy:
        await results.ingest_trial_result(session, payload, submitted_by="dev-admin")
    await results.ingest_trial_result(
        session,
        payload,
        submitted_by="dev-admin",
        _evidence=results._TrialEvidence(
            authority="host_attested",
            retained_metrics=summary,
        ),
    )
    trial = await session.get(Trial, trial_id)
    assert trial.n_input_tokens == (800 if contexts == 8 else None)
    assert trial.n_output_tokens == (80 if contexts == 8 else None)
    assert trial.cost_usd == (pytest.approx(1.6) if contexts == 8 else None)
    retained = trial.harbor_payload[RETAINED_METRICS_KEY]
    assert retained["prompt_tokens_covered_trajectories"] == contexts
    assert retained["cost_usd_covered_trajectories"] == contexts
    assert retained["known_prompt_tokens"] == (800 if contexts == 8 else 600)
