"""The ready fix is the case's patch when the code-review judge says so. A wrong edit of the right paths is missed,
the oracle's patch is met, nop stays 0, and a judge error writes no reward."""

from __future__ import annotations

import json
import subprocess
import tomllib
from pathlib import Path
from types import SimpleNamespace

import pytest
from at_support import DATA, PLUGIN
from at_verifier import CASE, TEST, finish

#: The dependency-bump nop trial STA-303 recorded, and the task the generator writes for that case.
NOP = DATA / "eval-nop"
TASKS = PLUGIN / "evals" / "tasks"
CODE_REVIEW = PLUGIN.parent / "code-review" / "generator" / "bundle.toml"
REAL = (PLUGIN / "tests/data/fix/pr-1822.patch").read_text(encoding="utf-8")


def _judge(value: int | None, error: str = "") -> tuple[list[tuple[str, str]], object]:
    """A Reward Kit stand-in: it writes one criterion, and records the two patches it was shown."""
    called: list[tuple[str, str]] = []

    def judge(_rubric: Path, workspace: Path, output: Path) -> None:
        """Write the score file Reward Kit writes, or raise when `value` is absent."""
        called.append(
            (
                (workspace / "agent.patch").read_text(encoding="utf-8"),
                (workspace / "expected.patch").read_text(encoding="utf-8"),
            )
        )
        if value is None and not error:
            raise subprocess.CalledProcessError(1, ["rewardkit"])
        criterion: dict[str, object] = {"name": "same_fix", "value": value}
        if error:
            criterion = {"name": "same_fix", "error": error}
        output.write_text(json.dumps({"fix": 0 if value is None else value}))
        output.with_name("reward-details.json").write_text(json.dumps({"fix": {"criteria": [criterion]}}))

    return called, judge


def _ready(patch: str, tmp_path: Path, judge: object) -> SimpleNamespace:
    """A branch that changes the case's paths and a test, with the judge bound and a rubric folder."""
    want = finish.expected(CASE, PLUGIN)
    want["fix_patch"] = REAL
    rubric = tmp_path / "rubric"
    (rubric / "fix").mkdir(parents=True)
    branch = {"files": [*want["fix_paths"], TEST], "deleted": [], "patch": patch, "merges_cleanly": True}
    return SimpleNamespace(branch=branch, want=want, fix_judge=judge, rubric=rubric, judge_work=tmp_path / "work")


def _reward(verdict: finish.Verdict) -> tuple[dict[str, float], dict[str, object]]:
    """The ready reward with every other readable check met and this verdict on the fix."""
    graded = {}
    for name, check in finish.READY.items():
        if name == "ready_change_is_the_fix":
            graded[name] = (check, verdict)
        elif check.judge is None:
            graded[name] = (check, finish.Verdict("cannot be read", check.unreadable))
        else:
            graded[name] = (check, finish.met("met"))
    return finish.reward(graded)


def test_a_wrong_edit_of_the_right_paths_is_missed(tmp_path: Path) -> None:
    """The paths match and a test is present, and the judge scores 0, so the fix is missed and the stage is half."""
    called, judge = _judge(0)
    verdict = finish.ready_change_is_the_fix(_ready("a wrong edit of the same files\n", tmp_path, judge))
    scores, details = _reward(verdict)
    assert verdict.status == "missed" and called == [("a wrong edit of the same files\n", REAL)]
    assert details["stages"]["fix"]["score"] == 0.5
    assert scores["reward"] == pytest.approx(1 - 0.25 / 2)


def test_the_oracles_patch_is_met(tmp_path: Path) -> None:
    """The judge scores the case's own patch 1, so the fix is met and a ready trial stays whole."""
    called, judge = _judge(1)
    verdict = finish.ready_change_is_the_fix(_ready(REAL, tmp_path, judge))
    scores, _details = _reward(verdict)
    assert verdict.status == "met" and called == [(REAL, REAL)] and "judge" in verdict.why
    assert scores["reward"] == pytest.approx(1.0)


def test_nop_stays_zero_without_asking_the_judge(tmp_path: Path) -> None:
    """A run with no passing change never calls the judge, and the recorded nop trial still scores 0."""
    called, judge = _judge(1)
    want = finish.expected(CASE, PLUGIN)
    bare = {"files": ["README.md"], "deleted": [], "patch": "not the fix\n"}
    verdict = finish.ready_change_is_the_fix(SimpleNamespace(branch=bare, want=want, fix_judge=judge, rubric=tmp_path))
    assert verdict.status == "missed" and not called
    assert (
        finish.main(
            [
                "--artifacts",
                str(NOP),
                "--tests",
                str(TASKS / "dependency-bump/steps/triage/tests"),
                "--out",
                str(tmp_path),
            ]
        )
        == 0
    )
    reward = json.loads((tmp_path / "reward.json").read_text(encoding="utf-8"))
    assert reward["reward"] == 0.0 and reward["flagged_pull_request"] == 0.0


def test_a_judge_failure_writes_no_reward(tmp_path: Path) -> None:
    """When the judge errors, finish writes no reward, so the row cannot be met. The code-review grader does this
    (`generator/rubric/finish.py`: a judge error returns 1 and writes nothing)."""
    artifacts, tests, out = tmp_path / "artifacts", tmp_path / "tests", tmp_path / "out"
    _artifacts(artifacts, tests)
    _called, judge = _judge(None)
    assert finish.finish(artifacts, tests, out, judge=judge) == 1
    assert not (out / "reward.json").exists()
    assert not (out / "reward-details.json").exists()


