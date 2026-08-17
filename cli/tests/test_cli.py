"""Tests for the CLI surface and the harbor-output plumbing."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from ng_cli import _harbor
from ng_cli.main import app

runner = CliRunner()


@pytest.mark.parametrize(
    "argv",
    [
        ["--help"],
        ["task", "--help"],
        ["task", "init", "--help"],
        ["task", "validate", "--help"],
        ["run", "--help"],
        ["grade", "--help"],
        ["criteria", "--help"],
        ["criteria", "list", "--help"],
        ["doctor", "--help"],
    ],
    ids=lambda a: " ".join(a),
)
def test_help_works_for_every_command(argv):
    result = runner.invoke(app, argv)
    assert result.exit_code == 0, result.output
    assert "Usage:" in result.output


def test_bare_invocation_shows_help_rather_than_erroring():
    result = runner.invoke(app, [])
    assert "Usage:" in result.output


def test_task_init_without_org_refuses_rather_than_prompting():
    """`harbor task init` prompts for org; a prompt breaks scripted use."""
    result = runner.invoke(app, ["task", "init", "demo"])
    assert result.exit_code == 2
    assert "--org" in result.output


def test_validate_rejects_a_non_directory(tmp_path):
    result = runner.invoke(app, ["task", "validate", str(tmp_path / "nope")])
    assert result.exit_code == 2


def test_grade_rejects_a_non_directory(tmp_path):
    result = runner.invoke(app, ["grade", str(tmp_path / "nope")])
    assert result.exit_code == 2


# --- reward plumbing ---------------------------------------------------------


def test_read_reward_finds_a_nested_reward_json(tmp_path: Path):
    """Harbor nests trials, and the depth has changed between versions."""
    nested = tmp_path / "2026-01-01__00-00-00" / "task__abc" / "verifier"
    nested.mkdir(parents=True)
    (nested / "reward.json").write_text(json.dumps({"reward": 0.75}))
    assert _harbor.read_reward(tmp_path) == {"reward": 0.75}


def test_read_reward_prefers_the_most_recent(tmp_path: Path):
    import os
    import time

    for name, score, age in (("old", 0.1, 100), ("new", 0.9, 0)):
        d = tmp_path / name
        d.mkdir()
        path = d / "reward.json"
        path.write_text(json.dumps({"reward": score}))
        stamp = time.time() - age
        os.utime(path, (stamp, stamp))

    assert _harbor.read_reward(tmp_path) == {"reward": 0.9}


def test_read_reward_raises_when_absent(tmp_path: Path):
    with pytest.raises(FileNotFoundError):
        _harbor.read_reward(tmp_path)


def test_read_reward_skips_non_numeric_values(tmp_path: Path):
    (tmp_path / "reward.json").write_text(
        json.dumps({"reward": 1.0, "note": "not a score"})
    )
    assert _harbor.read_reward(tmp_path) == {"reward": 1.0}


@pytest.mark.parametrize(
    "rewards,expected",
    [
        ({"reward": 0.5, "correctness": 1.0}, 0.5),  # explicit aggregate wins
        ({"correctness": 0.25}, 0.25),  # single dimension is unambiguous
    ],
)
def test_main_score(rewards, expected):
    assert _harbor.main_score(rewards) == expected


def test_main_score_refuses_to_guess():
    """Several dimensions and no aggregate is an authoring gap, not a coin flip."""
    with pytest.raises(ValueError, match="cannot pick a main score"):
        _harbor.main_score({"correctness": 1.0, "quality": 0.0})


def test_criteria_list_reports_both_sets():
    result = runner.invoke(app, ["criteria", "list"])
    assert result.exit_code == 0, result.output
    assert "rewardkit (built-in)" in result.output
    assert "rk.file_exists" in result.output
    assert "rk.sheet_cell_matches" in result.output


def test_criteria_list_json_is_parseable():
    result = runner.invoke(app, ["criteria", "list", "--json"])
    assert result.exit_code == 0
    groups = json.loads(result.output)
    assert len(groups["rewardkit (built-in)"]) == 23
