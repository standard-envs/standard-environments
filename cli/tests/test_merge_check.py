"""The merge check tests a PR on the main it will land on, not the main it left."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from scripts import merge_check
from scripts import run_touched_tests as gate

#: The real GitHub lookup, which the fixture replaces with a fixed answer.
REAL_BASE_BRANCH = merge_check._base_branch


def _test_file(source: str, name: str, check: str) -> str:
    """A test module importing from *source* whose test *name* asserts *check*."""
    return f"from services.demo.{source}\n\n\ndef {name}():\n    assert {check}\n"


PYPROJECT = (
    "[tool.pytest.ini_options]\n"
    'testpaths = ["services/demo/tests"]\n'
    'pythonpath = ["services/demo/src"]\n'
)
DOCKERFILE = (
    "FROM python\n"
    "RUN set -eux; \\\n"
    "    python -c \"import services.demo.main; print('control plane import ok')\"\n"
)
BASE = {
    "pyproject.toml": PYPROJECT,
    "images/control-plane/Dockerfile": DOCKERFILE,
    "services/demo/__init__.py": "",
    "services/demo/a.py": "X = 1\n",
    "services/demo/main.py": "VALUE = 2\n",
    "services/demo/worker.py": "def run(activities):\n    return len(activities)\n",
    "services/demo/tests/test_a.py": _test_file("a import X", "test_x", "X == 1"),
}
# Run the real merged-tree gate with small fixture adapters for external tools.
GATE_ADAPTER = """
import json as _fixture_json
import os as _fixture_os
import subprocess as _fixture_subprocess
import sys as _fixture_sys

if _fixture_os.environ.get("MERGE_CHECK_REAL_SELECTOR") != "1":
    touched_surfaces = lambda paths, **kwargs: ([], False, [])
production_gate = lambda paths: ("", "")
if _fixture_os.environ.get("MERGE_CHECK_NODE_TEST") == "1":
    NODE_PACKAGES = {
        "services/pkg/": (("sh", "-c", "test -f services/pkg/needed.txt"),)
    }
    NODE_PACKAGE_INPUTS = {}

def execute(paths, *, python_roots=None, **kwargs):
    '''Record gate paths and run the selected fixture tests.'''
    log = _fixture_os.environ.get("MERGE_CHECK_GATE_LOG")
    if log:
        with open(log, "a") as output:
            output.write(_fixture_json.dumps(paths) + "\\n")
    advance = _fixture_os.environ.get("MERGE_CHECK_ADVANCE")
    if advance:
        _fixture_subprocess.run([_fixture_sys.executable, advance], check=True)
    tests = existing([path for path in paths if test_kind(path)])
    tests += python_roots or []
    if tests and _fixture_os.environ.get("MERGE_CHECK_REAL_RUNNER") == "1":
        _fixture_subprocess.run(
            [_fixture_sys.executable, "-c", _FIXTURE_REAL_RUNNER,
             "gate", "--suite-lock", *tests],
            env=dict(_fixture_os.environ, GE_BOUNDED_SUITE="gate"), check=True
        )
    elif tests:
        _fixture_subprocess.run(
            [_fixture_sys.executable, "-m", "pytest", "-c", "pyproject.toml",
             "-q", "-p", "no:cacheprovider", *tests], check=True
        )