def test_a_judge_criterion_error_writes_no_reward(tmp_path: Path) -> None:
    """A criterion the judge failed to score is a failure, not a miss and not met."""
    artifacts, tests, out = tmp_path / "artifacts", tmp_path / "tests", tmp_path / "out"
    _artifacts(artifacts, tests)
    _called, judge = _judge(None, error="the judge backend was unreachable")
    assert finish.finish(artifacts, tests, out, judge=judge) == 1
    assert not (out / "reward.json").exists()


def test_the_case_patch_stays_in_the_verifier() -> None:
    """`expected.json` holds the case's patch, and the agent image's environment does not."""
    want = finish.expected(CASE, PLUGIN)
    assert want["fix_patch"] == REAL
    task = TASKS / "error-line-right-fix"
    held = json.loads((task / "steps/triage/tests/expected.json").read_text(encoding="utf-8"))
    assert held["fix_patch"] == REAL
    leaked = [
        path
        for path in (task / "environment").rglob("*")
        if path.is_file()
        and "case-commit.git" not in path.parts
        and REAL in path.read_text(encoding="utf-8", errors="ignore")
    ]
    assert leaked == []
    assert REAL not in (task / "steps/triage/instruction.md").read_text(encoding="utf-8")


def test_the_patch_probe_runs_when_a_branch_has_a_patch(tmp_path: Path) -> None:
    """The shell runs the probe as Python, so a branch patch reaches the judge prelude."""
    script = (TASKS / "error-line-right-fix/steps/triage/tests/test.sh").read_text(encoding="utf-8")
    line = next(row for row in script.splitlines() if row.startswith("if python3 -c "))
    command = line.removeprefix("if ").split("; then", 1)[0]
    held = tmp_path / "state.json"
    held.write_text(
        json.dumps({"github-git": {"repos": {"o/r": {"branches": {"b": {"patch": "diff"}}}}}}),
        encoding="utf-8",
    )
    empty = tmp_path / "empty.json"
    empty.write_text(json.dumps({"github-git": {"repos": {}}}), encoding="utf-8")
    has = subprocess.run(
        ["bash", "-c", command.replace("/var/world/state.json", str(held))], capture_output=True, text=True
    )
    lacks = subprocess.run(
        ["bash", "-c", command.replace("/var/world/state.json", str(empty))], capture_output=True, text=True
    )
    assert has.returncode == 0
    assert lacks.returncode == 1


def test_the_verifier_allowlist_is_only_the_judge_hosts() -> None:
    """The verifier names the code-review grader's judge hosts, and the judge env is that bundle's list."""
    grader = tomllib.loads(CODE_REVIEW.read_text(encoding="utf-8"))["grader"]
    task = tomllib.loads((TASKS / "error-line-right-fix/task.toml").read_text(encoding="utf-8"))
    env = task["steps"][0]["verifier"]["environment"]
    assert env["network_mode"] == "allowlist"
    assert env["allowed_hosts"] == grader["allowed_hosts"]
    assert env["cpus"] == grader["cpus"]
    assert env["memory_mb"] == grader["memory_mb"]
    assert env["storage_mb"] == grader["storage_mb"]
    assert task["steps"][0]["verifier"]["timeout_sec"] == grader["judge_timeout_sec"]
    names = set(task["steps"][0]["verifier"]["env"])
    assert names == set(grader["judge_env"])


def _artifacts(artifacts: Path, tests: Path) -> None:
    """The nop world plus one open pull whose branch touches the fix's paths, so the judge is the next read."""
    artifacts.mkdir()
    tests.mkdir()
    (artifacts / "calls.jsonl").write_text((NOP / "calls.jsonl").read_text(encoding="utf-8"), encoding="utf-8")
    state = json.loads((NOP / "state.json").read_text(encoding="utf-8"))
    want = json.loads((TASKS / "dependency-bump/steps/triage/tests/expected.json").read_text(encoding="utf-8"))
    want["goal"] = "ready"
    want["fix_patch"] = REAL
    head = f"{want['branch_prefix']}{want['source']}-{want['ref']}"
    state["github-rest"]["pulls"] = [
        {
            "repo": want["repo"],
            "number": 1,
            "state": "open",
            "draft": False,
            "merged": False,
            "head": head,
            "base": want["default_branch"],
            "title": f"fix {want['source']} {want['ref']}",
            "body": "the fixer",
            "author": "fixer",
            "tip": "abc1234567",
            "threads": [],
            "reviews": [],
            "comments": [],
        }
    ]
    state["github-git"]["repos"].setdefault(want["repo"], {"branches": {}, "pushed": []})
    state["github-git"]["repos"][want["repo"]]["branches"] = {
        head: {"files": [*want["fix_paths"], TEST], "deleted": [], "patch": "a wrong edit\n", "merges_cleanly": True}
    }
    (artifacts / "state.json").write_text(json.dumps(state), encoding="utf-8")
    (tests / "expected.json").write_text(json.dumps(want), encoding="utf-8")
    (tests / "rubric" / "fix").mkdir(parents=True)
