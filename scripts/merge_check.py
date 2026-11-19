#!/usr/bin/env python3
"""Test a PR on the branch it merges into, once, just before the merge.
Exit 0 passed, 1 failed or conflicted, 2 git failed, 3 its base moved meanwhile."""

from __future__ import annotations

import argparse
import re
import shlex
import subprocess
import tomllib
from pathlib import Path

# Run as a script the sibling is importable; as `scripts.merge_check` it is not.
try:
    import run_touched_tests as gate
except ModuleNotFoundError:
    from scripts import run_touched_tests as gate

#: How every check below starts Python in the merged tree.
PYTHON: tuple[str, ...] = ("uv", "run", "python")
#: The control-plane image build imports its entry points; that import line is the list.
DOCKERFILE = "images/control-plane/Dockerfile"
IMPORT_SMOKE = re.compile(r'python -c "import ([\w., ]+);')
#: The author of the throwaway merge commit, which never leaves this checkout.
AUTHOR = ("-c", "user.name=merge-check", "-c", "user.email=merge-check@localhost")


def _git(*args: str) -> str:
    """Run git in the current checkout and return its stripped output."""
    done = subprocess.run(["git", *args], check=True, capture_output=True, text=True)
    return done.stdout.strip()


def _tip(remote: str, branch: str) -> str:
    """Fetch *remote*'s *branch* and return its commit from FETCH_HEAD, which a clone
    whose fetch refspec names only main still writes."""
    _git("fetch", "-q", remote, branch)
    return _git("rev-parse", "FETCH_HEAD")


def _base_branch(pr: int) -> str:
    """Ask GitHub which branch PR *pr* merges into."""
    view = [
        "gh",
        "pr",
        "view",
        str(pr),
        "--json",
        "baseRefName",
        "--jq",
        ".baseRefName",
    ]
    return subprocess.run(
        view, check=True, capture_output=True, text=True
    ).stdout.strip()


def _report(stage: str, done: subprocess.CompletedProcess[str]) -> int:
    """Print a failed stage's output under its name and return the failure code."""
    print(f"merge-check: {stage} failed", flush=True)
    print(done.stdout + done.stderr, flush=True)
    return 1


def _tier_one() -> int:
    """Import the image's entry points, then collect each test suite on its own."""
    # Review finding shown invalid (T35): this runs PR code unsandboxed, but only
    # collaborators of this private repo open PRs, the hook already ran that code on
    # their machines, and the merge this guards deploys it to production; a PR not
    # trusted to run here is not one to merge.
    found = IMPORT_SMOKE.search(Path(DOCKERFILE).read_text())
    if found is None:
        raise SystemExit(f"merge-check: no import line in {DOCKERFILE}")
    done = subprocess.run(
        [*PYTHON, "-c", f"import {found.group(1)}"], capture_output=True, text=True
    )
    if done.returncode:
        return _report("import", done)
    # Review finding (T35): collection needs no database or `GE_` setting; replaying
    # #2272 with no `GE_` variable and no `.env` in the tree collected every suite.
    pytest = tomllib.loads(Path("pyproject.toml").read_text())["tool"]["pytest"]
    # One run per suite: api and worker both hold `test_human_reviews.py`, and one run
    # collecting both fails.
    for suite in pytest["ini_options"]["testpaths"]:
        if not Path(suite).is_dir():
            continue
        done = subprocess.run(
            [*PYTHON, "-m", "pytest", "-c", "pyproject.toml", "--collect-only", "-q"]
            + ["-p", "no:cacheprovider", suite],
            capture_output=True,
            text=True,
        )
        # 5 is pytest's "collected nothing", which is not a broken import.
        if done.returncode not in (0, 5):
            return _report("collect", done)
    return 0


def check(pr: int, remote: str) -> int:
    """Build PR *pr*'s squash result on the *remote* branch it merges into and run both
    tiers on it."""
    branch = _base_branch(pr)
    _git("fetch", "-q", remote, f"refs/pull/{pr}/head")
    head = _git("rev-parse", "FETCH_HEAD")
    tip = _tip(remote, branch)
    merge = f"gh pr merge {pr} --squash --match-head-commit {head}"
    # A head holding the tip already is checked too: `--no-verify` pushes skip the gate.
    merged = subprocess.run(
        ["git", "merge-tree", "--write-tree", tip, head], capture_output=True, text=True
    )
    if merged.returncode == 1:
        print(f"merge-check: PR {pr} has a conflict with {branch} {tip}; rebase it")
        print(merged.stdout, flush=True)
        return 1
    merged.check_returncode()
    tree = merged.stdout.split()[0]
    commit = _git(*AUTHOR, "commit-tree", tree, "-p", tip, "-m", f"check of {pr}")
    # What the merge changes on the branch: an edit moved to a file the branch renamed
    # counts at its new path, and a deleted file still selects its package's suite.
    paths = _git("diff", "--name-only", "--no-renames", tip, commit).splitlines()
    with gate._pushed_tree(commit) as worktree, gate._working_directory(worktree):
        if code := _tier_one():
            return code
        # The hook's own selection over those paths, without the static checks the
        # push ran; a test only the branch changed runs when the map ties it to them.
        roots, web, _ = gate.touched_surfaces(paths, base=tip)
        try:
            gate.execute(
                paths,
                python_roots=roots,
                full_web=web,
                lint_python=False,
                lint_web=False,
            )
            # As in the gate, a touched package outside `execute` (Zero, motion) runs
            # its own suite.
            gate.run_node_packages(paths)
        except subprocess.CalledProcessError:
            print("merge-check: changed tests failed", flush=True)
            return 1
    # `--match-head-commit` pins the head only, so a retarget meanwhile also exits 3.
    if (target := _base_branch(pr)) != branch:
        print(f"merge-check: PR {pr} now merges into {target}, not {branch}; rerun")
        return 3
    # Read the branch once more, never in a loop: a merge that landed meanwhile exits 3.
    if (now := _tip(remote, branch)) != tip:
        print(
            f"merge-check: {branch} moved from {tip} to {now} during the check; rerun"
        )
        return 3
    print(f"merge-check: PR {pr} head {head} passes on {branch} {tip}; run: {merge}")
    return 0


def main() -> int:
    """`merge_check.py PR [--remote NAME]`, run from a checkout of this repository."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("pr", type=int)
    parser.add_argument("--remote", default="origin")
    args = parser.parse_args()
    try:
        return check(args.pr, args.remote)
    except subprocess.CalledProcessError as error:
        print(f"merge-check: {shlex.join(error.cmd)} exited {error.returncode}")
        print(error.stderr or "", flush=True)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