"""
SCRIPT_ROOT = Path(__file__).resolve().parents[2]
for _file in (
    "scripts/run_touched_tests.py",
    "scripts/surface_map.py",
    "scripts/compile_graph.py",
    "scripts/import_cache.py",
    "scripts/polling_parser_install.py",
    "scripts/suite_lock.py",
    "scripts/gate_temp.py",
    "scripts/terraform_roots.py",
    "scripts/deploy_decide.py",
    "scripts/lanes/bounded_suite.py",
    "scripts/lanes/lane_plugin/lane_share.py",
    "scripts/lanes/lane_plugin/rss_budget.py",
    "scripts/lanes/lane_plugin/skip_report.py",
):
    BASE[_file] = (SCRIPT_ROOT / _file).read_text()
BASE["scripts/__init__.py"] = ""
# The merged tree's own gate runner on private locks, as `execute` starts it for a push.
REAL_RUNNER = (
    "import os, sys\n"
    "from scripts import suite_lock\n"
    "from scripts.lanes import bounded_suite\n"
    "suite_lock.LOCK_DIRECTORY = os.environ['MERGE_CHECK_LOCKS']\n"
    "bounded_suite._suite_root = lambda *_: os.environ['TMPDIR']\n"
    "sys.argv = ['bounded_suite.py', *sys.argv[1:]]\n"
    "raise SystemExit(bounded_suite.main())\n"
)
BASE["scripts/run_touched_tests.py"] += GATE_ADAPTER
BASE["scripts/run_touched_tests.py"] += f"_FIXTURE_REAL_RUNNER = {REAL_RUNNER!r}\n"
RENAMED = {
    "services/demo/a.py": "Y = 1\n",
    "services/demo/tests/test_a.py": _test_file("a import Y", "test_y", "Y == 1"),
}


def _git(repo: Path, *args: str) -> str:
    """Run git in *repo* as a fixed author and return its output."""
    command = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t"]
    done = subprocess.run(
        [*command, "-c", "commit.gpgsign=false", *args],
        check=True,
        capture_output=True,
        text=True,
    )
    return done.stdout.strip()


def _commit(repo: Path, files: dict[str, str]) -> str:
    """Write *files* into *repo*, commit them and return the commit."""
    for name, text in files.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(text)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "c")
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def clone(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A clone of a bare origin whose main holds BASE, with the check pointed at it."""
    origin, work = tmp_path / "origin.git", tmp_path / "work"
    subprocess.run(
        ["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True
    )
    subprocess.run(["git", "init", "-q", "-b", "main", str(work)], check=True)
    _commit(work, BASE)
    _git(work, "remote", "add", "origin", str(origin))
    _git(work, "push", "-q", "origin", "main")
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    named: list[str] = []
    gate.ROOT_NAMES = named

    def derived() -> str:
        """Record the directory each call happened in, and name the gate's scratch."""
        named.append(Path.cwd().name)
        return str(scratch)

    monkeypatch.setattr(gate, "make_gate_temp_dir", derived)
    monkeypatch.setenv("TMPDIR", str(scratch))
    monkeypatch.setattr(merge_check, "PYTHON", (sys.executable,))
    # GitHub's answer for the PR's base branch; a stacked-PR test names another.
    monkeypatch.setattr(merge_check, "_base_branch", lambda pr: "main")
    monkeypatch.setenv("MERGE_CHECK_GATE_LOG", str(tmp_path / "gate.log"))
    monkeypatch.chdir(work)
    return work


def _land_on_main(work: Path, files: dict[str, str]) -> str:
    """Commit *files* on top of origin's main and push them there, as a merge does."""
    _git(work, "fetch", "-q", "origin", "main")
    _git(work, "checkout", "-q", "--detach", "origin/main")
    sha = _commit(work, files)
    _git(work, "push", "-q", "origin", "HEAD:main")
    return sha


def _open_pr(work: Path, number: int, base: str, files: dict[str, str]) -> str:
    """Commit *files* on *base* and publish them as GitHub's ref for PR *number*."""
    _git(work, "checkout", "-q", "--detach", base)
    sha = _commit(work, files)
    _git(work, "push", "-q", "origin", f"HEAD:refs/pull/{number}/head")
    return sha


def _gate_calls(clone: Path) -> list[list[str]]:
    """Read the paths recorded by the merged-tree fixture gate."""
    log = clone.parent / "gate.log"
    return (
        [json.loads(line) for line in log.read_text().splitlines()]
        if log.exists()
        else []
    )


@pytest.mark.parametrize(
    ("files", "tier"),
    [
        (
            {"services/demo/main.py": "from services.demo.a import X\n\nVALUE = X\n"},
            "import",
        ),
        (
            {"services/demo/tests/test_b.py": _test_file("a import X", "test_b", "X")},
            "collect",
        ),
    ],
)
def test_a_name_main_removed_fails_the_merge_result(
    clone: Path, capsys: pytest.CaptureFixture[str], files: dict[str, str], tier: str
) -> None:
    """A PR importing a name main has since removed passes alone and fails merged."""
    base = _git(clone, "rev-parse", "HEAD")
    _land_on_main(clone, RENAMED)
    _open_pr(clone, 7, base, files)

    assert merge_check.check(7, "origin") == 1
    out = capsys.readouterr().out
    assert f"merge-check: {tier} failed" in out
    assert "cannot import name 'X'" in out


def test_a_changed_test_that_fails_only_merged_fails_tier_two(
    clone: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Tier 2 hands `execute` the PR's changes on the merge result, none of main's."""
    base = _git(clone, "rev-parse", "HEAD")
    _land_on_main(
        clone,
        {
            "services/demo/worker.py": (
                "def run(activities):\n"
                "    assert 'release' in activities, 'release activity missing'\n"
                "    return len(activities)\n"
            ),
            "services/demo/tests/test_worker.py": (
                "from services.demo.worker import run\n\n\n"
                "def test_release():\n    assert run(['bind', 'release']) == 2\n"
            ),
            "services/demo/tests/test_a.py": _test_file(
                "a import X", "test_x", "X == 1 > 0"
            ),
        },
    )
    added = "services/demo/tests/test_retry.py"
    _open_pr(
        clone,
        8,
        base,
        {
            "services/demo/a.py": "X = 1\nZ = 3\n",
            added: _test_file("worker import run", "test_retry", "run(['bind']) == 1"),
        },
    )
    assert merge_check.check(8, "origin") == 1
    assert _gate_calls(clone) == [["services/demo/a.py", added]]
    assert "merge-check: the gate failed on the merge result" in capsys.readouterr().out


def test_a_head_that_already_holds_main_is_still_checked(
    clone: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A `--no-verify` push skips the gate, so a head on the current main is checked."""
    main = _land_on_main(clone, RENAMED)
    _open_pr(
        clone, 9, main, {"services/demo/main.py": "from services.demo.a import X\n"}
    )

    assert merge_check.check(9, "origin") == 1
    assert "merge-check: import failed" in capsys.readouterr().out


def test_a_clean_merge_result_passes_and_names_the_checked_head(
    clone: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A PR that still works on the moved main passes, naming the head to merge."""
    base = _git(clone, "rev-parse", "HEAD")
    tip = _land_on_main(
        clone, {"services/demo/worker.py": "def run(activities):\n    return 0\n"}
    )
    head = _open_pr(
        clone,
        10,
        base,
        {"services/demo/tests/test_d.py": _test_file("a import X", "test_d", "X")},
    )
    assert merge_check.check(10, "origin") == 0
    assert capsys.readouterr().out.splitlines()[-1] == (
        f"merge-check: PR 10 head {head} passes on main {tip}; "
        f"run: gh pr merge 10 --squash --match-head-commit {head}"
    )


def test_main_moving_during_the_check_asks_for_one_more_run(
    clone: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A merge that lands mid-check makes the result stale; the check does not loop."""
    base = _git(clone, "rev-parse", "HEAD")
    _open_pr(
        clone, 11, base, {"services/demo/tests/test_e.py": "def test_e():\n    pass\n"}
    )
    _land_on_main(
        clone, {"services/demo/worker.py": "def run(activities):\n    return 0\n"}
    )
    other = clone.parent / "other"
    subprocess.run(
        ["git", "clone", "-q", str(clone.parent / "origin.git"), str(other)], check=True
    )
    advance = clone.parent / "advance.py"
    advance.write_text(
        "import subprocess\nfrom pathlib import Path\n"
        f"repo = Path({str(other)!r})\n"
        "(repo / 'services/demo/late.py').write_text('LATE = 1\\n')\n"
        "git = ['git', '-C', str(repo), '-c', 'user.name=t', '-c', 'user.email=t@t']\n"
        "subprocess.run([*git, 'add', '-A'], check=True)\n"
        "subprocess.run([*git, '-c', 'commit.gpgsign=false', 'commit', '-qm', 'c'], "
        "check=True)\n"
        "subprocess.run([*git, 'push', '-q', 'origin', 'HEAD:main'], check=True)\n"
    )
    monkeypatch.setenv("MERGE_CHECK_ADVANCE", str(advance))

    assert merge_check.check(11, "origin") == 3
    assert len(_gate_calls(clone)) == 1
    assert "main moved" in capsys.readouterr().out


def test_a_textual_conflict_is_reported_without_running_anything(
    clone: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """GitHub would refuse a conflicting merge too, so the check runs nothing."""
    base = _git(clone, "rev-parse", "HEAD")
    _land_on_main(clone, {"services/demo/main.py": "VALUE = 3\n"})
    _open_pr(clone, 12, base, {"services/demo/main.py": "VALUE = 4\n"})
    monkeypatch.setattr(merge_check, "PYTHON", ("false",))
    assert merge_check.check(12, "origin") == 1
    assert "conflict" in capsys.readouterr().out
    assert _gate_calls(clone) == []


def test_an_unknown_pr_exits_2_naming_the_git_command(
    clone: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A check that could not run is not a failed PR, so it gets its own exit code."""
    monkeypatch.setattr(sys, "argv", ["merge_check.py", "99"])

    assert merge_check.main() == 2
    assert "refs/pull/99/head" in capsys.readouterr().out


def test_a_merge_tree_error_is_not_reported_as_a_conflict(
    clone: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Only `git merge-tree` exit 1 is a conflict; history it cannot merge exits 2."""
    _git(clone, "checkout", "-q", "--orphan", "stray")
    _commit(clone, {"services/demo/stray.py": "S = 1\n"})
    _git(clone, "push", "-q", "origin", "HEAD:refs/pull/13/head")
    monkeypatch.setattr(sys, "argv", ["merge_check.py", "13"])

    assert merge_check.main() == 2
    out = capsys.readouterr().out
    assert "conflict" not in out
    assert "merge-tree" in out


def test_a_pr_into_another_branch_is_checked_on_that_branch(
    clone: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A stacked PR merges into its own base, read in a clone that tracks only main."""
    _git(
        clone,
        "config",
        "remote.origin.fetch",
        "+refs/heads/main:refs/remotes/origin/main",
    )
    feature = _commit(clone, {"services/demo/b.py": "B = 1\n"})
    _git(clone, "push", "-q", "origin", "HEAD:refs/heads/feature")
    _land_on_main(clone, {"services/demo/b.py": "B = 2\n"})
    test_f = _test_file("b import B", "test_f", "B == 1")
    _open_pr(clone, 14, feature, {"services/demo/tests/test_f.py": test_f})
    monkeypatch.setattr(merge_check, "_base_branch", lambda pr: "feature")

    assert merge_check.check(14, "origin") == 0
    assert "passes on feature" in capsys.readouterr().out
    monkeypatch.setattr(merge_check, "_base_branch", lambda pr: "main")
    assert merge_check.check(14, "origin") == 1
    assert "conflict with main" in capsys.readouterr().out


def test_a_pr_retargeted_during_the_check_asks_for_one_more_run(
    clone: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """`--match-head-commit` pins the head and not the base, so a retarget voids it."""
    base = _git(clone, "rev-parse", "HEAD")
    _open_pr(
        clone, 15, base, {"services/demo/tests/test_g.py": "def test_g():\n    pass\n"}
    )
    answers = iter(["main", "release"])
    monkeypatch.setattr(merge_check, "_base_branch", lambda pr: next(answers))

    assert merge_check.check(15, "origin") == 3
    assert "now merges into release" in capsys.readouterr().out


def test_a_pr_change_to_a_test_main_renamed_runs_at_its_new_path(
    clone: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The merge carries the PR's edit to the renamed file, so tier 2 runs it there."""
    worker_tests = (
        "from services.demo.worker import run\n\n\n"
        "def test_one():\n    assert run(['a']) == 1\n\n\n"
        "def test_two():\n    assert run(['a', 'b']) == 2\n"
    )
    base = _land_on_main(clone, {"services/demo/tests/test_worker.py": worker_tests})
    _git(
        clone,
        "mv",
        "services/demo/tests/test_worker.py",
        "services/demo/tests/test_dispatch.py",
    )
    floor = "def run(activities):\n    return max(1, len(activities))\n"
    _commit(clone, {"services/demo/worker.py": floor})
    _git(clone, "push", "-q", "origin", "HEAD:main")
    added = worker_tests + "\n\ndef test_none():\n    assert run([]) == 0\n"
    _open_pr(clone, 16, base, {"services/demo/tests/test_worker.py": added})
    assert merge_check.check(16, "origin") == 1
    assert _gate_calls(clone) == [["services/demo/tests/test_dispatch.py"]]
    assert "the gate failed on the merge result" in capsys.readouterr().out


def test_a_pr_touching_a_package_runs_its_suite_on_the_merge_result(
    clone: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Tier 2 runs a touched package's suite, as the gate does for Zero and motion."""
    monkeypatch.setenv("MERGE_CHECK_NODE_TEST", "1")
    base = _land_on_main(clone, {"services/pkg/needed.txt": "x\n"})
    _git(clone, "rm", "-q", "services/pkg/needed.txt")
    _commit(clone, {"services/pkg/other.txt": "y\n"})
    _git(clone, "push", "-q", "origin", "HEAD:main")
    _open_pr(clone, 17, base, {"services/pkg/feature.txt": "z\n"})

    assert merge_check.check(17, "origin") == 1
    assert "the gate failed on the merge result" in capsys.readouterr().out


def test_a_pr_deleting_a_package_file_runs_that_package_suite(
    clone: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A deletion is a change to its package, so the package's suite still runs."""
    monkeypatch.setenv("MERGE_CHECK_NODE_TEST", "1")
    base = _land_on_main(clone, {"services/pkg/needed.txt": "x\n"})
    _git(clone, "rm", "-q", "services/pkg/needed.txt")
    _commit(clone, {})
    _git(clone, "push", "-q", "origin", "HEAD:refs/pull/18/head")
    assert _git(clone, "rev-parse", "HEAD~1") == base

    assert merge_check.check(18, "origin") == 1
    assert "the gate failed on the merge result" in capsys.readouterr().out


def test_suites_sharing_a_test_file_name_are_collected_apart(
    clone: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two suites each holding `test_same.py` collect alone, though not together."""
    testpaths = '["services/one/tests", "services/two/tests"]'
    same = "def test_same():\n    pass\n"
    base = _land_on_main(
        clone,
        {
            "pyproject.toml": f"[tool.pytest.ini_options]\ntestpaths = {testpaths}\n",
            "services/one/tests/test_same.py": same,
            "services/two/tests/test_same.py": same,
        },
    )
    _open_pr(clone, 19, base, {"services/demo/b.py": "B = 1\n"})
    assert merge_check.check(19, "origin") == 0


def test_the_cli_builds_on_the_branch_github_names(
    clone: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """`main` asks `gh pr view` for the base branch and checks the PR there."""
    feature = _commit(clone, {"services/demo/b.py": "B = 1\n"})
    _git(clone, "push", "-q", "origin", "HEAD:refs/heads/feature")
    _land_on_main(clone, {"services/demo/b.py": "B = 2\n"})
    _open_pr(clone, 20, feature, {"services/demo/c.py": "C = 1\n"})
    tools = tmp_path / "bin"
    tools.mkdir()
    view = "pr view 20 --json baseRefName,isCrossRepository"
    answer = '{"baseRefName": "feature", "isCrossRepository": false}'
    (tools / "gh").write_text(f'#!/bin/sh\n[ "$*" = "{view}" ] && echo \'{answer}\'\n')
    (tools / "gh").chmod(0o755)
    monkeypatch.setenv("PATH", f"{tools}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr(merge_check, "_base_branch", REAL_BASE_BRANCH)
    monkeypatch.setattr(sys, "argv", ["merge_check.py", "20"])

    assert merge_check.main() == 0
    assert "passes on feature" in capsys.readouterr().out


def test_an_unchanged_test_the_map_ties_to_a_changed_file_runs(
    clone: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Tier 2 runs what the hook's own selector chooses for the merged change."""
    source = "services/demo/src/demo_core/worker.py"
    counted = "def run(activities):\n    return len(activities)\n"
    package = {"services/demo/src/demo_core/__init__.py": "", source: counted}
    base = _land_on_main(clone, package)
    pinned = "from demo_core.worker import run\n\n\ndef test_one():\n"
    pinned += "    assert run(['a']) == 1\n"
    _land_on_main(clone, {"services/demo/tests/test_worker.py": pinned})
    doubled = "def run(activities):\n    return 2 * len(activities)\n"
    _open_pr(clone, 21, base, {source: doubled})
    monkeypatch.setenv("MERGE_CHECK_REAL_SELECTOR", "1")

    assert merge_check.check(21, "origin") == 1
    assert "the gate failed on the merge result" in capsys.readouterr().out


def test_a_merged_code_file_no_test_reaches_is_refused_as_the_hook_does(
    clone: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    """A push refuses code no test imports or reads, so the merge check does too."""
    base = _git(clone, "rev-parse", "HEAD")
    _land_on_main(clone, {"services/demo/b.py": "B = 2\n"})
    _open_pr(clone, 24, base, {"services/demo/orphan.py": "Z = 1\n"})
    monkeypatch.setenv("MERGE_CHECK_REAL_SELECTOR", "1")

    assert merge_check.check(24, "origin") == 1
    assert "unmapped code ['services/demo/orphan.py']" in capfd.readouterr().out


def test_a_missing_command_exits_2_naming_it(
    clone: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A command that cannot start, like `gh` absent from PATH, is a command failure."""
    monkeypatch.setenv("PATH", str(clone / "no-such-bin"))
    monkeypatch.setattr(merge_check, "_base_branch", REAL_BASE_BRANCH)
    monkeypatch.setattr(sys, "argv", ["merge_check.py", "25"])

    assert merge_check.main() == 2
    assert "'gh'" in capsys.readouterr().out


def test_new_polling_in_what_the_merge_adds_is_refused_as_the_hook_does(
    clone: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A `--no-verify` push skips the hook's polling check; the merge result gets it."""
    base = _git(clone, "rev-parse", "HEAD")
    _land_on_main(clone, {"services/demo/b.py": "B = 2\n"})
    loop = "import time\n\n\ndef wait(ready):\n    while not ready():\n"
    loop += "        time.sleep(1)\n"
    _open_pr(clone, 26, base, {"services/demo/c.py": loop})
    assert merge_check.check(26, "origin") == 1
    out = capsys.readouterr().out
    assert "merge-check: polling policy failed" in out
    assert "services/demo/c.py: wait [loop-sleep] 0 -> 1" in out
    assert _gate_calls(clone) == []


def test_a_changed_test_with_a_non_ascii_name_still_runs(
    clone: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Git quotes such a name unless asked for NUL-separated output, hiding the test."""
    base = _git(clone, "rev-parse", "HEAD")
    _land_on_main(clone, {"services/demo/b.py": "B = 2\n"})
    failing = _test_file("b import B", "test_b", "B == 1")
    _open_pr(clone, 22, base, {"services/demo/tests/test_café.py": failing})
    assert merge_check.check(22, "origin") == 1
    assert "the gate failed on the merge result" in capsys.readouterr().out


def test_a_pr_from_a_fork_is_refused_before_its_code_runs(
    clone: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only a branch of this repository is trusted to run on the merger's machine."""
    tools = tmp_path / "bin"
    tools.mkdir()
    view = "pr view 23 --json baseRefName,isCrossRepository"
    answer = '{"baseRefName": "main", "isCrossRepository": true}'
    (tools / "gh").write_text(f'#!/bin/sh\n[ "$*" = "{view}" ] && echo \'{answer}\'\n')
    (tools / "gh").chmod(0o755)
    monkeypatch.setenv("PATH", f"{tools}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr(merge_check, "_base_branch", REAL_BASE_BRANCH)
    with pytest.raises(SystemExit, match="from a fork"):
        merge_check.check(23, "origin")
    assert _gate_calls(clone) == []


def test_a_module_renamed_with_its_test_imports_passes_as_in_the_hook(
    clone: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The hook excuses a renamed module's old path from its git rename record."""
    old, new = (
        "services/demo/src/demo_core/old.py",
        "services/demo/src/demo_core/new.py",
    )
    test = "services/demo/tests/test_values.py"
    module = "".join(f"VALUE_{n} = {n}\n" for n in range(20))
    importing = "from demo_core.{} import VALUE_1\n\n\ndef test_one():\n"
    importing += "    assert VALUE_1 == 1\n"
    package = {"services/demo/src/demo_core/__init__.py": "", old: module}
    base = _land_on_main(clone, {**package, test: importing.format("old")})
    _land_on_main(clone, {"services/demo/b.py": "B = 2\n"})
    _git(clone, "checkout", "-q", "--detach", base)
    _git(clone, "mv", old, new)
    _commit(clone, {test: importing.format("new")})
    _git(clone, "push", "-q", "origin", "HEAD:refs/pull/28/head")
    monkeypatch.setenv("MERGE_CHECK_REAL_SELECTOR", "1")

    assert merge_check.check(28, "origin") == 0
    assert "passes on main" in capsys.readouterr().out


def test_a_missing_polling_policy_fails_the_check(
    clone: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The polling refusal fails closed: a moved policy script stops the check."""
    base = _git(clone, "rev-parse", "HEAD")
    _open_pr(
        clone, 29, base, {"services/demo/tests/test_p.py": "def test_p():\n    pass\n"}
    )
    monkeypatch.setattr(merge_check, "POLLING_POLICY", clone / "no_such_policy.py")
    assert merge_check.check(29, "origin") == 1
    assert "merge-check: polling policy failed" in capsys.readouterr().out
    assert _gate_calls(clone) == []


def test_a_merged_gate_failure_is_not_hidden_by_the_launcher_gate(
    clone: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    """The merged tree's gate decides, with the caller's environment intact."""
    base = _git(clone, "rev-parse", "HEAD")
    merged_gate = (
        "import os\n"
        "def _diff_changes(base, head):\n    return ()\n"
        "def execute_gate(paths, **kwargs):\n"
        "    assert os.environ['MERGE_CHECK_TEST_TOKEN'] == 'inherited'\n"
        "    assert os.environ['PATH'] == os.environ['MERGE_CHECK_EXPECTED_PATH']\n"
        "    assert os.environ['TMPDIR'] == "
        "os.environ['MERGE_CHECK_EXPECTED_GATE_TMPDIR']\n"
        "    raise ValueError('merged gate refused')\n"
    )
    _open_pr(
        clone,
        30,
        base,
        {"scripts/__init__.py": "", "scripts/run_touched_tests.py": merged_gate},
    )
    monkeypatch.setenv("MERGE_CHECK_TEST_TOKEN", "inherited")
    monkeypatch.setenv("MERGE_CHECK_EXPECTED_PATH", os.environ["PATH"])
    original_tmp = clone.parent / "caller-temp"
    original_tmp.mkdir()
    monkeypatch.setenv("TMPDIR", str(original_tmp))
    monkeypatch.setenv(
        "MERGE_CHECK_EXPECTED_GATE_TMPDIR", str(clone.parent / "scratch")
    )
    startup = clone.parent / "startup"
    startup.mkdir()
    launch_tmp = clone.parent / "launch-tmpdir"
    (startup / "sitecustomize.py").write_text(
        "import os, sys\n"
        "if any('gate.execute_gate(request' in arg for arg in sys.orig_argv):\n"
        "    with open(os.environ['MERGE_CHECK_LAUNCH_TMP'], 'w') as result:\n"
        "        result.write(os.environ.get('TMPDIR', ''))\n"
    )
    monkeypatch.setenv("MERGE_CHECK_LAUNCH_TMP", str(launch_tmp))
    monkeypatch.setenv("PYTHONPATH", str(startup))

    assert merge_check.check(30, "origin") == 1
    assert "merged gate refused" in capfd.readouterr().out
    assert launch_tmp.read_text() == str(original_tmp)


def test_the_merged_gate_uses_the_cache_temp_directory(
    clone: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    """Gate code and Python temp files use the gate scratch, not caller TMPDIR."""
    base = _git(clone, "rev-parse", "HEAD")
    _open_pr(
        clone,
        38,
        base,
        {
            "scripts/run_touched_tests.py": (
                "import os\nimport tempfile\n"
                "def _diff_changes(base, head):\n    return ()\n"
                "def execute_gate(paths, **kwargs):\n"
                "    print('child TMPDIR:', os.environ.get('TMPDIR'), flush=True)\n"
                "    print('child tempfile:', tempfile.gettempdir(), flush=True)\n"
            )
        },
    )
    monkeypatch.setenv("TMPDIR", "/tmp")

    assert merge_check.check(38, "origin") == 0
    output = capfd.readouterr().out
    assert f"child TMPDIR: {clone.parent / 'scratch'}" in output
    assert f"child tempfile: {clone.parent / 'scratch'}" in output
    assert "tree" not in gate.ROOT_NAMES, "the root came after entering the tree"


def test_a_missing_merged_gate_cannot_fall_back_to_pythonpath(
    clone: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An inherited Python path cannot substitute a missing merged-tree gate."""
    _git(clone, "rm", "-q", "scripts/run_touched_tests.py")
    _git(clone, "commit", "-qm", "remove gate")
    _git(clone, "push", "-q", "origin", "HEAD:refs/pull/33/head")
    fallback = tmp_path / "fallback"
    fallback.mkdir()
    (fallback / "run_touched_tests.py").write_text(
        "def _diff_changes(base, head):\n    return ()\n"
        "def execute_gate(paths, **kwargs):\n    pass\n"
    )
    monkeypatch.setenv("PYTHONPATH", str(fallback))

    assert merge_check.check(33, "origin") == 1


def test_a_missing_gate_dependency_cannot_fall_back_to_pythonpath(
    clone: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A merged gate cannot borrow an older selector from the caller's path."""
    _git(clone, "rm", "-q", "scripts/surface_map.py")
    _commit(
        clone,
        {
            "scripts/run_touched_tests.py": (
                "import os\nimport surface_map\n"
                "def _diff_changes(base, head):\n    return ()\n"
                "def execute_gate(paths, **kwargs):\n"
                "    open(os.environ['MERGE_CHECK_BORROWED'], 'w').write('ran')\n"
            )
        },
    )
    _git(clone, "push", "-q", "origin", "HEAD:refs/pull/34/head")
    fallback = tmp_path / "fallback"
    fallback.mkdir()
    monkeypatch.setattr(merge_check, "__file__", str(fallback / "merge_check.py"))
    (fallback / "surface_map.py").write_text("# old selector\n")
    marker = tmp_path / "borrowed"
    monkeypatch.setenv("PYTHONPATH", str(fallback))
    monkeypatch.setenv("MERGE_CHECK_BORROWED", str(marker))

    assert merge_check.check(34, "origin") == 1
    assert not marker.exists()


@pytest.mark.parametrize("lazy", [False, True], ids=["at-import", "during-execution"])
def test_any_gate_dependency_from_the_launcher_tree_fails_closed(
    clone: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lazy: bool
) -> None:
    """A helper cannot come from the launcher at import time or during the gate."""
    import_at_start = "" if lazy else "import new_gate_helper\n"
    gate_body = "    import new_gate_helper\n" if lazy else "    pass\n"
    _commit(
        clone,
        {
            "scripts/run_touched_tests.py": (
                import_at_start
                + "def _diff_changes(base, head):\n    return ()\n"
                + "def execute_gate(paths, **kwargs):\n"
                + gate_body
            )
        },
    )
    _git(clone, "push", "-q", "origin", "HEAD:refs/pull/35/head")
    launcher = tmp_path / "launcher-scripts"
    launcher.mkdir()
    (launcher / "new_gate_helper.py").write_text("# launcher's old helper\n")
    monkeypatch.setattr(merge_check, "__file__", str(launcher / "merge_check.py"))
    monkeypatch.setenv("PYTHONPATH", str(launcher))

    assert merge_check.check(35, "origin") == 1


@pytest.mark.parametrize(
    ("merged_gate", "message"),
    [
        (
            "import subprocess\n"
            "def _diff_changes(base, head):\n"
            "    raise subprocess.CalledProcessError(7, ['git', 'diff'], "
            "stderr='bad diff')\n"
            "def execute_gate(paths, **kwargs):\n    pass\n",
            "git diff exited 7",
        ),
        (
            "def _diff_changes(base, head):\n    return ()\n"
            "def execute_gate(paths, **kwargs):\n"
            "    raise FileNotFoundError(2, 'No such file', 'missing-tool')\n",
            "missing-tool",
        ),
    ],
)
def test_gate_command_errors_keep_exit_two(
    clone: Path,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
    merged_gate: str,
    message: str,
) -> None:
    """Command errors are distinct from a gate test that ran and failed."""
    base = _git(clone, "rev-parse", "HEAD")
    _open_pr(clone, 36, base, {"scripts/run_touched_tests.py": merged_gate})
    monkeypatch.setattr(sys, "argv", ["merge_check.py", "36"])

    assert merge_check.main() == 2
    assert message in capfd.readouterr().out


def test_leading_whitespace_in_first_changed_path_reaches_the_gate(
    clone: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """NUL-delimited paths retain whitespace and newlines before selection."""
    base = _git(clone, "rev-parse", "HEAD")
    _open_pr(
        clone,
        31,
        base,
        {
            " leading.txt": "one\n",
            "middle\nname.txt": "two\n",
            "trailing.txt ": "three\n",
        },
    )
    assert merge_check.check(31, "origin") == 0
    assert _gate_calls(clone) == [[" leading.txt", "middle\nname.txt", "trailing.txt "]]


def test_fetch_head_interleaving_cannot_replace_the_selected_base(
    clone: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A second fetch cannot replace the first check's selected remote tip."""
    expected = _git(clone, "rev-parse", "HEAD")
    _git(clone, "checkout", "-qb", "other")
    other = _commit(clone, {"other.txt": "other\n"})
    _git(clone, "push", "-q", "origin", "HEAD:refs/heads/other")
    assert other != expected
    real_git = merge_check._git
    interleaved = False

    def interleave(*args: str) -> str:
        """Fetch the other branch after the check's first fetch returns."""
        nonlocal interleaved
        result = real_git(*args)
        if args[:2] == ("fetch", "-q") and not interleaved:
            interleaved = True
            real_git("fetch", "-q", "origin", "other")
        return result

    monkeypatch.setattr(merge_check, "_git", interleave)
    assert merge_check._tip("origin", "main") == expected
    assert interleaved


def test_a_missing_configured_testpath_fails_collection(
    clone: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Removing a configured suite cannot turn its collection into a pass."""
    _git(clone, "rm", "-r", "-q", "services/demo/tests")
    _git(clone, "commit", "-qm", "remove configured suite")
    _git(clone, "push", "-q", "origin", "HEAD:refs/pull/32/head")

    assert merge_check.check(32, "origin") == 1
    assert "services/demo/tests" in capsys.readouterr().out


@pytest.mark.parametrize(
    "advertisement",
    [
        "not-a-sha\trefs/heads/main",
        "a" * 40 + "\trefs/heads/other",
        ("a" * 40 + "\trefs/heads/main\n") * 2,
    ],
)
def test_an_invalid_remote_advertisement_fails_closed(
    monkeypatch: pytest.MonkeyPatch, advertisement: str
) -> None:
    """A malformed or ambiguous remote answer cannot select a commit."""
    monkeypatch.setattr(merge_check, "_git", lambda *args: advertisement)
    with pytest.raises(subprocess.CalledProcessError):
        merge_check._tip("origin", "main")


def test_the_merged_gate_runs_a_prs_tests_on_the_slot_database(
    clone: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The merged tree's real gate runner gives a PR's tests the slot database, not the
    one the caller of the check names."""
    base = _git(clone, "rev-parse", "HEAD")
    probe = (
        "import os\n\n\ndef test_probe():\n"
        '    """Write the database URL this test saw."""\n'
        "    with open(os.environ['PROBE_LOG'], 'w') as log:\n"
        "        log.write(os.environ.get('GE_API_TEST_DATABASE_URL', 'unset'))\n"
    )
    _open_pr(clone, 41, base, {"services/demo/tests/test_probe.py": probe})
    log = tmp_path / "probe.log"
    monkeypatch.setenv("MERGE_CHECK_REAL_RUNNER", "1")
    monkeypatch.setenv("MERGE_CHECK_LOCKS", str(tmp_path / "locks"))
    monkeypatch.setenv("PROBE_LOG", str(log))
    monkeypatch.setenv(
        "GE_API_TEST_DATABASE_URL", "postgresql+asyncpg://ge:ge@localhost:5432/ge_test"
    )
    assert merge_check.check(41, "origin") == 0
    owned = f"ge_test_slot_u{os.geteuid()}"
    assert log.read_text() == f"postgresql+asyncpg://ge:ge@localhost:5432/{owned}"


def test_the_merge_tree_runs_on_its_own_venv_over_an_inherited_override(
    clone: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Tier one and the merged gate run on the merge tree's own `.venv`, not the one the
    caller exported."""
    base = _git(clone, "rev-parse", "HEAD")
    probe = (
        "import os\n\n\ndef test_probe():\n"
        '    """Write the project environment and folder this test ran in."""\n'
        "    with open(os.environ['PROBE_LOG'], 'w') as log:\n"
        "        env = os.environ.get('UV_PROJECT_ENVIRONMENT')\n"
        "        log.write(f'{env} {os.getcwd()}')\n"
    )
    _open_pr(clone, 42, base, {"services/demo/tests/test_probe.py": probe})
    wrapper = tmp_path / "python"
    wrapper.write_text(
        '#!/bin/sh\necho "$UV_PROJECT_ENVIRONMENT $(pwd -P)" >> "$TIER_LOG"\n'
        'exec "$REAL_PYTHON" "$@"\n'
    )
    wrapper.chmod(0o755)
    tier_log, probe_log = tmp_path / "tier.log", tmp_path / "probe.log"
    monkeypatch.setattr(merge_check, "PYTHON", (str(wrapper),))
    monkeypatch.setenv("TIER_LOG", str(tier_log))
    monkeypatch.setenv("REAL_PYTHON", sys.executable)
    monkeypatch.setenv("PROBE_LOG", str(probe_log))
    monkeypatch.setenv("UV_PROJECT_ENVIRONMENT", str(tmp_path / "elsewhere" / ".venv"))
    assert merge_check.check(42, "origin") == 0
    scratch = str((tmp_path / "scratch").resolve())
    runs = [line.split() for line in tier_log.read_text().splitlines()]
    in_tree = [run for run in runs if run[1].startswith(scratch)]
    # The import, the collection of the one testpath and the merged gate's launch.
    assert len(in_tree) == 3
    for env, folder in [*in_tree, probe_log.read_text().split()]:
        assert env == f"{folder}/.venv"
