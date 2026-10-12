"""Observability honors ATIF optional fields and retained primary artifact boundaries."""

import json

import ra_metrics
import ra_report
from conftest import EARLY, fetch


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
    assert all(len(e["sources"]) == 2 for e in report["executions"])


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
