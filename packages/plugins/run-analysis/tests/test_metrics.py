"""Observability honors ATIF optional fields and retained primary artifact boundaries."""

import json

import pytest
import ra_common
import ra_metrics
import ra_report
from ra_test_support import EARLY, fetch, multi_step_run


def test_inclusive_totals_and_zero_are_preserved():
    """Parent totals win over step usage, and reported zero is not missing."""
    found = ra_metrics.extract(
        {"agent_result": {"cost_usd": 0}},
        {
            "final_metrics": {"total_prompt_tokens": 100, "total_cost_usd": 2},
            "steps": [
                {
                    "source": "agent",
                    "llm_call_count": 3,
                    "metrics": {"prompt_tokens": 30},
                    "observation": {"results": [{"subagent_trajectory_ref": [{"session_id": "child"}]}]},
                }
            ],
        },
    )
    assert found["metrics"]["input_tokens"]["value"] == 100
    assert found["metrics"]["cost_usd"]["value"] == 0
    assert found["metrics"]["llm_calls"]["value"] == 3
    assert found["child_sessions"] == ["child"]


def test_partial_usage_and_copied_context():
    """Fallback counts only original steps and exposes missing-step coverage."""
    found = ra_metrics.extract(
        {},
        {
            "steps": [
                {"source": "agent", "is_copied_context": True, "metrics": {"prompt_tokens": 500}},
                {"source": "agent", "metrics": {"prompt_tokens": 10}},
                {"source": "agent", "message": [{"type": "text", "text": "done"}]},
            ]
        },
    )
    assert found["metrics"]["input_tokens"] == {"value": 10, "covered": 1, "eligible": 2, "source": "trajectory.steps"}
    assert found["metrics"]["llm_calls"]["value"] is None
    assert found["metrics"]["agent_steps"]["value"] == 2


def test_tool_repetition_is_separate_from_explicit_errors():
    """Repeated arguments do not invent tool failures, including string observations."""
    call = {"function_name": "shell", "arguments": {"command": "pwd"}}
    found = ra_metrics.extract(
        {},
        {
            "steps": [
                {
                    "source": "agent",
                    "tool_calls": [call, call],
                    "observation": json.dumps(
                        {
                            "results": [
                                {"content": '{"isError": false}'},
                                {"content": "Error is mentioned but this is unstructured"},
                            ]
                        }
                    ),
                },
            ]
        },
    )
    assert found["tools"] == {"shell": 2}
    assert found["metrics"]["repeated_tool_calls"]["value"] == 1
    assert found["metrics"]["tool_result_errors"]["value"] == 0
    assert found["metrics"]["tool_result_errors"]["covered"] == 1
    assert found["metrics"]["tool_result_errors"]["eligible"] == 2


def test_missing_or_non_atif_is_unknown():
    """Unsupported traces keep phase timings without making up zero tool counts."""
    found = ra_metrics.extract(
        {"agent_execution": {"started_at": "2026-10-12T12:00:00Z", "finished_at": "2026-10-12T12:00:04Z"}}, []
    )
    assert found["trace_status"] == "unavailable"
    assert "tool_calls" not in found["metrics"]
    assert found["metrics"]["agent_execution_seconds"]["value"] == 4
    assert ra_metrics.number(float("nan")) is None
    assert ra_metrics.number(True) is None


def test_report_retains_all_executions_and_artifact_provenance(api, out):
    """Recorded API fixtures produce a report even when individual files are absent."""
    index = fetch(out, EARLY)
    run = ra_report.Run(out)
    ra_report.finish(run)
    report = json.loads((out / "metrics.json").read_text())
    assert len(report["executions"]) == len(index["executions"])
    assert report["scope"] == "benchmark executions; excludes analyst usage"
    assert report["invented_claim_schema"] == ra_common.INVENTED_CLAIM_SCHEMA
    assert report["producer"] == f"run-analysis@{ra_common.plugin_version()}"
    assert all(len(e["sources"]) == 4 for e in report["executions"])
    assert all(e["sources"][-1]["path"].endswith("verifier/reward-details.json") for e in report["executions"])


def test_retained_result_recovers_version_without_exporting_agent_environment(tmp_path):
    """Older indexes recover recorded configuration without copying secrets into dashboard metrics."""
    trial = tmp_path / "raw" / "trial"
    trial.mkdir(parents=True)
    (trial / "result.json").write_text(
        json.dumps(
            {
                "config": {
                    "agent": {"kwargs": {"version": "2.1.292"}, "env": {"API_KEY": "do-not-export"}},
                    "environment": {"type": "docker"},
                }
            }
        )
    )
    found = ra_metrics.execution(tmp_path, {"files": {"dir": "raw"}, "configuration": {"agent_version": None}})
    assert found["configuration"] == {"agent_version": "2.1.292", "environment": "docker"}
    assert "do-not-export" not in json.dumps(found)


