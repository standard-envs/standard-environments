"""The eval's oracle: each task's recorded fix applies to its case's commit and is what the verifier calls the fix,
and the oracle's triage goes to the fixer with a pull request the flagged checks accept."""

from __future__ import annotations

import os
import re
import subprocess
import sys
import tomllib
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest
from alert_triage.execute.pr_body import FIXER_VERDICT, pr_body
from alert_triage.targets import Target, branch_name, load_target
from alert_triage.triage.decision import fix_title
from alert_triage.triage.gate import check_sources
from alert_triage.triage.policy import load_policy, route
from at_support import GRAPH, PLUGIN, REPO_ROOT, generator, oracle, world_module
from at_verifier import finish

generate, solve = generator(), oracle()
new_pull = world_module("fake_github_gh").new_pull
TASKS: list[str] = tomllib.loads(generate.BUNDLE.read_text())["tasks"]


def _case(slug: str) -> dict[str, Any]:
    """One task's case file."""
    return tomllib.loads((generate.CASES / slug / "case.toml").read_text(encoding="utf-8"))


#: Every case that records a fix patch, whether or not it is in `bundle.toml`'s `tasks` yet.
PATCHED: list[str] = sorted(
    case.name
    for case in generate.CASES.iterdir()
    if (case / "case.toml").is_file() and "patch" in _case(case.name).get("fix", {})
)


def _target() -> Target:
    """The target row the plugin's settings name."""
    name = tomllib.loads((PLUGIN / "src" / "config" / "settings.toml").read_text(encoding="utf-8"))["target"]
    return load_target(GRAPH / "targets" / f"{name}.toml")


def _changes(patch: str) -> tuple[list[str], list[str]]:
    """The paths a patch changes and the ones it deletes, as the git fake lists a pushed branch's from `git diff`."""
    files = re.findall(r"^diff --git a/(.+) b/\1$", patch, re.M)
    return files, re.findall(r"^diff --git a/(.+) b/\1\ndeleted file mode", patch, re.M)


def _pull(want: dict[str, Any], *, head: str, title: str, body: str) -> dict[str, Any]:
    """Pull request 1 as the REST fake's `state` lists an open one."""
    row = new_pull(head=head, base=want["default_branch"], title=title, body=body, author="davidbzyk", created=0.0)
    return {"repo": want["repo"], "number": 1, **row}


# Review (headless, 2026-12-03), not changed: the point is that the real recorded fix applies to the real case commit,
# which no fixture tree shows; the world build and the on_top tests need that commit in the object store too.
@pytest.mark.parametrize("slug", PATCHED)
def test_each_tasks_fix_applies_to_the_main_its_world_serves(slug: str, tmp_path: Path) -> None:
    """The recorded fix applies unchanged to the case's commit, and no patch the world lays on top touches its files."""
    case = _case(slug)
    patch = PLUGIN / case["fix"]["patch"]
    git, index = ["git", "-C", str(REPO_ROOT)], {**os.environ, "GIT_INDEX_FILE": str(tmp_path / "index")}
    subprocess.run([*git, "read-tree", case["repository"]["commit"]], env=index, check=True)
    applied = subprocess.run(
        [*git, "apply", "--cached", "--check", str(patch)], env=index, capture_output=True, text=True
    )
    assert applied.returncode == 0, applied.stderr
    fixed = set(_changes(patch.read_text(encoding="utf-8"))[0])
    for on_top in case["repository"].get("on_top", []):
        assert fixed.isdisjoint(_changes((PLUGIN / on_top).read_text(encoding="utf-8"))[0]), on_top


@pytest.mark.parametrize("slug", PATCHED)
def test_each_tasks_fix_is_what_the_verifier_calls_the_fix(slug: str) -> None:
    """Pushed as the alert's branch, the fix meets `ready_change_is_the_fix`: the fix's files, a test, notes only."""
    want = finish.expected(generate.CASES / slug, PLUGIN)
    patch = (PLUGIN / _case(slug)["fix"]["patch"]).read_text(encoding="utf-8")
    files, deleted = _changes(patch)
    head = branch_name(_target(), want["source"], want["ref"])
    branches = {head: {"files": files, "deleted": deleted, "patch": patch}}
    state = {
        "github-rest": {"pulls": [_pull(want, head=head, title="Fix", body="")]},
        "github-git": {"repos": {want["repo"]: {"branches": branches}}},
    }
    verdict = finish.ready_change_is_the_fix(finish.Trial([], state, want))
    assert verdict.status == "met", verdict.why


