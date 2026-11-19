#!/usr/bin/env python3
"""Test a PR on the main it will merge onto, once, just before the merge.
Exit 0 passed or nothing to check, 1 failed or conflicted, 3 main moved meanwhile."""

from __future__ import annotations

import argparse
import re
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


def _main_tip(remote: str) -> str:
    """Fetch *remote*'s main and return its commit."""
    _git("fetch", "-q", remote, "main")
    return _git("rev-parse", f"refs/remotes/{remote}/main")


def _report(stage: str, done: subprocess.CompletedProcess[str]) -> int:
    """Print a failed stage's output under its name and return the failure code."""
    print(f"merge-check: {stage} failed", flush=True)
    print(done.stdout + done.stderr, flush=True)
    return 1


def _tier_one() -> int:
    """Import the image's entry points, then collect each test suite on its own."""
    found = IMPORT_SMOKE.search(Path(DOCKERFILE).read_text())
    if found is None:
        raise SystemExit(f"merge-check: no import line in {DOCKERFILE}")
    done = subprocess.run(
        [*PYTHON, "-c", f"import {found.group(1)}"], capture_output=True, text=True
    )
    if done.returncode:
        return _report("import", done)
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
    """Build PR *pr*'s squash result on *remote*'s main and run both tiers on it."""
    _git("fetch", "-q", remote, f"refs/pull/{pr}/head")
    head = _git("rev-parse", "FETCH_HEAD")
    main = _main_tip(remote)
    merge = f"gh pr merge {pr} --squash --match-head-commit {head}"
    contains = subprocess.run(["git", "merge-base", "--is-ancestor", main, head])
    if contains.returncode == 0:
        print(f"merge-check: {head} already contains main {main}; merge with: {merge}")
        return 0
    base = _git("merge-base", head, main)
    merged = subprocess.run(
        ["git", "merge-tree", "--write-tree", main, head],
        capture_output=True,
        text=True,
    )
    if merged.returncode:
        print(f"merge-check: PR {pr} has a conflict with main {main}; rebase it")
        print(merged.stdout, flush=True)
        return 1
    tree = merged.stdout.split()[0]
    commit = _git(*AUTHOR, "commit-tree", tree, "-p", main, "-m", f"check of {pr}")
    changed = _git("diff", "--name-only", "--diff-filter=AMR", base, head).splitlines()
    with gate._pushed_tree(commit) as worktree, gate._working_directory(worktree):
        if code := _tier_one():
            return code
        tests = gate.existing([path for path in changed if gate.test_kind(path)])
        if tests:
            try:
                gate.execute(tests, lint_python=False, lint_web=False)
            except subprocess.CalledProcessError:
                print("merge-check: changed tests failed", flush=True)
                return 1
    # Read main once more, never in a loop: a merge that landed meanwhile exits 3.
    if (now := _main_tip(remote)) != main:
        print(
            f"merge-check: main moved from {main} to {now} during the check; run again"
        )
        return 3
    print(
        f"merge-check: PR {pr} head {head} passes on main {main}; merge with: {merge}"
    )
    return 0


def main() -> int:
    """`merge_check.py PR [--remote NAME]`, run from a checkout of this repository."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("pr", type=int)
    parser.add_argument("--remote", default="origin")
    args = parser.parse_args()
    return check(args.pr, args.remote)


if __name__ == "__main__":
    raise SystemExit(main())
