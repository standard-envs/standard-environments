"""Report checks preserve insufficient-evidence explanations and reject bad proposals."""

import runpy
import sys
from pathlib import Path

import pytest

CHECK = Path(__file__).parents[1] / "src/scripts/check.py"


def test_summary_only_is_valid(tmp_path, monkeypatch):
    """An agent may decline to propose changes without losing its explanation."""
    (tmp_path / "SUMMARY.md").write_text("No reusable finding is supported.")
    monkeypatch.setattr(sys, "argv", [str(CHECK), "--out", str(tmp_path)])
    runpy.run_path(str(CHECK), run_name="__main__")


def test_malformed_candidate_is_not_a_no_candidate_result(tmp_path, monkeypatch):
    """Present but malformed output must still fail validation."""
    (tmp_path / "SUMMARY.md").write_text("Change proposed.")
    (tmp_path / "candidate.json").write_text("{}")
    monkeypatch.setattr(sys, "argv", [str(CHECK), "--out", str(tmp_path)])
    with pytest.raises(ValueError):
        runpy.run_path(str(CHECK), run_name="__main__")


def test_report_retains_both_optional_candidate_and_summary():
    """The allowlist retains a candidate when present without requiring one."""
    from ge_core.run_plugins import plugin

    found = plugin("skill-refinement", Path(__file__).parents[2])
    assert found.records("candidate.json")
    assert found.records("SUMMARY.md")


def test_valid_candidate_and_summary_pass_cli(tmp_path):
    """The checker accepts an actual proposal through its command-line entry point."""
    import json
    import subprocess

    candidate = {
        "schema_version": 1,
        "refinement_id": "fixture",
        "rationale": "Check inspected evidence before naming a cause",
        "changes": [
            {
                "path": "analysis/SKILL.md",
                "base_digest": "sha256:" + "a" * 64,
                "content": "Inspect the trace before asserting a cause.\n",
                "claims": [
                    {
                        "rationale": "The analyst skipped verification",
                        "basis": "observed",
                        "source_ids": ["trace-step-3"],
                        "expected_effect": "Cite inspected evidence",
                        "limitations": ["The trace must be available"],
                    }
                ],
            }
        ],
        "counterexamples": ["Missing traces require an explicit limitation"],
        "evaluation_notes": "Compare on independent cases",
    }
    (tmp_path / "candidate.json").write_text(json.dumps(candidate))
    (tmp_path / "SUMMARY.md").write_text("Require inspected evidence for causal claims.")
    result = subprocess.run(
        [sys.executable, str(CHECK), "--out", str(tmp_path)],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