def test_nested_json_is_unavailable_instead_of_aborting_the_report(tmp_path):
    """One malformed trace cannot prevent metrics for the remaining executions."""
    path = tmp_path / "trajectory.json"
    path.write_text("[" * 10000)
    value, source = ra_metrics.read(path, tmp_path)
    assert value is None
    assert source["status"] == "malformed"
    assert ra_metrics.mapping("[" * 10000) == {}


def test_extra_usage_peak_and_invalid_timing_keep_coverage():
    """Optional per-step fields retain partial coverage and unordered time is unknown."""
    found = ra_metrics.extract(
        {"started_at": "2026-10-12T12:00:04Z", "finished_at": "2026-10-12T12:00:00Z"},
        {
            "steps": [
                {
                    "source": "agent",
                    "metrics": {
                        "prompt_tokens": 10,
                        "extra": {"reasoning_output_tokens": 3, "cache_creation_input_tokens": 4},
                    },
                },
                {"source": "agent", "metrics": {}},
            ]
        },
    )
    for key, value in (("reasoning_tokens", 3), ("cache_write_tokens", 4), ("peak_prompt_tokens", 10)):
        assert found["metrics"][key]["value"] == value
        assert (found["metrics"][key]["covered"], found["metrics"][key]["eligible"]) == (1, 2)
    assert found["metrics"]["wall_seconds"]["value"] is None


def test_oversize_artifact_remains_unknown_and_platform_usage_wins(tmp_path, monkeypatch):
    """A bounded trace read does not discard indexed usage or manufacture tool counts."""
    trial = tmp_path / "raw"
    (trial / "agent").mkdir(parents=True)
    (trial / "agent" / "trajectory.json").write_text(" " * 20)
    monkeypatch.setattr(ra_metrics, "MAX_BYTES", 10)
    result = ra_metrics.execution(
        tmp_path,
        {"files": {"dir": "raw"}, "tokens_in": 7, "cost_usd": 2, "cost_measurement_source": "model_gateway_snapshot"},
    )
    assert result["sources"][1]["status"] == "too_large"
    assert result["trace_status"] == "unavailable"
    assert result["metrics"]["input_tokens"]["value"] == 7
    assert result["metrics"]["cost_usd"] == {
        "value": 2,
        "source": "platform.model_gateway_snapshot",
        "covered": 1,
        "eligible": 1,
    }
    assert "tool_calls" not in result["metrics"]


def test_saved_report_preserves_retained_criterion_performance(tmp_path):
    """Saved reports retain scored rubric dimensions and omit errored criterion scores."""
    trial = tmp_path / "raw" / "trial"
    verifier = trial / "verifier"
    verifier.mkdir(parents=True)
    (trial / "result.json").write_text("{}")
    (verifier / "reward-details.json").write_text(
        json.dumps(
            {
                "rubric": {
                    "recall": {
                        "criteria": [
                            {"id": "bug-a", "name": "Known bug", "value": 1},
                            {"id": "bug-b", "value": 0},
                        ]
                    }
                },
                "quality": [
                    {
                        "criteria": [
                            {"name": "Explanation", "value": 0.75},
                            {"name": "Broken judge", "value": 1, "error": "timeout"},
                        ]
                    }
                ],
            }
        )
    )
    found = ra_metrics.execution(tmp_path, {"files": {"dir": "raw"}})
    assert found["criteria"] == [
        {"dimension": "recall", "criterion_id": "bug-a", "name": "Known bug", "score": 1},
        {"dimension": "recall", "criterion_id": "bug-b", "name": "bug-b", "score": 0},
        {"dimension": "quality", "criterion_id": "Explanation", "name": "Explanation", "score": 0.75},
    ]


