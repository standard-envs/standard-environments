"""The merge check tests a PR on the main it will land on, not the main it left."""

import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from scripts import merge_check
from scripts import run_touched_tests as gate

#: The real GitHub lookup, which the fixture replaces with a fixed answer.
REAL_BASE_BRANCH = merge_check._base_branch
#: The hook's real test selection, which the fixture replaces with an empty one.
REAL_TOUCHED_SURFACES = gate.touched_surfaces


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
    monkeypatch.setattr(gate, "make_gate_temp_dir", lambda: str(scratch))
    monkeypatch.setenv("TMPDIR", str(scratch))
    monkeypatch.setattr(merge_check, "PYTHON", (sys.executable,))
    # GitHub's answer for the PR's base branch; a stacked-PR test names another.
    monkeypatch.setattr(merge_check, "_base_branch", lambda pr: "main")
    # The hook's test selection, empty here; the tests of selection use the real one.
    monkeypatch.setattr(gate, "touched_surfaces", lambda paths, **_: ([], False, []))
    # The hook's make targets, which need this repository's Makefile.
    monkeypatch.setattr(gate, "production_gate", lambda paths: ("", ""))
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


def _pytest(
    paths: list[str], *, python_roots: list[str] | None = None, **_: object
) -> None:
    """Run the test files among *paths* that exist, and *python_roots*, with this
    interpreter's pytest in the current tree, as `execute` selects them."""
    tests = gate.existing([path for path in paths if gate.test_kind(path)])
    tests += python_roots or []
    if not tests:
        return
    subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-c",
            "pyproject.toml",
            "-q",
            "-p",
            "no:cacheprovider",
            *tests,
        ],
        check=True,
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
    ran: list[list[str]] = []

    def execute(paths: list[str], **options: Any) -> None:
        """Record what tier 2 asked for, then run it for real."""
        ran.append(paths)
        _pytest(paths, **options)

    monkeypatch.setattr(gate, "execute", execute)

    assert merge_check.check(8, "origin") == 1
    assert ran == [["services/demo/a.py", added]]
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
    _land_on_main(
        clone, {"services/demo/worker.py": "def run(activities):\n    return 0\n"}
    )
    head = _open_pr(
        clone,
        10,
        base,
        {"services/demo/tests/test_d.py": _test_file("a import X", "test_d", "X")},
    )
    monkeypatch.setattr(gate, "execute", _pytest)

    assert merge_check.check(10, "origin") == 0
    assert f"--match-head-commit {head}" in capsys.readouterr().out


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
    calls: list[list[str]] = []

    def execute(paths: list[str], **options: object) -> None:
        """Pass, while another merge lands on origin's main."""
        calls.append(paths)
        _commit(other, {"services/demo/late.py": "LATE = 1\n"})
        _git(other, "push", "-q", "origin", "HEAD:main")

    monkeypatch.setattr(gate, "execute", execute)

    assert merge_check.check(11, "origin") == 3
    assert len(calls) == 1
    assert "main moved" in capsys.readouterr().out


def test_a_textual_conflict_is_reported_without_running_anything(
    clone: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """GitHub would refuse a conflicting merge too, so the check runs nothing."""
    base = _git(clone, "rev-parse", "HEAD")
    _land_on_main(clone, {"services/demo/main.py": "VALUE = 3\n"})
    _open_pr(clone, 12, base, {"services/demo/main.py": "VALUE = 4\n"})
    monkeypatch.setattr(merge_check, "PYTHON", ("false",))
    monkeypatch.setattr(gate, "execute", pytest.fail)

    assert merge_check.check(12, "origin") == 1
    assert "conflict" in capsys.readouterr().out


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
    monkeypatch.setattr(gate, "execute", _pytest)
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
    monkeypatch.setattr(gate, "execute", _pytest)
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
    ran: list[list[str]] = []

    def execute(paths: list[str], **options: Any) -> None:
        """Record what tier 2 asked for, then run it for real."""
        ran.append(paths)
        _pytest(paths, **options)

    monkeypatch.setattr(gate, "execute", execute)

    assert merge_check.check(16, "origin") == 1
    assert ran == [["services/demo/tests/test_dispatch.py"]]
    assert "the gate failed on the merge result" in capsys.readouterr().out


def test_a_pr_touching_a_package_runs_its_suite_on_the_merge_result(
    clone: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Tier 2 runs a touched package's suite, as the gate does for Zero and motion."""
    suite = ("sh", "-c", "test -f services/pkg/needed.txt")
    monkeypatch.setattr(gate, "NODE_PACKAGES", {"services/pkg/": (suite,)})
    monkeypatch.setattr(gate, "NODE_PACKAGE_INPUTS", {})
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
    suite = ("sh", "-c", "test -f services/pkg/needed.txt")
    monkeypatch.setattr(gate, "NODE_PACKAGES", {"services/pkg/": (suite,)})
    monkeypatch.setattr(gate, "NODE_PACKAGE_INPUTS", {})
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
    monkeypatch.setattr(gate, "execute", _pytest)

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
    monkeypatch.setattr(gate, "execute", _pytest)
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
    monkeypatch.setattr(gate, "touched_surfaces", REAL_TOUCHED_SURFACES)
    monkeypatch.setattr(gate, "execute", _pytest)

    assert merge_check.check(21, "origin") == 1
    assert "the gate failed on the merge result" in capsys.readouterr().out


def test_a_merged_code_file_no_test_reaches_is_refused_as_the_hook_does(
    clone: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A push refuses code no test imports or reads, so the merge check does too."""
    base = _git(clone, "rev-parse", "HEAD")
    _land_on_main(clone, {"services/demo/b.py": "B = 2\n"})
    _open_pr(clone, 24, base, {"services/demo/orphan.py": "Z = 1\n"})
    monkeypatch.setattr(gate, "touched_surfaces", REAL_TOUCHED_SURFACES)
    monkeypatch.setattr(gate, "execute", _pytest)

    assert merge_check.check(24, "origin") == 1
    assert "unmapped code ['services/demo/orphan.py']" in capsys.readouterr().out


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
    monkeypatch.setattr(gate, "execute", pytest.fail)

    assert merge_check.check(26, "origin") == 1
    out = capsys.readouterr().out
    assert "merge-check: polling policy failed" in out
    assert "services/demo/c.py: wait [loop-sleep] 0 -> 1" in out


def test_a_changed_test_with_a_non_ascii_name_still_runs(
    clone: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Git quotes such a name unless asked for NUL-separated output, hiding the test."""
    base = _git(clone, "rev-parse", "HEAD")
    _land_on_main(clone, {"services/demo/b.py": "B = 2\n"})
    failing = _test_file("b import B", "test_b", "B == 1")
    _open_pr(clone, 22, base, {"services/demo/tests/test_café.py": failing})
    monkeypatch.setattr(gate, "execute", _pytest)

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
    ran: list[list[str]] = []
    monkeypatch.setattr(gate, "execute", lambda paths, **_: ran.append(paths))

    with pytest.raises(SystemExit, match="from a fork"):
        merge_check.check(23, "origin")
    assert ran == []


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
    monkeypatch.setattr(gate, "touched_surfaces", REAL_TOUCHED_SURFACES)
    monkeypatch.setattr(gate, "execute", _pytest)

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
    monkeypatch.setattr(gate, "execute", pytest.fail)

    assert merge_check.check(29, "origin") == 1
    assert "merge-check: polling policy failed" in capsys.readouterr().out
