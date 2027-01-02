"""Tests for the CLI surface and the harbor-output plumbing."""

from __future__ import annotations

import json
import math
import os
import re
import subprocess
import sys
import tomllib
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import typer
from typer.testing import CliRunner

from ge_cli import COMMAND, COMMAND_NAMES, _harbor
from ge_cli.main import app

runner = CliRunner()


def test_every_command_name_runs_the_same_cli():
    """`cli/pyproject.toml` installs `se` and the older `ge`, both running this app."""
    pyproject = Path(__file__).parents[1] / "pyproject.toml"
    scripts = tomllib.loads(pyproject.read_text())["project"]["scripts"]
    assert scripts == {name: "ge_cli._entry:main" for name in COMMAND_NAMES}
    assert COMMAND == COMMAND_NAMES[0] == "se"
    assert app.info.name == COMMAND


@pytest.mark.parametrize(
    "argv",
    [
        ["--help"],
        ["task", "--help"],
        ["task", "init", "--help"],
        ["task", "validate", "--help"],
        ["registry", "--help"],
        ["registry", "refresh-harnesses", "--help"],
        ["run", "--help"],
        ["grade", "--help"],
        ["criteria", "--help"],
        ["criteria", "list", "--help"],
        ["doctor", "--help"],
        ["auth", "--help"],
        ["push", "--help"],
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


def test_help_names_when_a_task_needs_more_than_stock_harbor():
    """`se --help` names when a task needs more than stock `harbor run`."""
    assert "unless it relies on a change the platform has made to Harbor." in (
        app.info.help or ""
    )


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


def test_run_rejects_yes_with_actionable_message_not_traceback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def should_not_launch(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("Harbor must not launch through the generic --yes path")

    monkeypatch.setattr(_harbor, "harbor", should_not_launch)

    result = runner.invoke(app, ["run", "--task", str(tmp_path), "--yes"])

    assert result.exit_code == 2
    assert "sanitized validity-gate launcher" in result.output
    assert "Traceback" not in result.output


def test_grade_uses_resilient_runner_and_preserves_judge_error_sidecar(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """A terminal judge error may coexist with a successful numeric dimension."""
    scripts = tmp_path / "bin"
    scripts.mkdir()
    resilient = scripts / "ge-rewardkit"
    resilient.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        "from pathlib import Path\n"
        "args = sys.argv[1:]\n"
        "output = Path(args[args.index('--output') + 1])\n"
        "output.write_text(json.dumps({'programmatic': 1.0}))\n"
        "output.with_name('reward-errors.json').write_text(json.dumps({\n"
        "    'judged': {\n"
        "        'status': 'errored',\n"
        "        'kind': 'llm',\n"
        "        'error': 'judge unavailable',\n"
        "        'attempts': 3,\n"
        "    }\n"
        "}))\n"
    )
    resilient.chmod(0o755)
    # If the CLI regresses to plain rewardkit, this decoy makes the test fail
    # rather than accidentally resolving a globally installed binary.
    plain = scripts / "rewardkit"
    plain.write_text("#!/bin/sh\nexit 99\n")
    plain.chmod(0o755)
    monkeypatch.setenv("PATH", f"{scripts}{os.pathsep}{os.environ.get('PATH', '')}")

    tests = tmp_path / "tests"
    workspace = tmp_path / "workspace"
    tests.mkdir()
    workspace.mkdir()
    output = tmp_path / "reward.json"
    result = runner.invoke(
        app,
        [
            "grade",
            str(tests),
            "--workspace",
            str(workspace),
            "--output",
            str(output),
        ],
    )

    assert result.exit_code == 0, result.output
    assert json.loads(output.read_text()) == {"programmatic": 1.0}
    errors = json.loads((tmp_path / "reward-errors.json").read_text())
    assert errors["judged"]["status"] == "errored"
    assert errors["judged"]["attempts"] == 3


def _fake_run_artifacts(
    monkeypatch: pytest.MonkeyPatch,
    *,
    reward_text: str | None,
    reward_errors_text: str | None = None,
) -> None:
    def fake(*args: str, **_kwargs):
        jobs_dir = Path(args[args.index("--jobs-dir") + 1])
        trial = jobs_dir / "job" / "demo__trial"
        verifier = trial / "verifier"
        verifier.mkdir(parents=True)
        if reward_text is not None:
            (verifier / "reward.json").write_text(reward_text)
        if reward_errors_text is not None:
            (verifier / "reward-errors.json").write_text(reward_errors_text)
        (trial / "result.json").write_text(json.dumps({"exception_info": None}))
        # Real Harbor writes this job-level document after the trial. It must
        # not become the sidecar collector's trial directory.
        (trial.parent / "result.json").write_text(json.dumps({"stats": {}}))
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(_harbor, "harbor", fake)


def test_run_records_terminal_dimensions_and_exits_nonzero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    _fake_run_artifacts(
        monkeypatch,
        reward_text=json.dumps({"programmatic": 1.0}),
        reward_errors_text=json.dumps(
            {
                "judged": {
                    "status": "errored",
                    "kind": "llm",
                    "error": "judge unavailable",
                    "attempts": 3,
                }
            }
        ),
    )
    jobs = tmp_path / "runs"

    result = runner.invoke(
        app, ["run", "--task", str(tmp_path), "--jobs-dir", str(jobs)]
    )

    assert result.exit_code == 1
    assert "no trustworthy complete reward" in result.output
    summary = json.loads((jobs / "ge-summary.json").read_text())
    assert summary["rewards"] == {"programmatic": 1.0}
    assert summary["reward_errors"]["judged"]["attempts"] == 3


@pytest.mark.parametrize("reward_text", ["{}", None], ids=["empty", "missing"])
def test_run_all_errored_grade_writes_structured_summary_before_exiting(
    reward_text: str | None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    _fake_run_artifacts(
        monkeypatch,
        reward_text=reward_text,
        reward_errors_text=json.dumps(
            {
                "programmatic": {
                    "status": "errored",
                    "kind": "programmatic",
                    "error": "criterion dependency unavailable",
                    "attempts": 1,
                }
            }
        ),
    )
    jobs = tmp_path / "runs"

    result = runner.invoke(
        app, ["run", "--task", str(tmp_path), "--jobs-dir", str(jobs)]
    )

    assert result.exit_code == 1
    assert "see reward_errors in the summary" in result.output
    assert "reward file is untrustworthy" not in result.output
    summary = json.loads((jobs / "ge-summary.json").read_text())
    assert summary["rewards"] == {}
    assert summary["reward_errors"]["programmatic"]["kind"] == "programmatic"


@pytest.mark.parametrize("reward_text", ["{not-json", '{"reward": "bad"}'])
def test_run_does_not_tolerate_malformed_reward_because_a_sidecar_exists(
    reward_text: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    _fake_run_artifacts(
        monkeypatch,
        reward_text=reward_text,
        reward_errors_text=json.dumps(
            {
                "judged": {
                    "status": "errored",
                    "kind": "llm",
                    "error": "judge unavailable",
                    "attempts": 3,
                }
            }
        ),
    )
    jobs = tmp_path / "runs"

    result = runner.invoke(
        app, ["run", "--task", str(tmp_path), "--jobs-dir", str(jobs)]
    )

    assert result.exit_code == 1
    assert "reward file is untrustworthy" in result.output
    assert not (jobs / "ge-summary.json").exists()


def test_run_malformed_sidecar_is_a_verifier_error_and_exits_nonzero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    _fake_run_artifacts(
        monkeypatch,
        reward_text=json.dumps({"programmatic": 1.0}),
        reward_errors_text="{not-json",
    )
    jobs = tmp_path / "runs"

    result = runner.invoke(
        app, ["run", "--task", str(tmp_path), "--jobs-dir", str(jobs)]
    )

    assert result.exit_code == 1
    summary = json.loads((jobs / "ge-summary.json").read_text())
    verifier = summary["reward_errors"]["__verifier__"]
    assert verifier["kind"] == "verifier"
    assert "malformed" in verifier["error"]


@pytest.mark.parametrize(
    "reward",
    [
        {"reward": 1.0, "note": "invalid"},
        {},
    ],
    ids=["mixed-invalid-value", "empty-object"],
)
def test_run_invalid_reward_has_diagnostic_not_traceback(
    reward: object, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    _fake_run_artifacts(
        monkeypatch,
        reward_text=json.dumps(reward),
    )

    result = runner.invoke(
        app,
        ["run", "--task", str(tmp_path), "--jobs-dir", str(tmp_path / "runs")],
    )

    assert result.exit_code == 1
    assert "reward file is untrustworthy" in result.output
    assert "Traceback" not in result.output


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


def test_run_does_not_mix_older_reward_with_newer_error_only_trial(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    def fake(*args: str, **_kwargs):
        jobs = Path(args[args.index("--jobs-dir") + 1])
        old = jobs / "job" / "old__trial"
        old_verifier = old / "verifier"
        old_verifier.mkdir(parents=True)
        (old_verifier / "reward.json").write_text(json.dumps({"reward": 1.0}))
        old_result = old / "result.json"
        old_result.write_text(json.dumps({"exception_info": None}))
        os.utime(old_result, (1, 1))

        new = jobs / "job" / "new__trial"
        new_verifier = new / "verifier"
        new_verifier.mkdir(parents=True)
        (new_verifier / "reward-errors.json").write_text(
            json.dumps(
                {
                    "judged": {
                        "status": "errored",
                        "kind": "llm",
                        "error": "new trial judge unavailable",
                        "attempts": 3,
                    }
                }
            )
        )
        new_result = new / "result.json"
        new_result.write_text(json.dumps({"exception_info": None}))
        os.utime(new_result, (2, 2))
        # A job-level result is newest overall but is not itself a trial.
        job_result = new.parent / "result.json"
        job_result.write_text(json.dumps({"stats": {}}))
        os.utime(job_result, (3, 3))
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(_harbor, "harbor", fake)
    jobs = tmp_path / "runs"

    result = runner.invoke(
        app, ["run", "--task", str(tmp_path), "--jobs-dir", str(jobs)]
    )

    assert result.exit_code == 1
    summary = json.loads((jobs / "ge-summary.json").read_text())
    assert summary["rewards"] == {}
    assert summary["reward_errors"]["judged"]["error"].startswith("new trial")


def test_read_reward_raises_when_absent(tmp_path: Path):
    with pytest.raises(FileNotFoundError):
        _harbor.read_reward(tmp_path)


def _write_trial(root: Path, **verifier_files: str) -> None:
    """Write one Harbor trial under *root* with the given verifier files."""
    verifier = root / "trial" / "verifier"
    verifier.mkdir(parents=True)
    (root / "trial" / "result.json").write_text(json.dumps({"trial_name": "t"}))
    for name, text in verifier_files.items():
        (verifier / name.replace("_", ".")).write_text(text)


def test_read_reward_reads_harbors_reward_txt(tmp_path: Path):
    """A stock Harbor verifier writes one number to reward.txt, scored as `reward`."""
    _write_trial(tmp_path, reward_txt="1\n")
    assert _harbor.read_reward(tmp_path) == {"reward": 1.0}


def test_read_reward_prefers_reward_json_over_reward_txt(tmp_path: Path):
    """Harbor reads reward.json first, so a stray reward.txt never overrides it."""
    _write_trial(tmp_path, reward_json=json.dumps({"reward": 0.25}), reward_txt="1")
    assert _harbor.read_reward(tmp_path) == {"reward": 0.25}


def _write_step_rewards(trial: Path, *steps: tuple[str, str, str, int]) -> None:
    """Write `(step, file name, text, mtime)` reward files under a multi-step trial."""
    trial.mkdir(parents=True, exist_ok=True)
    (trial / "result.json").write_text(json.dumps({"trial_name": "t"}))
    for step, name, text, stamp in steps:
        verifier = trial / "steps" / step / "verifier"
        verifier.mkdir(parents=True, exist_ok=True)
        (verifier / name).write_text(text)
        os.utime(verifier / name, (stamp, stamp))


def test_read_reward_takes_the_newest_reward_file_of_either_kind(tmp_path: Path):
    """A later step's reward.txt beats an earlier step's reward.json."""
    _write_step_rewards(
        tmp_path / "trial",
        ("1", "reward.json", json.dumps({"reward": 0.25}), 100),
        ("2", "reward.txt", "1\n", 200),
    )
    assert _harbor.read_reward(tmp_path) == {"reward": 1.0}


def test_read_reward_prefers_reward_json_beside_a_newer_reward_txt(tmp_path: Path):
    """Inside one step folder reward.json still wins, as it does for Harbor."""
    _write_step_rewards(
        tmp_path / "trial",
        ("1", "reward.json", json.dumps({"reward": 0.25}), 100),
        ("1", "reward.txt", "1\n", 200),
    )
    assert _harbor.read_reward(tmp_path) == {"reward": 0.25}


@pytest.mark.parametrize("text", ["", "pass", "nan", "inf"])
def test_read_reward_rejects_an_unparseable_reward_txt(tmp_path: Path, text: str):
    """An empty, non-numeric or non-finite reward.txt is untrustworthy, not missing."""
    _write_trial(tmp_path, reward_txt=text)
    with pytest.raises(_harbor.InvalidRewardFile, match=r"reward\.txt"):
        _harbor.read_reward(tmp_path)


def test_read_reward_numeric_errors_name_their_file(tmp_path: Path):
    """Numeric InvalidRewardFile messages start with the offending file's name."""
    _write_trial(tmp_path, reward_json=json.dumps({"reward": "bad"}))
    with pytest.raises(_harbor.InvalidRewardFile, match=r"^reward\.json:"):
        _harbor.read_reward(tmp_path)

    nan_root = tmp_path / "nan"
    _write_trial(nan_root, reward_txt="nan\n")
    with pytest.raises(_harbor.InvalidRewardFile, match=r"^reward\.txt:"):
        _harbor.read_reward(nan_root)


def test_missing_reward_messages_derive_from_reward_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Missing-reward messages derive from REWARD_FILES via REWARD_FILES_TEXT."""

    def fake(*args: str, **_kwargs):
        """Run a trial that leaves no reward file behind."""
        trial = Path(args[args.index("--jobs-dir") + 1]) / "job" / "trial"
        (trial / "verifier").mkdir(parents=True)
        (trial / "result.json").write_text(json.dumps({"trial_name": "t"}))
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(_harbor, "harbor", fake)
    assert " or ".join(_harbor.REWARD_FILES) == _harbor.REWARD_FILES_TEXT

    with pytest.raises(FileNotFoundError) as exc_info:
        _harbor.read_reward(tmp_path)
    for name in _harbor.REWARD_FILES:
        assert name in str(exc_info.value)

    result = runner.invoke(
        app, ["run", "--task", str(tmp_path), "--jobs-dir", str(tmp_path / "runs")]
    )
    assert result.exit_code == 1
    for name in _harbor.REWARD_FILES:
        assert name in result.output

    custom_text = " or ".join((*_harbor.REWARD_FILES, "reward.custom"))
    monkeypatch.setattr(_harbor, "REWARD_FILES_TEXT", custom_text)
    with pytest.raises(FileNotFoundError, match=r"reward\.custom"):
        _harbor.read_reward(tmp_path)
    custom_result = runner.invoke(
        app,
        ["run", "--task", str(tmp_path), "--jobs-dir", str(tmp_path / "runs-custom")],
    )
    assert custom_result.exit_code == 1
    assert "reward.custom" in custom_result.output


@pytest.mark.parametrize("text", ["pass", "nan"])
def test_run_voids_a_bad_reward_txt_without_blaming_reward_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text: str
):
    """The void line names reward.txt, never reward.json, when reward.txt is bad."""

    def fake(*args: str, **_kwargs):
        """Write a trial whose verifier left only a bad reward.txt."""
        _write_trial(Path(args[args.index("--jobs-dir") + 1]) / "job", reward_txt=text)
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(_harbor, "harbor", fake)

    result = runner.invoke(
        app, ["run", "--task", str(tmp_path), "--jobs-dir", str(tmp_path / "runs")]
    )

    assert result.exit_code == 1
    assert "reward file is untrustworthy" in result.output
    assert "reward.txt" in result.output
    assert "reward.json" not in result.output


def test_run_reads_a_reward_txt_trial(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """`se run` scores a trial whose verifier wrote only reward.txt."""

    def fake(*args: str, **_kwargs):
        """Write the files Harbor leaves for a reward.txt verifier."""
        _write_trial(Path(args[args.index("--jobs-dir") + 1]) / "job", reward_txt="1\n")
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(_harbor, "harbor", fake)
    jobs = tmp_path / "runs"

    result = runner.invoke(
        app, ["run", "--task", str(tmp_path), "--jobs-dir", str(jobs)]
    )

    assert result.exit_code == 0
    assert json.loads((jobs / "ge-summary.json").read_text())["rewards"] == {
        "reward": 1.0
    }


_SEAT_KEYS = {"seat_scores/lead": 0.5, "seat_not_used/dev": 1.0}


@pytest.mark.parametrize(
    ("rewards", "kept"),
    [
        ({"reward": 0.75, "seat_scores_v1": 1, **_SEAT_KEYS}, {"reward": 0.75}),
        ({"reward": 0.75, **_SEAT_KEYS}, {"reward": 0.75, **_SEAT_KEYS}),
        (
            {"reward": 0.75, "seat_scores_v1": 1, "seat_not_used/lead": True},
            {"reward": 0.75},
        ),
        (
            {"reward": 0.75, "seat_scores_v1": True, "seat_scores/lead": 0.5},
            {"reward": 0.75},
        ),
    ],
    ids=["declared", "undeclared", "marker-true", "version-true"],
)
def test_run_reports_the_teams_rewards_without_declared_seat_scores(
    rewards: dict[str, float],
    kept: dict[str, float],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """The screen and the summary list the team's dimensions, as the server does."""
    _fake_run_artifacts(monkeypatch, reward_text=json.dumps(rewards))
    jobs = tmp_path / "runs"

    result = runner.invoke(
        app, ["run", "--task", str(tmp_path), "--jobs-dir", str(jobs)]
    )

    assert result.exit_code == 0
    assert json.loads((jobs / "ge-summary.json").read_text())["rewards"] == kept
    assert ("seat_" in result.output) is ("seat_scores/lead" in kept)


def test_run_is_void_when_a_grader_scores_only_seats(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Seat scores are no grade of the team, so none is reported."""
    _fake_run_artifacts(
        monkeypatch, reward_text=json.dumps({"seat_scores_v1": 1, **_SEAT_KEYS})
    )

    result = runner.invoke(
        app, ["run", "--task", str(tmp_path), "--jobs-dir", str(tmp_path / "runs")]
    )

    assert result.exit_code == 1
    assert "contains no rewards" in result.output


def test_read_reward_rejects_a_mixed_numeric_and_invalid_map(tmp_path: Path):
    (tmp_path / "reward.json").write_text(
        json.dumps({"reward": 1.0, "note": "not a score"})
    )
    with pytest.raises(_harbor.InvalidRewardFile, match="note"):
        _harbor.read_reward(tmp_path)


@pytest.mark.parametrize(
    ("rewards", "named"),
    [
        ({"reward": 0.75, "seat_scores_v1": 1, "seat_scores/lead": "n/a"}, "lead"),
        ({"reward": 0.75, "seat_scores_v1": 1, "seat_scores/lead": math.nan}, "lead"),
        ({"reward": True, "seat_scores_v1": 1, "seat_scores/lead": 0.5}, "'reward'"),
        ({"reward": True}, "'reward'"),
    ],
    ids=["seat-string", "seat-nan", "declared-reward-true", "reward-true"],
)
def test_read_reward_still_rejects_a_value_that_is_no_score(
    rewards: dict[str, object], named: str, tmp_path: Path
):
    """Harbor refuses the first two files too, and a team's own reward is never true."""
    (tmp_path / "reward.json").write_text(json.dumps(rewards))
    with pytest.raises(_harbor.InvalidRewardFile, match=named):
        _harbor.read_reward(tmp_path)


def test_read_reward_rejects_an_empty_object(tmp_path: Path):
    (tmp_path / "reward.json").write_text("{}")
    with pytest.raises(_harbor.InvalidRewardFile, match="contains no rewards"):
        _harbor.read_reward(tmp_path)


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


def test_doctor_reports_module_drift_even_when_the_binary_is_absent(monkeypatch):
    """An empty PATH must not swallow an already-detected module mismatch.

    The absent-binary early return used to discard the accumulated problems,
    so fixing PATH re-ran a doctor that had never reported the drift it saw.
    """
    from ge_cli import main as cli_main

    monkeypatch.setattr(cli_main, "installed_harbor_commit", lambda: "0" * 40)
    monkeypatch.setattr(cli_main.shutil, "which", lambda name: None)
    finding = cli_main._check_harbor_version()
    assert finding.ok is False
    assert "importable harbor module" in finding.detail
    assert "not on PATH" in finding.detail


_UNVERIFIED = (
    "ge-core is not installed, so the pinned Harbor fork's commit cannot be verified; "
    "se supports Harbor 0.32.0, and "
)
_FROM_CHECKOUT = ". Run se from a checkout, whose `uv sync` installs the pinned fork"


@pytest.mark.parametrize(
    ("importable", "reported", "found"),
    [
        (
            "0.32.0",
            "0.32.0",
            "se's Python environment and the binary at /bin/harbor report 0.32.0, "
            "as upstream Harbor does too",
        ),
        ("0.32.0", "0.27.0", "the binary at /bin/harbor reports 0.27.0"),
        (None, "0.32.0", "se's Python environment has no harbor"),
        ("0.27.0", "0.32.0", "se's Python environment has harbor 0.27.0"),
        (None, None, "se's Python environment has no harbor; no harbor is on PATH"),
    ],
)
def test_doctor_without_ge_core_never_passes_an_unverified_harbor(
    monkeypatch: pytest.MonkeyPatch,
    importable: str | None,
    reported: str | None,
    found: str,
) -> None:
    """Without `ge-core` no pin names the fork's commit, so doctor reports both installs
    and fails even when both print the supported release, as upstream Harbor does."""
    from importlib.metadata import PackageNotFoundError

    from ge_cli import main as cli_main
    from ge_cli_core.harbor import pin

    def absent(name: str) -> Any:
        """Report the distribution missing."""
        raise PackageNotFoundError(name)

    def installed(name: str) -> str:
        """Report Harbor at `importable`, and every other distribution missing."""
        if name == "harbor" and importable:
            return importable
        raise PackageNotFoundError(name)

    monkeypatch.setattr(pin, "requires", absent)
    monkeypatch.setattr(pin, "version", installed)
    monkeypatch.setattr(
        cli_main.shutil, "which", lambda _name: "/bin/harbor" if reported else None
    )
    monkeypatch.setattr(
        cli_main.subprocess,
        "run",
        lambda cmd, **_: subprocess.CompletedProcess(cmd, 0, f"{reported}\n", ""),
    )

    finding = cli_main._check_harbor_version()

    assert finding.ok is False
    assert finding.detail == _UNVERIFIED + found + _FROM_CHECKOUT


def test_task_init_without_harbor_says_what_to_install(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A missing Harbor names the release to install and writes no task."""
    from importlib.metadata import PackageNotFoundError

    from ge_cli_core.harbor import pin

    def absent(name: str) -> str:
        """Report Harbor missing."""
        raise PackageNotFoundError(name)

    monkeypatch.setattr(pin, "version", absent)

    result = runner.invoke(
        app, ["task", "init", "acme/demo", "--tasks-dir", str(tmp_path)]
    )

    assert result.exit_code == 2
    assert "install Harbor 0.32.0" in result.output
    assert "ge-core" not in result.output
    assert not (tmp_path / "demo").exists()


def test_root_help_still_names_the_profile_table() -> None:
    """Rich reads `[ge]` as markup unless it is escaped, and prints nothing for it."""
    result = runner.invoke(app, ["--help"])
    assert result.exit_code == 0
    assert "`[ge]`" in result.output


def _command_paths(command: Any, path: tuple[str, ...] = ()) -> Iterator[list[str]]:
    """Every command's argv under *command*, the root included."""
    yield list(path)
    for name, child in getattr(command, "commands", {}).items():
        yield from _command_paths(child, (*path, name))


def _help_text(argv: list[str]) -> str:
    """One command's help, with Rich's panel edges and line wrapping taken out."""
    result = runner.invoke(app, [*argv, "--help"])
    assert result.exit_code == 0, argv
    return re.sub(r"[│\s]+", " ", result.output)


def test_no_command_help_cites_an_internal_ticket_or_spec_section() -> None:
    """Help is read by people using `se`, to whom a ticket number means nothing."""
    for argv in _command_paths(typer.main.get_command(app)):
        assert not re.search(r"\bticket \d|\bSPEC\b", _help_text(argv)), argv


def test_auth_help_says_where_a_key_comes_from() -> None:
    """Contributors create their own keys in Settings; no admin issues them."""
    text = _help_text(["auth"])
    assert "Settings" in text and "admin" not in text
