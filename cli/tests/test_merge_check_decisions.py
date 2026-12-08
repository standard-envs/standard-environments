"""Mocked decision checks for the hand-run merge-result tool."""

from __future__ import annotations

import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import types
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from scripts import merge_check as merge

HEAD = "a" * 40
TIP = "b" * 40
COMMIT = "c" * 40
TREE = "d" * 40


def _completed(
    command: list[str], status: int, out: Any, err: Any, options: dict[str, Any]
) -> subprocess.CompletedProcess[Any]:
    """Answer as `subprocess.run` does: the result, or its error for `check=True`."""
    done = subprocess.CompletedProcess(command, status, out, err)
    if options.get("check"):
        done.check_returncode()
    return done


class CheckHarness:
    """Hold observable boundaries for one merge check without starting processes."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Install the merged-tree and command boundaries."""
        self.tree = tmp_path / "merged"
        self.tree.mkdir()
        self.events: list[tuple[str, Any]] = []
        self.branches = ["release", "release"]
        self.tips = [TIP, TIP]
        self.merge_status = 0
        self.gate_status = 0
        self.policy_status = 0
        self.diff_status = 0
        self.tier_status = 0
        self.paths = b" old name.py\0caf\xc3\xa9.py\0deleted.py\0"
        monkeypatch.setattr(merge, "_base_branch", self.base_branch)
        monkeypatch.setattr(merge, "_fetch_ref", self.fetch)
        monkeypatch.setattr(merge, "_tip", self.tip)
        monkeypatch.setattr(merge, "_git", self.git)
        monkeypatch.setattr(merge.subprocess, "run", self.run)
        monkeypatch.setattr(merge.gate, "_pushed_tree", self.pushed_tree)
        monkeypatch.setattr(merge.gate, "make_gate_temp_dir", self.temp_dir)
        monkeypatch.setattr(merge.gate, "run", self.run_gate)
        monkeypatch.setattr(merge, "_tier_one", self.tier_one)

    def base_branch(self, pr: int) -> str:
        """Return the next PR target as if it came from GitHub."""
        self.events.append(("branch", pr))
        return self.branches.pop(0)

    def fetch(self, remote: str, ref: str) -> str:
        """Record the exact PR ref requested."""
        self.events.append(("fetch", (remote, ref)))
        return HEAD

    def tip(self, remote: str, branch: str) -> str:
        """Return the next advertised base tip."""
        self.events.append(("tip", (remote, branch)))
        return self.tips.pop(0)

    def git(self, *args: str) -> str:
        """Record the squash commit request."""
        self.events.append(("git", args))
        return COMMIT

    def run(
        self, command: list[str], **options: Any
    ) -> subprocess.CompletedProcess[Any]:
        """Return fixed merge, diff and policy results without processes."""
        self.events.append(("process", command))
        if command[:2] == ["git", "merge-tree"]:
            return _completed(command, self.merge_status, f"{TREE}\n", "", options)
        if command[:2] == ["git", "diff"]:
            return _completed(command, self.diff_status, self.paths, b"", options)
        if command[-3:] == ["--check-diff", TIP, COMMIT]:
            return _completed(command, self.policy_status, "", "policy failed", options)
        raise AssertionError(command)

    @contextmanager
    def pushed_tree(self, commit: str) -> Iterator[Path]:
        """Expose a fake checkout for the requested commit."""
        self.events.append(("tree", commit))
        yield self.tree

    def temp_dir(self) -> str:
        """Name the gate scratch directory."""
        return "/cache/gate-scratch"

    def tier_one(self) -> int:
        """Record tier one without running imports or collection."""
        self.events.append(("tier", Path.cwd()))
        return self.tier_status

    def run_gate(self, command: list[str], **kwargs: Any) -> None:
        """Record the child request and optionally signal its exit."""
        self.events.append(("gate", (command, kwargs, Path.cwd())))
        if self.gate_status:
            raise subprocess.CalledProcessError(self.gate_status, command)