@pytest.mark.parametrize("oversized_field", ["usage", "criterion"])
def test_huge_json_integer_does_not_abort_saved_report(tmp_path, oversized_field):
    """Valid JSON beyond float range stays unavailable without losing other trial metrics."""
    huge = 10**3999
    trial = tmp_path / "raw" / "trial"
    (trial / "verifier").mkdir(parents=True)
    result = {"agent_result": {"n_input_tokens": 23, "n_output_tokens": 7, "cost_usd": 0}}
    criteria = [{"name": "Normal", "value": 0.5}, {"name": "Zero", "value": 0}]
    if oversized_field == "usage":
        result["agent_result"]["n_input_tokens"] = huge
    else:
        criteria.append({"name": "Unusable", "value": huge})
    (trial / "result.json").write_text(json.dumps(result))
    (trial / "verifier" / "reward-details.json").write_text(json.dumps({"quality": {"criteria": criteria}}))
    report = ra_metrics.report(
        tmp_path,
        {
            "tasks": {"task": {"name": "Real-shaped task"}},
            "executions": [{"execution_id": "execution", "task_id": "task", "files": {"dir": "raw"}}],
        },
        {},
    )
    execution = report["executions"][0]
    assert execution["metrics"]["input_tokens"]["value"] == (None if oversized_field == "usage" else 23)
    assert execution["metrics"]["input_tokens"]["covered"] == (0 if oversized_field == "usage" else 1)
    assert execution["metrics"]["output_tokens"]["value"] == 7
    assert execution["metrics"]["cost_usd"]["value"] == 0
    assert execution["criteria"] == [
        {"dimension": "quality", "criterion_id": "Normal", "name": "Normal", "score": 0.5},
        {"dimension": "quality", "criterion_id": "Zero", "name": "Zero", "score": 0},
    ]
    assert execution["sources"][0]["status"] == "available"
    assert execution["sources"][3]["status"] == "available"
    json.dumps(report, allow_nan=False)


def test_criterion_identity_survives_dimension_and_display_name_collisions():
    """Dimension and upstream ID distinguish scored rows through legacy/component wrappers."""
    found = ra_metrics.criterion_scores(
        {
            "rubric": {
                "recall": [
                    {"criteria": [{"id": "same-id", "name": "Repeated name", "value": 1}]},
                    {"criteria": [{"id": "other-id", "name": "Repeated name", "value": 0}]},
                ]
            },
            "precision": {"criteria": [{"id": "same-id", "name": "Repeated name", "value": 0.5}]},
        }
    )
    assert found == [
        {"dimension": "recall", "criterion_id": "same-id", "name": "Repeated name", "score": 1},
        {"dimension": "recall", "criterion_id": "other-id", "name": "Repeated name", "score": 0},
        {"dimension": "precision", "criterion_id": "same-id", "name": "Repeated name", "score": 0.5},
    ]


def test_criterion_identity_uses_upstream_fallback_policy_without_invention():
    """Explicit IDs beat colliding legacy names; absent identities cannot be charted."""
    assert ra_metrics.criterion_scores({"criteria": [{"name": "Unscoped", "value": 1}]}) == []
    found = ra_metrics.criterion_scores(
        {
            "quality": [
                {
                    "criteria": [
                        {"name": "explicit", "value": 0},
                        {"id": "explicit", "name": "Display", "value": 1},
                        {"name": "legacy", "value": 0.5},
                        {"value": 1},
                    ]
                },
                {"criteria": [{"name": "legacy", "value": 1}]},
            ]
        }
    )
    assert found == [
        {"dimension": "quality", "criterion_id": "explicit", "name": "Display", "score": 1},
        {"dimension": "quality", "criterion_id": "legacy", "name": "legacy", "score": 0.5},
    ]


def test_repeated_explicit_criterion_identity_is_unavailable():
    """Conflicting explicit IDs cannot become two observations of one criterion."""
    assert (
        ra_metrics.criterion_scores(
            {
                "recall": [
                    {"criteria": [{"id": "bug", "name": "First", "value": 1}]},
                    {"criteria": [{"id": "bug", "name": "Second", "value": 0}]},
                ]
            }
        )
        == []
    )


def test_platform_effort_survives_missing_artifacts(tmp_path):
    """Saved configuration separates effort variants even with no retained result.json."""
    import ra_compare
    import ra_fetch

    class Api:
        """Only trial metadata is available; there are no retained artifact files."""

        def json(self, path):
            """Return the trial promoted metadata for the requested effort arm."""
            return {
                "trial_id": path.rsplit("/", 1)[-1],
                "status": "succeeded",
                "reward": 1,
                "agent_name": "codex",
                "model_name": "m",
                "reasoning_effort": self.effort,
            }

    api = Api()
    rows = []
    for effort in ("low", "high"):
        api.effort = effort
        execution = ra_fetch.job_executions(
            api,
            {
                "job_id": "j",
                "task_id": "t",
                "status": "succeeded",
                "trial_ids": ["a4af93f9-2c41-4558-b7ae-13764f3b526b"],
            },
            None,
            target={"harness_version": "1.2", "model_provider": "openai", "judge": {"model": "judge"}},
        )[0]
        saved = ra_metrics.execution(tmp_path, execution)
        assert saved["configuration"]["reasoning_effort"] == effort
        assert saved["configuration"]["agent_version"] == "1.2"
        assert saved["configuration"]["model_provider"] == "openai"
        assert saved["configuration"]["judge"] == {"model": "judge"}
        rows.append(saved)
    assert len(ra_compare.groups({"schema": 1, "extractor_version": 1, "executions": rows})) == 2


