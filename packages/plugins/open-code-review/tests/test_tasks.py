"""The Open Code Review eval tasks: what regenerate.py committed still matches its inputs.

The generator lives in the fork, so these tests hold the committed tasks to the things they are
copied from here: the code-review team tasks (snapshot, grader, known issues) and source.toml.
"""

import filecmp
import importlib.util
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
        """Collect one folder level, then its subfolders."""
        found.extend(prefix + n for n in cmp.left_only + cmp.right_only + cmp.funny_files)
        _, mismatch, errors = filecmp.cmpfiles(cmp.left, cmp.right, cmp.common_files, shallow=False)
        found.extend(prefix + n for n in mismatch + errors)
        for name, sub in cmp.subdirs.items():
            walk(sub, f"{prefix}{name}/")

    # ignore=[] and hide=[]: dircmp skips names such as __pycache__ and tags by default.
    walk(filecmp.dircmp(a, b, ignore=[], hide=[]), "")
    return sorted(found)


def _regenerate():
    """The wrapper script, loaded as a module."""
    spec = importlib.util.spec_from_file_location("ocr_regenerate", PACKAGE / "regenerate.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _team_task(folder: Path) -> None:
    """A team task folder with the files the generator reads, and one it does not."""
    (folder / "task.toml").parent.mkdir(parents=True)
    (folder / "task.toml").write_text('[[steps]]\nname = "security"\n[[steps]]\nname = "validator"\n')
    for name, text in {
        "environment/Dockerfile": "FROM scratch\n",
        "environment/repo.tar.gz": "snapshot",
        "environment/skills/reviewer/SKILL.md": "a reviewer skill",
        "steps/security/instruction.md": "Review it.\nWhat the change is meant to do: add a cache\n",
        "steps/security/solution/findings.security.json": '{"findings": []}',
        "steps/validator/tests/test.sh": "exit 0\n",
    }.items():
        (folder / name).parent.mkdir(parents=True, exist_ok=True)
        (folder / name).write_text(text)


def test_the_folder_comparison_counts_names_dircmp_skips_by_default(tmp_path: Path) -> None:
    """`tags` and `__pycache__` are on dircmp's default ignore list; a grader file may be named so."""
    for side, text in (("a", "one"), ("b", "two")):
        (tmp_path / side / "__pycache__").mkdir(parents=True)
        (tmp_path / side / "tags").write_text(text)
        (tmp_path / side / "__pycache__" / "x.pyc").write_text(text)
    assert _differences(tmp_path / "a", tmp_path / "b") == ["__pycache__/x.pyc", "tags"]


def test_the_digest_moves_with_what_the_generator_reads_from_a_team_task(tmp_path: Path, monkeypatch) -> None:
    """The tasks copy a team task's snapshot, grader and known issues, so those are inputs too."""
    regenerate = _regenerate()
    plugin, team = tmp_path / "open-code-review", tmp_path / "team" / "case-a"
    plugin.mkdir()
    (plugin / "source.toml").write_text('commit = "abc"\n')
    (plugin / "cases.toml").write_text(
        '[sources.team]\npath = "../team"\n[[cases]]\nsource = "team"\ntask = "case-a"\n'
    )
    _team_task(team)
    for name in ("SOURCE", "CASES"):
        monkeypatch.setattr(regenerate, name, plugin / getattr(regenerate, name).name)
    before = regenerate.digest()

    (team / "environment/skills/reviewer/SKILL.md").write_text("a reviewer skill, edited")
    (team / "steps/security/instruction.md").write_text(
        "Review it well.\nWhat the change is meant to do: add a cache\n"
    )
    assert regenerate.digest() == before, "a file or line the generator never reads moved the digest"

    for name, text in {
        "steps/security/solution/findings.security.json": '{"findings": [{"file": "a.py"}]}',
        "steps/validator/tests/test.sh": "exit 1\n",
        "environment/repo.tar.gz": "another snapshot",
        "steps/security/instruction.md": "Review it.\nWhat the change is meant to do: add two caches\n",
    }.items():
        (team / name).write_text(text)
        after = regenerate.digest()
        assert after != before, f"{name} changed and the digest did not"
        before = after


def _config(name: str) -> dict:
    """A committed task's task.toml."""
    return tomllib.loads((TASKS / name / "task.toml").read_text())


def test_every_case_has_its_tasks_and_no_other_task_is_committed() -> None:
    """A case row without its task folders, or a folder without a row, fails here."""
    assert sorted(p.name for p in TASKS.iterdir() if p.is_dir()) == sorted(CASES + TWINS)
    assert TWINS, "no case has an LLM-judge twin, so half the set would be missing unnoticed"


def test_the_tasks_were_written_by_the_generator_commit_source_toml_names() -> None:
    """Moving the pin without regenerating leaves the recorded commit behind."""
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
    """Both are copied byte for byte, so OCR is graded as the review team is."""
    team = TEAM / name
    validator = tomllib.loads((team / "task.toml").read_text())["steps"][-1]["name"]
    assert filecmp.cmp(
        team / "environment" / "repo.tar.gz", TASKS / name / "environment" / "repo.tar.gz", shallow=False
    )  # fmt: skip
    assert _differences(team / "steps" / validator / "tests", TASKS / name / "steps" / "report" / "tests") == []


@pytest.mark.parametrize("name", CASES + TWINS)
def test_the_oracle_states_every_known_issue_of_the_team_task(name: str) -> None:
    """The oracle's comments are the team oracle's findings, by file and first line."""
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
    """The answer key must never be in a folder uploaded to the agent's container."""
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
        history = [m for m in tar.getmembers() if m.name.startswith("repo/.git/")]
        tar.extractall(tmp_path, members=history, filter="data")
    git = ["git", "--git-dir", str(tmp_path / "repo" / ".git")]
    changed = subprocess.run(
        [*git, "diff", "--name-only", "--diff-filter=d", "HEAD~1", "HEAD"], check=True, capture_output=True, text=True
    ).stdout.split()
    for task in (name, f"{name}-llm-judge") if f"{name}-llm-judge" in TWINS else (name,):
        names = [s["name"] for s in _config(task)["steps"]]
        assert names == ["grouping", *[f"group-{i:02d}" for i in range(1, len(changed) + 1)], "report"]


def test_the_committed_tasks_are_the_tree_the_generator_wrote(tmp_path: Path) -> None:
    """Needs no fork checkout or Go, so a hand edit to a generated file fails on every machine."""
    regenerate = _regenerate()
    recorded = tomllib.loads(regenerate.GENERATED_FROM.read_text())["tree"]
    assert regenerate.tree_digest(TASKS) == recorded, "evals/tasks differs from what regenerate.py wrote"

    (tmp_path / "a" / "steps").mkdir(parents=True)
    script = tmp_path / "a" / "steps" / "setup.sh"
    script.write_text("exit 78\n")
    before = regenerate.tree_digest(tmp_path)
    script.chmod(0o755)
    executable = regenerate.tree_digest(tmp_path)
    script.write_text("exit 0\n")
    assert len({before, executable, regenerate.tree_digest(tmp_path)}) == 3


def test_a_fresh_regeneration_matches_the_committed_tasks() -> None:
    """The full check, run only where the fork commit is already fetched: it needs git and Go."""
    regenerate = _regenerate()
    commit = tomllib.loads(regenerate.SOURCE.read_text())["commit"]
    if not (regenerate.CACHE / "fork" / commit[:12] / ".git").exists() or not shutil.which("go"):
        pytest.skip("the fork commit is not in the cache or Go is not on PATH; run regenerate.py --check")
    assert regenerate.main(["--check"]) == 0