@pytest.fixture
def harness(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> CheckHarness:
    """Install a fake checkout and external commands for `check`."""
    return CheckHarness(tmp_path, monkeypatch)


def test_squash_uses_target_tip_and_pins_checked_head(
    harness: CheckHarness, capsys: pytest.CaptureFixture[str]
) -> None:
    """The selected base, PR head and squash commit drive the whole check."""
    assert merge.check(17, "upstream") == 0
    assert ("fetch", ("upstream", "refs/pull/17/head")) in harness.events
    assert (
        "process",
        ["git", "merge-tree", "--write-tree", TIP, HEAD],
    ) in harness.events
    assert (
        "git",
        (
            "-c",
            "user.name=merge-check",
            "-c",
            "user.email=merge-check@localhost",
            "commit-tree",
            TREE,
            "-p",
            TIP,
            "-m",
            "check of 17",
        ),
    ) in harness.events
    assert ("tree", COMMIT) in harness.events
    assert ("tip", ("upstream", "release")) in harness.events
    assert (
        f"gh pr merge 17 --squash --match-head-commit {HEAD}" in capsys.readouterr().out
    )


@pytest.mark.parametrize("change", ["retarget", "tip"])
def test_base_changes_after_testing_request_a_new_run(
    harness: CheckHarness, change: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """A moving or retargeted branch exits 3 after the gate."""
    if change == "retarget":
        harness.branches[1] = "other"
    else:
        harness.tips[1] = "e" * 40
    assert merge.check(17, "upstream") == 3
    names = [name for name, _ in harness.events]
    gate = names.index("gate")
    assert [names[:gate].count(read) for read in ("branch", "tip")] == [1, 1]
    # A retarget exits before the tip is read again.
    assert [names[gate:].count(read) for read in ("branch", "tip")] == [
        1,
        0 if change == "retarget" else 1,
    ]
    assert "rerun" in capsys.readouterr().out


def test_conflict_stops_before_creating_or_running_a_tree(
    harness: CheckHarness,
) -> None:
    """A merge conflict exits 1 before any merged code can run."""
    harness.merge_status = 1
    assert merge.check(17, "upstream") == 1
    assert not any(
        name in {"git", "tree", "tier", "gate"} for name, _ in harness.events
    )


def test_merge_tree_error_is_not_reported_as_a_conflict(harness: CheckHarness) -> None:
    """An unexpected merge-tree failure remains a command error."""
    harness.merge_status = 2
    with pytest.raises(subprocess.CalledProcessError) as error:
        merge.check(17, "upstream")
    assert error.value.returncode == 2
    assert not any(name == "tree" for name, _ in harness.events)


def test_a_failed_read_of_the_changed_paths_is_a_command_error(
    harness: CheckHarness,
) -> None:
    """A failing name-only diff raises with git's exit, before any merged code runs."""
    harness.diff_status = 128
    with pytest.raises(subprocess.CalledProcessError) as error:
        merge.check(17, "upstream")
    assert error.value.returncode == 128
    assert not any(name in {"tree", "tier", "gate"} for name, _ in harness.events)


@pytest.mark.parametrize("status,expected", [(1, 1), (2, 2)])
def test_gate_failure_code_is_preserved(
    harness: CheckHarness, status: int, expected: int
) -> None:
    """A gate failure and a command failure remain distinct."""
    harness.gate_status = status
    assert merge.check(17, "upstream") == expected
    assert sum(name == "branch" for name, _ in harness.events) == 1
    assert sum(name == "tip" for name, _ in harness.events) == 1


def test_tier_one_failure_stops_before_the_gate(harness: CheckHarness) -> None:
    """A failed import or collection in the merged tree ends the check ungated."""
    harness.tier_status = 1
    assert merge.check(17, "upstream") == 1
    assert ("tier", harness.tree) in harness.events
    assert not any(name == "gate" for name, _ in harness.events)
    assert sum(name == "branch" for name, _ in harness.events) == 1


def test_changed_paths_and_environment_reach_the_merged_gate(
    harness: CheckHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The child receives lossless merged paths and the merged environment."""
    monkeypatch.setenv("UV_PROJECT_ENVIRONMENT", "/caller/venv")
    monkeypatch.setenv("PYTEST_XDIST_WORKER", "gw3")
    monkeypatch.setenv(
        "GE_API_TEST_DATABASE_URL", "postgresql://example.invalid/ge_test_caller"
    )
    assert merge.check(17, "upstream") == 0
    command, options, cwd = next(
        value for name, value in harness.events if name == "gate"
    )
    request = json.loads(options["input"])
    assert command == [*merge.PYTHON, "-c", merge.GATE_RUNNER]
    assert request["paths"] == [" old name.py", "café.py", "deleted.py"]
    assert request["base"] == TIP
    assert request["head"] == COMMIT
    assert request["gate_tmpdir"] == "/cache/gate-scratch"
    assert cwd == harness.tree
    assert options["env"]["UV_PROJECT_ENVIRONMENT"] == str(harness.tree / ".venv")
    assert options["env"]["PYTEST_XDIST_WORKER"] == "gw3"
    assert (
        options["env"]["GE_API_TEST_DATABASE_URL"]
        == "postgresql://example.invalid/ge_test_caller"
    )
    assert (Path(request["launcher_scripts"]) / "merge_check.py").samefile(
        merge.__file__
    )
    assert options["env"][merge.gate.GATE_ROOT_ENV] == "/cache/gate-scratch"
    assert os.environ["UV_PROJECT_ENVIRONMENT"] == "/caller/venv"
    assert (
        "process",
        ["git", "diff", "--name-only", "-z", "--no-renames", TIP, COMMIT],
    ) in harness.events


def test_linked_merged_venv_is_refused(harness: CheckHarness, tmp_path: Path) -> None:
    """The merged check refuses a venv linked to the launching checkout."""
    (harness.tree / ".venv").symlink_to(tmp_path / "caller-venv")
    with pytest.raises(SystemExit, match="is a link"):
        merge.check(17, "upstream")
    assert not any(name in {"tier", "gate"} for name, _ in harness.events)


@pytest.mark.parametrize("sha", [HEAD, "f" * 64], ids=["sha1", "sha256"])
def test_fetch_uses_the_single_exact_advertisement_and_fetches_by_sha(
    monkeypatch: pytest.MonkeyPatch, sha: str
) -> None:
    """Fetch the named ref's advertised object without sharing FETCH_HEAD."""
    calls: list[tuple[str, ...]] = []

    def git(*args: str) -> str:
        """Return one advertised ref and record both Git operations."""
        calls.append(args)
        return f"{sha}\trefs/heads/release" if args[0] == "ls-remote" else ""

    monkeypatch.setattr(merge, "_git", git)
    assert merge._fetch_ref("upstream", "refs/heads/release") == sha
    assert calls == [
        ("ls-remote", "--exit-code", "upstream", "refs/heads/release"),
        ("fetch", "-q", "--no-tags", "--no-write-fetch-head", "upstream", sha),
    ]


@pytest.mark.parametrize(
    "advertisement",
    [
        "",
        f"{HEAD}\trefs/heads/other",
        "bogus\trefs/heads/release",
        f"{HEAD}\trefs/heads/release\n{HEAD}\trefs/heads/release",
    ],
)
def test_fetch_rejects_invalid_or_ambiguous_advertisements(
    monkeypatch: pytest.MonkeyPatch, advertisement: str
) -> None:
    """Do not fetch an absent, malformed, wrong or ambiguous ref."""
    calls: list[tuple[str, ...]] = []

    def git(*args: str) -> str:
        """Return the selected invalid advertisement."""
        calls.append(args)
        return advertisement

    monkeypatch.setattr(merge, "_git", git)
    with pytest.raises(subprocess.CalledProcessError, match="returned non-zero"):
        merge._fetch_ref("upstream", "refs/heads/release")
    assert len(calls) == 1


def test_fork_is_rejected_before_fetch(monkeypatch: pytest.MonkeyPatch) -> None:
    """A fork cannot reach any Git or merged code boundary."""
    calls: list[list[str]] = []

    def run(command: list[str], **options: Any) -> subprocess.CompletedProcess[Any]:
        """Return a fork PR for the GitHub query."""
        calls.append(command)
        answer = {"baseRefName": "main", "isCrossRepository": True}
        return _completed(command, 0, json.dumps(answer), "", options)

    monkeypatch.setattr(merge.subprocess, "run", run)
    with pytest.raises(SystemExit, match="from a fork"):
        merge.check(17, "origin")
    assert calls == [
        ["gh", "pr", "view", "17", "--json", "baseRefName,isCrossRepository"]
    ]


def test_same_repository_pr_is_checked_on_the_branch_github_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The base branch is the one GitHub reports for a PR from this repository."""

    def run(command: list[str], **options: Any) -> subprocess.CompletedProcess[Any]:
        """Return a same-repository PR for the GitHub query."""
        # Review finding shown invalid: this is the shape `gh pr view --json` writes,
        # so a `_base_branch` that ignores it or reads another field fails here, and
        # the fork test above covers `isCrossRepository`.
        answer = {"baseRefName": "release", "isCrossRepository": False}
        return _completed(command, 0, json.dumps(answer), "", options)

    monkeypatch.setattr(merge.subprocess, "run", run)
    assert merge._base_branch(17) == "release"


def test_a_failed_github_query_is_a_command_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unknown PR number raises with gh's exit rather than failing to parse."""

    def run(command: list[str], **options: Any) -> subprocess.CompletedProcess[Any]:
        """Answer as gh does for a PR it cannot find."""
        return _completed(command, 1, "", "no pull request found", options)

    monkeypatch.setattr(merge.subprocess, "run", run)
    with pytest.raises(subprocess.CalledProcessError) as error:
        merge._base_branch(17)
    assert error.value.returncode == 1


@pytest.mark.parametrize("status", [0, 128])
def test_git_helper_returns_stripped_output_or_raises_on_a_failing_exit(
    monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    """`_git` runs git as asked and strips its output; a failing exit raises."""
    seen: list[list[str]] = []

    def run(command: list[str], **options: Any) -> subprocess.CompletedProcess[Any]:
        """Answer as git does: output with a newline, or a failing exit."""
        seen.append(command)
        return _completed(command, status, "output\n", "fatal", options)

    monkeypatch.setattr(merge.subprocess, "run", run)
    if status:
        with pytest.raises(subprocess.CalledProcessError) as error:
            merge._git("rev-parse", "HEAD")
        assert error.value.returncode == status
    else:
        assert merge._git("rev-parse", "HEAD") == "output"
    assert seen == [["git", "rev-parse", "HEAD"]]


@pytest.mark.parametrize(
    "argv,remote",
    [(["17"], "origin"), (["17", "--remote", "upstream"], "upstream")],
)
def test_cli_checks_the_named_pr_on_the_named_remote(
    monkeypatch: pytest.MonkeyPatch, argv: list[str], remote: str
) -> None:
    """The PR number and remote reach `check`, and its exit code is the CLI's."""
    seen: list[tuple[int, str]] = []

    def check(pr: int, name: str) -> int:
        """Record the request and report a moved base."""
        seen.append((pr, name))
        return 3

    monkeypatch.setattr(sys, "argv", ["merge_check.py", *argv])
    monkeypatch.setattr(merge, "check", check)
    assert merge.main() == 3
    assert seen == [(17, remote)]


@pytest.mark.parametrize(
    "failure,printed",
    [
        (FileNotFoundError("missing gh"), ["missing gh"]),
        (
            subprocess.CalledProcessError(7, ["git", "fetch"], stderr="denied"),
            ["git fetch exited 7", "denied"],
        ),
    ],
    ids=["cannot-start", "exits-nonzero"],
)
def test_cli_reports_external_errors_as_exit_two(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    failure: Exception,
    printed: list[str],
) -> None:
    """A command that fails or cannot start is not reported as a conflict."""
    monkeypatch.setattr(sys, "argv", ["merge_check.py", "17"])

    def check(_pr: int, _remote: str) -> int:
        """Raise the external failure without invoking a command."""
        raise failure

    monkeypatch.setattr(merge, "check", check)
    assert merge.main() == 2
    out = capsys.readouterr().out
    assert all(text in out for text in printed)


class TierHarness:
    """Supply the image import and suite config to the real tier-one code."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Provide tiny configured directories and a fake process boundary."""
        monkeypatch.chdir(tmp_path)
        (tmp_path / "images/control-plane").mkdir(parents=True)
        (tmp_path / merge.DOCKERFILE).write_text(
            'RUN python -c "import alpha, beta; print(1)"\n'
        )
        (tmp_path / "pyproject.toml").write_text(
            '[tool.pytest.ini_options]\ntestpaths = ["a", "b"]\n'
        )
        (tmp_path / "a").mkdir()
        (tmp_path / "b").mkdir()
        self.calls: list[list[str]] = []
        self.statuses = [0, 0, 0]
        monkeypatch.setattr(merge.subprocess, "run", self.run)

    def run(
        self, command: list[str], **options: Any
    ) -> subprocess.CompletedProcess[Any]:
        """Record each separate import or collection command."""
        self.calls.append(command)
        return _completed(command, self.statuses.pop(0), "output", "error", options)


@pytest.fixture
def tier(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TierHarness:
    """Supply fake tier-one commands and config."""
    return TierHarness(tmp_path, monkeypatch)


def test_tier_collects_each_configured_suite_separately(tier: TierHarness) -> None:
    """A no-tests exit is accepted and does not skip the next suite."""
    tier.statuses = [0, 5, 0]
    assert merge._tier_one() == 0
    assert tier.calls[0] == [*merge.PYTHON, "-c", "import alpha, beta"]
    assert [command[-1] for command in tier.calls[1:]] == ["a", "b"]
    assert all("--collect-only" in command for command in tier.calls[1:])


@pytest.mark.parametrize("stage", ["import", "collect"])
def test_tier_reports_failed_import_or_collection(
    tier: TierHarness, stage: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """An import failure or nonempty collection error exits 1 naming its output."""
    tier.statuses = [1] if stage == "import" else [0, 2]
    assert merge._tier_one() == 1
    assert len(tier.calls) == (1 if stage == "import" else 2)
    out = capsys.readouterr().out
    assert f"merge-check: {stage} failed" in out
    assert "output" in out
    assert "error" in out


def test_tier_rejects_missing_configured_directory(tier: TierHarness) -> None:
    """A stale testpaths entry is not silently skipped."""
    Path("b").rmdir()
    assert merge._tier_one() == 1
    assert [command[-1] for command in tier.calls[1:]] == ["a"]


def test_tier_rejects_missing_image_import(tier: TierHarness) -> None:
    """A Dockerfile without the import smoke does not become a pass."""
    Path(merge.DOCKERFILE).write_text("FROM example\n")
    with pytest.raises(SystemExit, match="no import line"):
        merge._tier_one()
    assert not tier.calls


class RunnerHarness:
    """Execute the actual embedded runner with a fake merged-module loader."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Isolate process-global imports, stdin and temp state for the runner."""
        self.launcher = tmp_path / "launcher-scripts"
        self.merged = tmp_path / "merged"
        self.merged.mkdir()
        self.scratch = str(tmp_path / "scratch")
        self.requests: list[Any] = []
        self.failure = ""
        self.contaminate = ""
        self.missing_gate = False
        self.module = types.ModuleType("run_touched_tests")
        self.module._diff_changes = self.diff_changes  # type: ignore[attr-defined]
        self.module.execute_gate = self.execute_gate  # type: ignore[attr-defined]
        request = {
            "paths": ["deleted.py", "services/zero/x.ts"],
            "base": TIP,
            "head": COMMIT,
            "launcher_scripts": str(self.launcher),
            "gate_tmpdir": self.scratch,
        }
        monkeypatch.chdir(self.merged)
        monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(request)))
        monkeypatch.setattr(sys, "path", sys.path.copy())
        monkeypatch.setattr(tempfile, "tempdir", tempfile.tempdir)
        monkeypatch.setenv("TMPDIR", str(tmp_path / "caller"))
        monkeypatch.setitem(
            sys.modules, "run_touched_tests", types.ModuleType("placeholder")
        )
        monkeypatch.setitem(
            sys.modules,
            "sta453_fake_launcher_dependency",
            types.ModuleType("placeholder"),
        )
        monkeypatch.setattr(importlib.util, "spec_from_file_location", self.spec)
        monkeypatch.setattr(importlib.util, "module_from_spec", self.module_from_spec)

    def spec(self, name: str, path: Path) -> Any:
        """Locate only the merged gate, with a configurable absent result."""
        self.requests.append(("spec", name, path))
        if self.missing_gate:
            return None
        return SimpleNamespace(name=name, loader=self)

    def module_from_spec(self, _spec: Any) -> Any:
        """Provide the module that the merged spec would load."""
        return self.module

    def exec_module(self, _module: Any) -> None:
        """Populate the merged module or report a missing dependency."""
        if self.failure == "missing-dependency":
            raise ModuleNotFoundError("missing merged dependency")
        if self.contaminate == "before":
            self.add_launcher_module()

    def add_launcher_module(self) -> None:
        """Pretend a dependency came from the launching checkout."""
        module = types.ModuleType("sta453_fake_launcher_dependency")
        module.__file__ = str(self.launcher / "dependency.py")
        sys.modules[module.__name__] = module

    def diff_changes(self, base: str, head: str) -> tuple[tuple[str, ...], ...]:
        """Return a rename and a non-rename from the requested range."""
        self.requests.append(("diff", base, head))
        if self.failure == "diff-command":
            raise subprocess.CalledProcessError(9, ["git", "diff"], stderr="broken")
        if self.failure == "diff-os":
            raise OSError("diff unavailable")
        return (("R100", "old.py", "new.py"), ("D", "deleted.py"))

    def execute_gate(self, paths: list[str], **kwargs: Any) -> None:
        """Record the merged gate's selection inputs or fail at that boundary."""
        self.requests.append(("execute", paths, kwargs))
        if self.contaminate == "after":
            self.add_launcher_module()
        if self.failure == "value":
            raise ValueError("unmapped code")
        if self.failure == "gate-command":
            raise subprocess.CalledProcessError(7, ["test"])
        if self.failure == "gate-os":
            raise OSError("gate unavailable")

    def execute(self) -> None:
        """Run the embedded source as the child would, without a subprocess."""
        exec(merge.GATE_RUNNER, {"__name__": "__main__"})


@pytest.fixture
def runner(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> RunnerHarness:
    """Isolate the embedded merged-gate runner."""
    return RunnerHarness(tmp_path, monkeypatch)


def test_runner_uses_merged_gate_and_forwards_only_renames(
    runner: RunnerHarness,
) -> None:
    """The merged module sees the requested paths, range and rename pairs."""
    runner.execute()
    assert runner.requests == [
        ("spec", "run_touched_tests", runner.merged / "scripts/run_touched_tests.py"),
        ("diff", TIP, COMMIT),
        (
            "execute",
            ["deleted.py", "services/zero/x.ts"],
            {"changes": (("R100", "old.py", "new.py"),), "base": TIP},
        ),
    ]
    assert os.environ["TMPDIR"] == runner.scratch
    assert tempfile.tempdir == runner.scratch
    assert sys.path[0] == str((runner.merged / "scripts").resolve())


def test_runner_refuses_missing_merged_gate(runner: RunnerHarness) -> None:
    """A missing merged gate is not replaced by the launcher's gate."""
    runner.missing_gate = True
    with pytest.raises(ImportError, match="merged gate is unavailable"):
        runner.execute()
    assert len(runner.requests) == 1


def test_runner_refuses_missing_merged_dependency(runner: RunnerHarness) -> None:
    """A missing merged dependency is not hidden by a fake success."""
    runner.failure = "missing-dependency"
    with pytest.raises(ModuleNotFoundError, match="missing merged dependency"):
        runner.execute()
    assert len(runner.requests) == 1


@pytest.mark.parametrize("when", ["before", "after"])
def test_runner_refuses_dependencies_loaded_from_launcher(
    runner: RunnerHarness, when: str
) -> None:
    """The source guard runs before and after executing the merged gate."""
    runner.contaminate = when
    with pytest.raises(ImportError, match="came from the launcher"):
        runner.execute()
    assert any(event[0] == "execute" for event in runner.requests) == (when == "after")


@pytest.mark.parametrize(
    "failure,code",
    [
        ("diff-command", 2),
        ("diff-os", 2),
        ("value", 1),
        ("gate-command", 1),
        ("gate-os", 2),
    ],
)
def test_runner_maps_gate_and_diff_errors(
    runner: RunnerHarness, failure: str, code: int
) -> None:
    """Keep gate refusals distinct from infrastructure command errors."""
    runner.failure = failure
    with pytest.raises(SystemExit) as error:
        runner.execute()
    assert error.value.code == code


def test_real_diff_parser_preserves_rename_and_deletion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A rename's and a copy's two paths and a deleted path survive the NUL stream."""

    def output(command: list[str]) -> bytes:
        """Supply a Git name-status response without launching Git."""
        assert command == [
            "git",
            "diff",
            "--name-status",
            "-z",
            "--find-renames",
            TIP,
            COMMIT,
        ]
        return b"R100\0old name.py\0new name.py\0C75\0base.py\0copy.py\0D\0deleted.py\0"

    monkeypatch.setattr(merge.gate, "_git_output", output)
    assert merge.gate._diff_changes(TIP, COMMIT) == (
        ("R100", "old name.py", "new name.py"),
        ("C75", "base.py", "copy.py"),
        ("D", "deleted.py"),
    )


def test_real_diff_parser_refuses_a_truncated_record(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A rename cut off after its first path is an error, not a one-path change."""
    monkeypatch.setattr(merge.gate, "_git_output", lambda _command: b"R100\0old.py\0")
    with pytest.raises(RuntimeError, match="truncated NUL-delimited git diff"):
        merge.gate._diff_changes(TIP, COMMIT)


def test_real_surface_selector_passes_renamed_target_to_map(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The mapping receives rename targets, and no deletion, for a changed test file."""
    calls: list[Any] = []

    def pick(root: Path, base: str | None, paths: list[str], renamed: list[str]) -> Any:
        """Record the surface-map inputs and return no additional readers."""
        calls.append((root, base, paths, renamed))
        return SimpleNamespace(chosen={}, current=None)

    def guards(_path: str) -> list[str]:
        """The test fixture has no shared guard readers."""
        return []

    monkeypatch.setattr(merge.gate.surface_map, "pick", pick)
    monkeypatch.setattr(merge.gate, "_shared_guard_readers", guards)
    paths = ["cli/tests/test_renamed.py"]
    changes = (
        ("R100", "cli/tests/test_old.py", "cli/tests/test_renamed.py"),
        ("D", "cli/tests/test_gone.py"),
    )
    assert merge.gate._touched_surfaces(paths, changes=changes, base=TIP) == (
        [],
        False,
        [],
    )
    assert calls == [(Path.cwd(), TIP, paths, ["cli/tests/test_renamed.py"])]


class GateHarness:
    """Stand in for the merged gate's selection and tool boundaries."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Run `execute_gate` in an empty tree with every tool call recorded."""
        monkeypatch.chdir(tmp_path)
        self.surfaces: tuple[list[str], bool, list[str]] = ([], False, [])
        self.make = ("", "")
        self.web_sources: list[str] = []
        self.commands: list[list[str]] = []
        self.executed: list[tuple[list[str], dict[str, Any]]] = []
        monkeypatch.setattr(merge.gate, "touched_surfaces", self.touched_surfaces)
        monkeypatch.setattr(merge.gate, "production_gate", lambda _paths: self.make)
        monkeypatch.setattr(merge.gate, "test_label", lambda _paths: "")
        monkeypatch.setattr(merge.gate, "related_web_sources", self.related_web)
        monkeypatch.setattr(merge.gate, "execute", self.execute)
        monkeypatch.setattr(merge.gate, "_compiles", lambda _prefix, _paths: False)
        monkeypatch.setattr(merge.gate, "run", self.run)

    def touched_surfaces(
        self, *_args: Any, **_kwargs: Any
    ) -> tuple[list[str], bool, list[str]]:
        """Return the configured selection without filesystem discovery."""
        return self.surfaces

    def related_web(self, _paths: list[str]) -> list[str]:
        """Return the configured vitest-related sources."""
        return self.web_sources

    def execute(self, paths: list[str], **options: Any) -> None:
        """Record the language and test runners' request."""
        self.executed.append((paths, options))

    def run(self, command: list[str], **_kwargs: Any) -> None:
        """Record make and package commands without starting them."""
        self.commands.append(command)


@pytest.fixture
def merged_gate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> GateHarness:
    """Supply the real `execute_gate` with fake tools in an empty tree."""
    return GateHarness(tmp_path, monkeypatch)


def test_gate_selects_cross_suite_checks_for_changed_inputs(
    merged_gate: GateHarness,
) -> None:
    """Merged changes select Zero and landing checks through the real gate."""
    paths = ["services/zero/src/permissions.ts", "web/src/components/brand-mark.tsx"]
    merge.gate.execute_gate(paths, base=TIP)
    assert ["pnpm", "--dir", "landing", "test"] in merged_gate.commands
    assert [
        "uv",
        "run",
        "python",
        "scripts/suite_lock.py",
        "--",
        "uv",
        "run",
        "python",
        "scripts/run_zero_tests.py",
    ] in merged_gate.commands


def test_gate_hands_selected_suites_and_make_targets_to_the_runners(
    merged_gate: GateHarness,
) -> None:
    """The selection, and the lint a make target already ran, reach the runner."""
    merged_gate.surfaces = (["cli/tests/test_a.py"], False, [])
    merged_gate.make = ("lint-py", "python lint")
    paths = ["cli/src/a.py"]
    merge.gate.execute_gate(paths, base=TIP)
    assert ["make", "lint-py"] in merged_gate.commands
    assert len(merged_gate.executed) == 1
    executed, options = merged_gate.executed[0]
    assert executed == paths
    assert options["python_roots"] == ["cli/tests/test_a.py"]
    assert options["lint_python"] is False
    assert options["lint_web"] is True


@pytest.mark.parametrize(
    "sources,full", [([], True), (["web/src/a.tsx"], False)], ids=["full", "related"]
)
def test_gate_runs_web_fully_or_for_related_sources(
    merged_gate: GateHarness, sources: list[str], full: bool
) -> None:
    """A web change runs the whole suite unless every source has a related test."""
    merged_gate.surfaces = ([], True, [])
    merged_gate.web_sources = sources
    merge.gate.execute_gate(["web/src/a.tsx"], base=TIP)
    options = merged_gate.executed[0][1]
    assert options["full_web"] is full
    assert options["web_sources"] == sources


def test_gate_treats_a_deleted_web_test_as_a_web_change(
    merged_gate: GateHarness,
) -> None:
    """A web test removed from the tree runs the web suite though nothing maps."""
    merge.gate.execute_gate(["web/src/gone.test.tsx"], base=TIP)
    assert merged_gate.executed[0][1]["full_web"] is True


def test_gate_refuses_code_no_test_reaches(merged_gate: GateHarness) -> None:
    """Unmapped code stops the gate before any runner starts."""
    merged_gate.surfaces = ([], False, ["scripts/new_tool.py"])
    with pytest.raises(ValueError, match="unmapped code"):
        merge.gate.execute_gate(["scripts/new_tool.py"], base=TIP)
    assert not merged_gate.executed
    assert not merged_gate.commands


def test_gate_does_not_refuse_unmapped_data(merged_gate: GateHarness) -> None:
    """A changed file that is not code and has no test still lets the gate run."""
    merged_gate.surfaces = ([], False, ["docs/note.txt"])
    merge.gate.execute_gate(["docs/note.txt"], base=TIP)
    assert len(merged_gate.executed) == 1


def test_failed_polling_policy_stops_before_merged_code(harness: CheckHarness) -> None:
    """The hand-run check reports an existing policy failure before tier one."""
    harness.policy_status = 1
    assert merge.check(17, "upstream") == 1
    assert not any(name in {"tree", "tier", "gate"} for name, _ in harness.events)