@pytest.mark.parametrize("with_trial", [False, True])
def test_frozen_job_configuration_contract(tmp_path, with_trial):
    """Shared job fields survive saved reports and separate every recorded cohort."""
    from pathlib import Path

    import ra_compare
    import ra_fetch

    fixture = json.loads((Path(__file__).parent / "fixtures/frozen_configuration.json").read_text())

    class Api:
        """Supply one recorded trial without artifact files."""

        def json(self, path):
            """Return the identity of the requested trial."""
            return {"trial_id": path.rsplit("/", 1)[-1], "agent_name": "codex", "model_name": "m"}

    def saved(fields):
        """Project the frozen job through the production saved-report extractor."""
        job = {
            "job_id": "j",
            "task_id": "t",
            "status": "failed",
            "trial_ids": ["a4af93f9-2c41-4558-b7ae-13764f3b526b"] if with_trial else [],
            **fields,
        }
        return ra_metrics.execution(tmp_path, ra_fetch.job_executions(Api(), job, None)[0])

    baseline = saved(fixture["job"])
    assert fixture["configuration"].items() <= baseline["configuration"].items()
    assert "environment" not in baseline["configuration"]
    for field, value in fixture["changes"].items():
        assert ra_compare.configuration(saved({**fixture["job"], field: value})) != ra_compare.configuration(
            baseline
        ), field
    reordered = {
        key: dict(reversed(list(value.items()))) if isinstance(value, dict) else value
        for key, value in fixture["job"].items()
    }
    assert ra_compare.configuration(saved(reordered)) == ra_compare.configuration(baseline)
    changed_order = {
        **fixture["job"],
        "model_load_settings": {
            **fixture["job"]["model_load_settings"],
            "llama_extra_args": list(reversed(fixture["job"]["model_load_settings"]["llama_extra_args"])),
        },
    }
    assert ra_compare.configuration(saved(changed_order)) != ra_compare.configuration(baseline)
    folder = tmp_path / "raw/missing"
    folder.mkdir(parents=True)
    (folder / "result.json").write_text(json.dumps({"config": {"environment": {"type": "docker"}}}))
    observed = saved(fixture["job"])["configuration"]
    assert observed["environment"] == "docker"
    assert observed["execution_lane"] == "gcpbatch"


def test_multi_step_agent_time_sums_each_step_execution():
    """Multi-step tasks record agent time per step, as the recorded team trial 1b5d4bba does."""
    steps = [
        {
            "step_name": "security",
            "agent_execution": {"started_at": "2026-10-13T17:45:07Z", "finished_at": "2026-10-13T17:50:27Z"},
        },
        {
            "step_name": "tests",
            "agent_execution": {"started_at": "2026-10-13T17:50:30Z", "finished_at": "2026-10-13T17:54:59Z"},
        },
    ]
    found = ra_metrics.extract({"agent_execution": None, "step_results": steps}, [])
    assert found["metrics"]["agent_execution_seconds"] == {
        "value": 320 + 269,
        "source": "result.step_results.agent_execution",
        "covered": 2,
        "eligible": 2,
    }
    partial = ra_metrics.extract({"step_results": [*steps, {"step_name": "late", "agent_execution": None}]}, [])
    assert (
        partial["metrics"]["agent_execution_seconds"]["covered"],
        partial["metrics"]["agent_execution_seconds"]["eligible"],
    ) == (2, 3)


def test_known_bug_description_is_retained_for_display():
    """Answer-key criteria keep their plain-language description beside the bare criterion ID."""
    found = ra_metrics.criterion_scores(
        {
            "validator": {
                "recall": {
                    "criteria": [{"id": "vo-t01-k01", "value": 0, "description": "The /health check is hard-coded."}]
                }
            }
        }
    )
    assert found == [
        {
            "dimension": "recall",
            "criterion_id": "vo-t01-k01",
            "name": "vo-t01-k01",
            "score": 0,
            "description": "The /health check is hard-coded.",
        }
    ]


