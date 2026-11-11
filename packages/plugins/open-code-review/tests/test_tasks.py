"""The Open Code Review eval tasks: what regenerate.py committed still matches its inputs.

The generator lives in the fork, so these tests hold the committed tasks to the things they are
copied from here: the code-review team tasks (snapshot, grader, known issues) and source.toml.
"""

import filecmp
import json
import shutil
import subprocess
import tarfile
import tomllib
from pathlib import Path

import pytest

from ge_core.repo_manifest import parse_manifest

PACKAGE = Path(__file__).resolve().parents[1]
TASKS = PACKAGE / "evals" / "tasks"
TEAM = PACKAGE.parent / "code-review" / "evals" / "team-tasks"
CASES = [row["task"] for row in tomllib.loads((PACKAGE / "cases.toml").read_text())["cases"]]
TWINS = [f"{case}-llm-judge" for case in CASES if (TEAM / f"{case}-llm-judge").is_dir()]


def _differences(a: Path, b: Path) -> list[str]:
    """Every path that differs between two folders, by presence or by content."""
    found: list[str] = []

    def walk(cmp: filecmp.dircmp, prefix: str) -> None:
        found.extend(prefix + n for n in cmp.left_only + cmp.right_only + cmp.funny_files)
        _, mismatch, errors = filecmp.cmpfiles(cmp.left, cmp.right, cmp.common_files, shallow=False)
        found.extend(prefix + n for n in mismatch + errors)
        for name, sub in cmp.subdirs.items():
            walk(sub, f"{prefix}{name}/")

    walk(filecmp.dircmp(a, b), "")
    return sorted(found)


def _config(name: str) -> dict:
    """A committed task's task.toml."""
    return tomllib.loads((TASKS / name / "task.toml").read_text())


def test_every_case_has_its_tasks_and_no_other_task_is_committed() -> None:
    assert sorted(p.name for p in TASKS.iterdir() if p.is_dir()) == sorted(CASES + TWINS)
    assert TWINS, "no case has an LLM-judge twin, so half the set would be missing unnoticed"


def test_the_tasks_were_written_by_the_generator_commit_source_toml_names() -> None:
    pinned = tomllib.loads((PACKAGE / "source.toml").read_text())["commit"]
    written = tomllib.loads((PACKAGE / "evals" / "generated-from.toml").read_text())["commit"]
    assert written == pinned, "run packages/plugins/open-code-review/regenerate.py"


def test_the_manifest_points_the_app_at_the_generated_tasks() -> None:
    """The app imports one task per folder under `generate.output`, and runs neither command."""
    root = PACKAGE.parents[2]
    manifest = parse_manifest((root / "packages/plugins/open-code-review/se.toml").read_bytes())
    assert root / manifest.generate.output == TASKS
    for command in (manifest.generate.command, manifest.pipeline.digest_command):
        assert (root / command[1]).is_file(), f"{command[1]} is not in the repository"


@pytest.mark.parametrize("name", CASES + TWINS)
def test_the_snapshot_and_the_grader_are_the_team_tasks_own(name: str) -> None:
    team = TEAM / name
    validator = tomllib.loads((team / "task.toml").read_text())["steps"][-1]["name"]
    assert filecmp.cmp(
        team / "environment" / "repo.tar.gz", TASKS / name / "environment" / "repo.tar.gz", shallow=False
    )  # fmt: skip
    assert _differences(team / "steps" / validator / "tests", TASKS / name / "steps" / "report" / "tests") == []


@pytest.mark.parametrize("name", CASES + TWINS)
def test_the_oracle_states_every_known_issue_of_the_team_task(name: str) -> None:
    known = sorted(
        (finding["file"], finding.get("line_start"))
        for path in (TEAM / name / "steps").glob("*/solution/findings.*.json")
        for finding in json.loads(path.read_text())["findings"]
    )
    oracle = json.loads((TASKS / name / "steps" / "group-01" / "solution" / "oracle-comments.json").read_text())
    assert known, "the team task's oracle holds no finding"
    assert sorted((c["path"], c["start_line"]) for c in oracle) == known


@pytest.mark.parametrize("name", CASES + TWINS)
def test_only_the_last_step_is_graded_and_only_it_holds_the_answer_key(name: str) -> None:
    config, task = _config(name), TASKS / name
    steps = config["steps"]
    separate = [s["name"] for s in steps if s.get("verifier", {}).get("environment_mode") == "separate"]
    assert config["multi_step_reward_strategy"] == "final"
    assert separate == ["report"] == [steps[-1]["name"]]
    assert not (task / "tests").exists(), "a task-level tests/ folder is uploaded to the agent's container"
    outside = [p for p in task.rglob("*") if p.name in ("judge.toml", "known_issues.json") and "report" not in p.parts]
    assert outside == []


@pytest.mark.parametrize("name", CASES)
def test_a_task_declares_one_reviewer_step_for_each_changed_file(name: str, tmp_path: Path) -> None:
    """The grouping agent may give every file its own group, so no group can lack a step."""
    with tarfile.open(TASKS / name / "environment" / "repo.tar.gz") as tar:
        tar.extractall(tmp_path, filter="data")
    changed = subprocess.run(
        ["git", "-C", str(tmp_path / "repo"), "diff", "--name-only", "--diff-filter=d", "HEAD~1", "HEAD"],
        check=True, capture_output=True, text=True,
    ).stdout.split()  # fmt: skip
    for task in (name, f"{name}-llm-judge") if f"{name}-llm-judge" in TWINS else (name,):
        names = [s["name"] for s in _config(task)["steps"]]
        assert names == ["grouping", *[f"group-{i:02d}" for i in range(1, len(changed) + 1)], "report"]


def test_a_fresh_regeneration_matches_the_committed_tasks() -> None:
    """The full check, run only where the fork commit is already fetched: it needs git and Go."""
    import importlib.util

    spec = importlib.util.spec_from_file_location("ocr_regenerate", PACKAGE / "regenerate.py")
    regenerate = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(regenerate)
    commit = tomllib.loads(regenerate.SOURCE.read_text())["commit"]
    if not (regenerate.CACHE / "fork" / commit[:12] / ".git").exists() or not shutil.which("go"):
        pytest.skip("the fork commit is not in the cache or Go is not on PATH; run regenerate.py --check")
    assert regenerate.main(["--check"]) == 0