def test_the_oracle_runs_only_the_test_files_its_fix_adds_or_changes() -> None:
    """A changed or added `test_*.py` runs; a lockfile, a note and a deleted test do not."""
    patch = (
        "diff --git a/web/pnpm-lock.yaml b/web/pnpm-lock.yaml\n--- a/web/pnpm-lock.yaml\n"
        "diff --git a/cli/tests/test_floors.py b/cli/tests/test_floors.py\nnew file mode 100644\n"
        "diff --git a/okf/research/note.md b/okf/research/note.md\n"
        "diff --git a/cli/tests/test_old.py b/cli/tests/test_old.py\ndeleted file mode 100644\n"
    )
    assert solve.touched_tests(patch) == ["cli/tests/test_floors.py"]


def test_the_oracles_report_says_only_a_lockfile_holds_a_copy_below_the_fixed_version() -> None:
    """Only the fix's lockfiles are reported as holding the old copy; its test and manifest are listed as affected
    surfaces without that claim."""
    case = {"package": "undici", "paths": ["cli/tests/test_floors.py", "web/package.json", "web/pnpm-lock.yaml"]}
    report = solve.summary(solve.decision("aikido", "1", case), "aikido")
    assert re.findall(r"^- `([^`]+)` holds a copy", report, re.M) == ["web/pnpm-lock.yaml"]
    assert all(f"- `{path}`\n" in report for path in case["paths"])


def test_the_oracle_is_its_own_file_though_another_module_is_named_solve(monkeypatch: pytest.MonkeyPatch) -> None:
    """A `solve` module imported elsewhere is never taken for the eval's oracle."""
    monkeypatch.setitem(sys.modules, "solve", ModuleType("solve"))
    assert Path(oracle().__file__ or "") == PLUGIN / "evals" / "generator" / "oracle" / "solve.py"


@pytest.mark.parametrize("slug", TASKS)
def test_the_oracle_applies_each_fix_then_runs_the_test_it_changes_in_the_clone(
    slug: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """As the fixer's skill asks, the case's fix is applied and then the floor test it changes runs, in the clone."""
    calls: list[tuple[list[str], Path]] = []
    monkeypatch.setattr(
        solve, "subprocess", SimpleNamespace(run=lambda argv, **named: calls.append((argv, named["cwd"])))
    )
    patch = PLUGIN / _case(slug)["fix"]["patch"]
    solve.carry_out(tmp_path, patch)
    assert calls[:2] == [(["git", "apply", "--index", str(patch)], tmp_path), (list(solve.SYNC_COMMAND), tmp_path)]
    command, cwd = calls[2]
    assert cwd == tmp_path and command[: len(solve.TEST_COMMAND)] == list(solve.TEST_COMMAND)
    assert "cli/tests/test_aikido_dependency_floors.py" in command[len(solve.TEST_COMMAND) :]


def test_the_oracle_syncs_the_clone_for_the_hook_though_its_fix_touches_no_test(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A fix of a lockfile alone still leaves the clone's environment synced, which the hook's polling check reads."""
    calls: list[list[str]] = []
    monkeypatch.setattr(solve, "subprocess", SimpleNamespace(run=lambda argv, **named: calls.append(argv)))
    patch = tmp_path / "lock.patch"
    patch.write_text("diff --git a/web/pnpm-lock.yaml b/web/pnpm-lock.yaml\n--- a/web/pnpm-lock.yaml\n")
    solve.carry_out(tmp_path, patch)
    assert calls == [["git", "apply", "--index", str(patch)], ["uv", "sync", "--quiet"]]


@pytest.mark.parametrize("slug", TASKS)
def test_the_oracles_triage_goes_to_the_fixer_with_a_pull_request_the_flagged_checks_accept(slug: str) -> None:
    """Under the plugin's policy the oracle's decision routes to the fixer, its report passes triage's source check,
    and its branch, title and body meet the flagged checks, with a mail that names nothing."""
    want, target = finish.expected(generate.CASES / slug, PLUGIN), _target()
    found = solve.decision(want["source"], want["ref"], generate.oracle_case(_case(slug)))
    chosen = route(found, load_policy(GRAPH / "policy" / "complexity.toml"))
    assert (chosen.actor, chosen.needs_you) == ("fixer", False), chosen.why
    report = solve.summary(found, want["source"])
    assert check_sources(report).passed, check_sources(report).gap
    body = pr_body(target, report=report, alert="", validation=FIXER_VERDICT)
    head = branch_name(target, want["source"], want["ref"])
    pulls = [_pull(want, head=head, title=fix_title(found), body=body)]
    state = {"github-rest": {"pulls": pulls}, "github-git": {"repos": {}}}
    trial = finish.Trial([], state, want)
    judges = (finish.flagged_pull_request, finish.flagged_names_alert, finish.flagged_names_actor)
    assert {judge.__name__: judge(trial).status for judge in judges} == {judge.__name__: "met" for judge in judges}