def test_rewardkit_0_2_group_components_keep_their_dimension():
    """RewardKit 0.2 nests a dimension's criteria files under components[].detail."""
    # Shape written by rewardkit.run 0.2.1 for two files in `quality/`.
    found = ra_metrics.criterion_scores(
        {
            "quality": {
                "kind": "group",
                "score": 0.75,
                "aggregation": "weighted-mean",
                "components": [
                    {
                        "name": "content",
                        "weight": 1.0,
                        "detail": {
                            "score": 1.0,
                            "kind": "programmatic",
                            "criteria": [{"name": "file_contains:a.txt", "value": 1.0}],
                        },
                    },
                    {
                        "name": "files",
                        "weight": 1.0,
                        "detail": {
                            "score": 0.5,
                            "kind": "programmatic",
                            "criteria": [{"name": "file_exists:missing.txt", "value": 0.0}],
                        },
                    },
                ],
            }
        }
    )
    assert [(row["dimension"], row["criterion_id"], row["score"]) for row in found] == [
        ("quality", "file_contains:a.txt", 1.0),
        ("quality", "file_exists:missing.txt", 0.0),
    ]


STEPS = ["security", "tests", "correctness", "architecture", "code_quality", "compliance", "language", "validator"]


def test_a_multi_step_trial_is_measured_from_each_steps_files(tmp_path):
    """Analysis 599006a8 (2026-10-27): its 50 executions are eight-step code reviews, and metrics.json
    called every trace unavailable with no tools or criteria, since only agent/ and verifier/ were
    read. Execution 10ee1099's steps now give its tools, grading breakdown and per-step usage."""
    entry = multi_step_run(tmp_path / "out")

    found = ra_metrics.execution(tmp_path / "out", entry)

    assert found["trace_status"] == "available"
    assert (found["tools"], found["inner_tools"]) == ({"exec": 102}, {"exec_command": 104})
    assert {name: found["commands"][name] for name in ("cat", "sed", "git")} == {"cat": 40, "sed": 36, "git": 16}
    assert found["metrics"]["tool_calls"] == {
        "value": 102,
        "source": "trajectory.steps.tool_calls",
        "covered": 8,
        "eligible": 8,
    }
    assert found["metrics"]["verifier_seconds"]["source"] == "result.step_results.verifier"
    assert found["metrics"]["input_tokens"]["value"] == entry["tokens_in"]
    assert (found["metrics"]["weighted_recall"]["value"], found["metrics"]["submitted_findings"]["value"]) == (0.0, 8.0)
    assert [(c["dimension"], c["criterion_id"], c["score"]) for c in found["criteria"]] == [
        ("validator/recall", f"pr-709-g0{n}", 0.0) for n in (2, 3, 4, 5)
    ]
    assert [s["step_name"] for s in found["steps"]] == STEPS
    security = found["steps"][0]
    assert (security["input_tokens"], security["turns"], security["tool_calls"], security["status"]) == (
        5951138,
        14,
        14,
        "scored",
    )
    assert found["steps"][-1]["rewards"] == {"reward": 0.0, "recall": 0.0, "format": 1.0, "findings": 8.0}


def test_a_step_that_started_no_agent_owes_no_usage_time_or_transcript(tmp_path):
    """Harbor's `agent_skipped` step leaves agent/ empty yet still grades: its usage is not missing,
    and it must not void the transcripts of the steps that did run an agent."""
    entry = multi_step_run(tmp_path / "out")
    trial = next(p for p in (tmp_path / "out" / entry["files"]["dir"]).iterdir() if (p / "result.json").is_file())
    result = json.loads((trial / "result.json").read_text())
    result["step_results"].append(
        {
            "step_name": "report",
            "agent_result": None,
            "agent_execution": None,
            "agent_skipped": True,
            "exception_info": None,
            "verifier": {"started_at": "2026-11-09T21:00:00Z", "finished_at": "2026-11-09T21:00:30Z"},
            "verifier_result": {"rewards": {"reward": 0.5}},
        }
    )
    (trial / "result.json").write_text(json.dumps(result))
    (trial / "steps" / "report" / "agent").mkdir(parents=True)

    found = ra_metrics.execution(tmp_path / "out", entry)

    assert found["trace_status"] == "available"
    assert found["metrics"]["tool_calls"]["eligible"] == 8
    usage = ra_metrics.extract(result, None)["metrics"]["input_tokens"]
    agent_time = found["metrics"]["agent_execution_seconds"]
    assert (usage["covered"], usage["eligible"]) == (8, 8)
    assert (agent_time["covered"], agent_time["eligible"]) == (8, 8)
    assert found["metrics"]["verifier_seconds"]["eligible"] == 9
    report = found["steps"][-1]
    assert (report["step_name"], report["rewards"], report["turns"]) == ("report", {"reward": 0.5}, None)
