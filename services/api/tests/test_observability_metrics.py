"""Metric projections preserve chart semantics without transferring messages."""

import json
from pathlib import Path
from uuid import uuid4

import pytest

from ge_api.services.trace_metrics import compact_trajectory, extract_metrics
from ge_api.services.trace_tool_metrics import tool_usage
from ge_api.services.trial_artifacts import ResolvedTrialArtifacts
from ge_core.harbor.trajectory_metrics import combine_trajectories

FIXTURES = (
    Path(__file__).resolve().parents[3] / "packages/plugins/run-analysis/tests/fixtures"
)


@pytest.mark.parametrize(
    "case",
    json.loads((FIXTURES / "tool_usage.json").read_text()),
    ids=lambda c: c["name"],
)
def test_shared_tool_usage_contract(case):
    """The server, plugin and web chart retain the same code-mode and shell counts."""
    tools, commands = tool_usage(case["calls"])
    assert {"tools": tools, "commands": commands} == case["expected"]


def document(steps):
    """A recorded ATIF document with deliberately private message content."""
    return {
        "schema_version": "ATIF-v1.7",
        "agent": {"name": "codex", "version": "0.162.1"},
        "steps": steps,
        "final_metrics": {"total_cost_usd": 0.4},
    }


def test_turns_zero_missing_copied_context_and_no_message_bodies():
    """Missing values and copied context do not inflate costs or turn counts."""
    result = compact_trajectory(
        document(
            [
                {
                    "source": "agent",
                    "is_copied_context": True,
                    "metrics": {"prompt_tokens": 999},
                },
                {
                    "source": "agent",
                    "message": "SECRET",
                    "metrics": {"prompt_tokens": 100, "completion_tokens": 0},
                },
                {"source": "agent", "observation": "SECRET", "metrics": {}},
            ]
        )
    )
    assert result["trace_steps"] == [
        {
            "turn": 1,
            "input_tokens": 100,
            "output_tokens": 0,
            "cached_tokens": None,
            "cost_usd": None,
        },
        {
            "turn": 2,
            "input_tokens": None,
            "output_tokens": None,
            "cached_tokens": None,
            "cost_usd": None,
        },
    ]
    assert result["metrics"]["trace_cost_usd"]["value"] == 0.4
    assert "cost_usd" not in result["metrics"]
    assert "SECRET" not in json.dumps(result)


@pytest.mark.parametrize("missing", [False, True])
def test_multistep_counts_and_partial_coverage(missing):
    """Readable steps retain counts; incomplete trials have no aggregate trace."""
    step = {
        "source": "agent",
        "tool_calls": [{"function_name": "__proto__"}, {"function_name": "toString"}],
    }
    merged = combine_trajectories(
        [
            ("steps/security", document([step])),
            ("steps/tests", None if missing else document([step, step])),
        ]
    )
    result = compact_trajectory(merged)
    assert result["step_metrics"]["security"] == {"turns": 1, "tool_calls": 2}
    if missing:
        assert result["trace_status"] == "unavailable"
        assert "trace_steps" not in result
        assert result["tools"] == {}
        assert result["metrics"]["steps"] == {
            "value": None,
            "source": "primary ATIF trace",
            "covered": 1,
            "eligible": 2,
        }
        assert "llm_calls" not in result["metrics"]
    else:
        assert result["step_metrics"]["tests"] == {"turns": 2, "tool_calls": 4}
        assert len(result["trace_steps"]) == 3
        assert result["tools"] == {"__proto__": 3, "toString": 3}


def test_retained_step_paths_without_root_trajectory(tmp_path):
    """The retained reader uses step artifacts when no root trajectory exists."""
    for name, tokens in [("security", 10), ("review", 20)]:
        agent = tmp_path / "trial" / "steps" / name / "agent"
        agent.mkdir(parents=True)
        (agent / "trajectory.json").write_text(
            json.dumps(
                document(
                    [
                        {
                            "source": "agent",
                            "step_id": 1,
                            "metrics": {"prompt_tokens": tokens},
                        }
                    ]
                )
            )
        )
    result = extract_metrics(
        ResolvedTrialArtifacts(uuid4(), tmp_path / "trial", tmp_path, "codex"),
        step_names=["security", "review"],
    )
    assert len(result["trace_steps"]) == 2
    assert set(result["step_metrics"]) == {"security", "review"}

    assert [step["input_tokens"] for step in result["trace_steps"]] == [10, 20]
    partial = extract_metrics(
        ResolvedTrialArtifacts(uuid4(), tmp_path / "trial", tmp_path, "codex"),
        step_names=["security", "missing"],
    )
    assert partial["trace_status"] == "unavailable"
    assert partial["metrics"]["steps"]["eligible"] == 2
    assert partial["metrics"]["steps"]["covered"] == 1
